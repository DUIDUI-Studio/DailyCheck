"""Install and preflight the fixed v13 authority without changing traffic."""
from __future__ import annotations

import argparse
import ctypes
import fcntl
import os
import stat
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace

from scripts.blue_green import deploy_state as ds
from scripts.check_routing_web_rollback import active_holds
from scripts.hosting import strict_json_loads
from scripts.prod_agent import relay_git, relay_publication
from scripts.prod_agent.lightweight_release_handover_baseline import (
    commit_tree,
    sha256,
    verify_first_maintenance_baseline,
)
from scripts.prod_agent.lightweight_release_handover_dependencies import (
    LAUNCHER_AUTHORITY,
    LAUNCHER_SOURCE,
    MINIMUM_FILES,
    authority_closure,
    runtime_evidence,
    validate_runtime_evidence,
)
from scripts.prod_agent.native_pipeline import HELPERS
from scripts.prod_agent.native_ports import protected_path, read_protected
from scripts.prod_agent.relay_pipeline import UNITS
from scripts.prod_agent.relay_protocol import (
    STATE_PATH,
    canonical,
    checked_file,
    digest,
    hex_id,
    positive,
    require,
    sync_dir,
    target,
)

FIXED_AUTHORITY = LAUNCHER_AUTHORITY
FIXED_PROFILE = STATE_PATH.with_name("lightweight-v13.json")
FIXED_LAUNCHER = STATE_PATH.with_name("dailycheck-release-fixed")
FIXED_PROGRAMS = {
    "auth": ("lightweight-release-forge-auth", "deploy/scripts/lightweight-release-forge-auth"),
    "release_approval_checker": ("lightweight_release_bridge-approval", "deploy/scripts/lightweight_release_bridge-vps-port"),
    "release_result_receiver": ("lightweight_release_bridge-result", "deploy/scripts/lightweight_release_bridge-vps-port"),
}
SITE_FIELDS = frozenset({
    "seed", "worker_state", "worker_binding", "release_permit_directory", "report_actor_id",
    "installation_id", "release_workflow_id", "release_actor_id",
    *FIXED_PROGRAMS, *(key + "_sha256" for key in FIXED_PROGRAMS),
})
LEGACY_FIELDS = frozenset({
    "state", "release_root", "control_python", "app_uid", "routing_mode_proof", "hosted_verify",
    "source_db_identity", "pipeline",
})
LEGACY_OPTIONAL_FIELDS = {"external_warehouse_dbs", "anonymous_proxy"}
SITE_FALLBACKS = {"admin_audit_log", "verification_uid"}


def _approved_file(path, pin, *, anchor=None):
    require(hex_id(pin, 64), "protected file requires an exact SHA-256 pin")
    checked_file(path, anchor=anchor)
    raw = read_protected(path, os.geteuid(), anchor=anchor)
    require(sha256(raw) == pin, "protected input differs from its approved hash")
    return raw


def load_install_manifest(path, approved_sha256):
    manifest = strict_json_loads(_approved_file(path, approved_sha256))
    require(type(manifest) is dict and set(manifest) == {
        "version", "authority_commit", "authority_tree", "files", "legacy_profile_sha256",
        "profile_sha256", "retired_blue_recipes", "runtime",
    } and type(manifest["version"]) is int and manifest["version"] == 2
        and all(hex_id(manifest[key], 40) for key in ("authority_commit", "authority_tree"))
        and all(hex_id(manifest[key], 64) for key in ("legacy_profile_sha256", "profile_sha256")),
        "invalid installation manifest")
    files, blue = manifest["files"], manifest["retired_blue_recipes"]
    require(type(files) is dict and MINIMUM_FILES <= files.keys() and all(hex_id(pin, 64) for pin in files.values())
            and type(blue) is dict and blue.keys() == set(UNITS["blue"])
            and all(hex_id(pin, 64) for pin in blue.values()), "incomplete installation file pins")
    validate_runtime_evidence(manifest["runtime"])
    return manifest


def payload_pins(payload):
    return {path: sha256(raw) for path, (_, raw) in payload.items()}


def authority_payload(repo, manifest, profile):
    """Reproduce the exact dependency set and verify every approved blob."""
    payload = authority_closure(repo, manifest["authority_commit"], manifest["authority_tree"])
    files = payload_pins(payload)
    helpers = profile["pipeline"]["helpers"]
    require(type(helpers) is dict and helpers.keys() == set(HELPERS)
            and all(files[path] == pin for path, pin in helpers.items()),
            "protected pipeline helper differs from the reviewed authority")
    require(files == manifest["files"], "authority blob or runtime closure differs from its reviewed pin")
    return payload


def settled_predecessor(state, directory, baseline):
    from scripts.prod_agent.relay_vps import exact_remote

    row = state.get("worker_relay") or {}
    previous = target(row.get("target"))
    deployed = state.get("deployed") or {}
    observed = row.get("observed") or {}
    require(state["lock"] is None and state.get("native_queue") is None
            and not ds.native_blocked(directory, state)
            and not os.path.lexists(directory / ds.NATIVE_GUARD_FILENAME)
            and row.get("phase") == "settled" and row.get("fixture") is False
            and previous["generation"] == state["generation"] == deployed.get("generation")
            and previous["head"] == baseline == deployed.get("sha")
            and previous["attempt"] == deployed.get("outcome_id") and previous["pr"] == deployed.get("pr")
            and exact_remote(previous, row.get("remote"))
            and observed.keys() == {"sha", "route", "identity"}
            and (observed.get("sha"), observed.get("route")) == (baseline, "green")
            and hex_id(observed.get("identity"), 64), "original green settlement is incomplete")
    linked = relay_publication.projection(state, previous, row)
    require(linked["state"] == "linked" and positive(linked["comment_id"]),
            "original settlement publication is not linked")
    return previous, {
        "state_sha256": digest(state), "publication": linked["outcome"],
        "comment_id": linked["comment_id"], "receipt": row["receipt"], "settled_runtime": observed,
    }


@contextmanager
def _locked_paths(paths, pins=None):
    from scripts.prod_agent.relay_v13_linux import existing_lock

    with ExitStack() as locks:
        yield {
            name: locks.enter_context(existing_lock(paths[name], mode, pins[name] if pins else None))
            for name, mode in (("attempt", fcntl.LOCK_EX), ("global", fcntl.LOCK_EX),
                               ("writers", fcntl.LOCK_SH))
        }


def _site_profile_fields(site):
    require(type(site) is dict and SITE_FIELDS <= site.keys() <= SITE_FIELDS | SITE_FALLBACKS
            and all(positive(site[key]) for key in
                    ("report_actor_id", "installation_id", "release_workflow_id", "release_actor_id")),
            "first installation site inputs differ")
    return {key: site[key] for key in SITE_FIELDS}


def _verify_fixed_ports(profile, files):
    for name in ("worker_state", "worker_binding", "release_permit_directory", "seed"):
        path = protected_path(Path(profile[name]), 0, private=True)
        require(path.is_dir(), "fixed input is not a directory: " + name)
    for name, (basename, source) in FIXED_PROGRAMS.items():
        path = Path(profile[name])
        pin = profile[name + "_sha256"]
        require(path == FIXED_PROFILE.with_name(basename) and hex_id(pin, 64) and pin == files[source],
                "fixed port must match its reviewed executable and destination: " + name)
        program = checked_file(path, pin=pin)
        require(program.stat().st_mode & 0o100, "fixed port is not owner executable: " + name)


def verify_seed(profile, legacy):
    seed = protected_path(Path(profile["seed"]), 0, private=True)
    old_seed = Path(legacy["seed"]).resolve()
    require(not seed.is_relative_to(old_seed) and not old_seed.is_relative_to(seed)
            and not os.path.lexists(seed / "objects/info/alternates")
            and not os.path.lexists(seed / "objects/info/http-alternates"),
            "independent private seed required")
    require(relay_git.git(seed, "rev-parse", "--is-bare-repository", "--is-shallow-repository").splitlines()
            == [b"true", b"false"]
            and relay_git.git(seed, "rev-parse", "--absolute-git-dir").strip() == os.fsencode(seed),
            "seed must be a complete independent bare repository")
    baseline = profile["v13_transition"]["baseline"]
    require(profile["authority"] == str(FIXED_AUTHORITY)
            and profile["runtime_base"] == baseline == profile["target"]["head"],
            "fixed seed must match the linked runtime and authority")
    require(commit_tree(seed, baseline) == profile["target"]["tree"], "seed is missing the serving Git tree")
    verified = verify_first_maintenance_baseline(seed, profile, baseline)
    relay_git.git(seed, "rev-list", "--objects", "--missing=error", verified["main_base"],
                  output=subprocess.DEVNULL)
    workflow_path = ".github/workflows/dailycheck-release-request.yml"
    workflow = relay_git.git(seed, "rev-parse", verified["main_base"] + ":" + workflow_path).strip().decode("ascii")
    require(hex_id(workflow, 40) and workflow == profile["release_workflow_blob"],
            "request workflow pin differs from the separately approved maintenance main")


def _settled_green_pins(state):
    pins = state["worker_relay"].get("pr105_green_recipes")
    require(type(pins) is dict and pins.keys() == set(UNITS["green"])
            and all(hex_id(pin, 64) for pin in pins.values()), "linked settlement lacks promoted green recipe pins")
    return pins


def _legacy_mcp_order_changes(legacy, baseline):
    approved = legacy.get("mcp_order_changes_releases", [])
    require(type(approved) is list
            and all(hex_id(sha, 40) and sha in (legacy["runtime_base"], baseline) for sha in approved)
            and len(set(approved)) == len(approved), "invalid legacy MCP order change releases")
    return baseline in approved


def draft_profile(legacy, previous, site, maintenance, *, directory, locks, layout, green_recipes,
                  settled_green):
    """Translate the legacy shape using the linked, serving target supplied by the observer."""
    from scripts.prod_agent.relay_v13 import handover_recipe

    evidence = legacy["pr105_transition"]
    require(type(evidence) is dict and {"blue_recipes", "green_recipes", "control_lock_dir"} <= evidence.keys()
            and previous == target(legacy["target"]),
            "legacy retirement and linked serving target differ")
    require(legacy["routing_mode_proof"] is True and legacy["hosted_verify"] is True,
            "legacy routing and hosted verification must be present")
    require(set(green_recipes) == set(UNITS["green"])
            and {name: sha256(raw) for name, raw in green_recipes.items()} == settled_green,
            "serving green recipes differ from the linked settlement")
    fixed = _site_profile_fields(site)
    fields = LEGACY_FIELDS | (LEGACY_OPTIONAL_FIELDS & legacy.keys())
    profile = {**{key: legacy[key] for key in fields}, **fixed}
    for field in SITE_FALLBACKS:
        require(field in legacy or field in site, "missing site input: " + field)
        require(field not in legacy or field not in site or site[field] == legacy[field],
                "site input changes an existing legacy field: " + field)
        profile[field] = legacy[field] if field in legacy else site[field]
    require(positive(profile["verification_uid"])
            and Path(profile["admin_audit_log"]).is_absolute(), "protected audit path or preview UID unavailable")
    base = previous["head"]
    release = str(Path(profile["release_root"]) / base)
    workflow = (maintenance["manifest"].get("release_request_ci") or {}).get("request_workflow_blob_sha")
    require(hex_id(workflow, 40), "approved first maintenance proof must bind the request workflow")
    profile.update(authority=str(FIXED_AUTHORITY), target=previous, runtime_base=base,
                   baseline_blue=release, baseline_green=release, release_workflow_blob=workflow,
                   first_maintenance_baseline=maintenance)
    recipe_view = SimpleNamespace(profile=profile, directory=directory)
    profile["v13_transition"] = {
        "baseline": base, "baseline_color": "green", "locks": locks, "nginx_layout": layout,
        "control_lock_dir": evidence["control_lock_dir"],
        "baseline_mcp_order_changes": _legacy_mcp_order_changes(legacy, base),
        "green_baseline_recipes": settled_green,
        "blue_recipes": {
            blue: sha256(handover_recipe(recipe_view, green_recipes[green], green))
            for blue, green in zip(UNITS["blue"], UNITS["green"], strict=True)
        },
    }
    return profile


def generate_draft(repo, commit, tree, legacy_raw, site, maintenance):
    """Return review material only. No protected installation path is written."""
    from scripts.prod_agent import relay_v13_linux as linux

    legacy = strict_json_loads(legacy_raw)
    transition = legacy["pr105_transition"]
    directory = protected_path(Path(legacy["state"]), 0, private=True)
    paths = linux.paths(directory, transition)
    payload = authority_closure(repo, commit, tree)
    files = payload_pins(payload)
    with _locked_paths(paths) as fds:
        identities = {name: os.fstat(fd) for name, fd in fds.items()}
        locks = {name: [info.st_dev, info.st_ino] for name, info in identities.items()}
        state = ds.load_state(directory, strict=True)
        previous, _ = settled_predecessor(state, directory, (state.get("deployed") or {}).get("sha"))
        plumbing = legacy["pipeline"]
        unit_dir = Path(plumbing["unit_directory"])
        greens = {name: read_protected(unit_dir / name, 0, private=False) for name in UNITS["green"]}
        route, layout = linux.nginx_identity(read_protected(Path(plumbing["nginx_conf"]), 0, private=False))
        require(route == "green", "linked baseline does not serve through green")
        profile = draft_profile(legacy, previous, site, maintenance, directory=directory, locks=locks,
                                layout=layout, green_recipes=greens, settled_green=_settled_green_pins(state))
        helpers = profile["pipeline"]["helpers"]
        require(type(helpers) is dict and helpers.keys() == set(HELPERS), "legacy pipeline helper set differs")
        profile["pipeline"] = {**plumbing, "helpers": {name: files[name] for name in HELPERS}}
        _verify_fixed_ports(profile, files)
        verify_seed(profile, legacy)
        preflight = Preflight(profile, legacy, transition["blue_recipes"])
        service = preflight.prove(fds)
        runtime = _review_payload_runtime(profile, payload)
        require(preflight.prove(fds) == service
                and read_protected(STATE_PATH, 0) == legacy_raw, "original service changed during review")
        manifest = {
            "version": 2, "authority_commit": commit, "authority_tree": tree, "files": files,
            "retired_blue_recipes": transition["blue_recipes"], "runtime": runtime,
            "legacy_profile_sha256": sha256(legacy_raw), "profile_sha256": sha256(canonical(profile)),
        }
    return {"kind": "review_draft", "manifest": manifest, "profile": profile, "service": service,
            "manifest_sha256": digest(manifest)}


class BaselineView:
    """Supply the existing v13 observer with a settled baseline, without a release claim."""

    fixture = None
    v13 = True

    def __init__(self, profile, authority, legacy):
        self.profile, self.authority = profile, authority
        protected_path(Path(legacy["authority"]), 0)
        self.directory = self.path("state", private=True)
        self.seed = self.path("seed", private=True)
        self.runtime_base = profile["v13_transition"]["baseline"]
        self.legacy_target = target(legacy["target"])
        require(legacy["state"] == profile["state"]
                and legacy["source_db_identity"] == profile["source_db_identity"]
                and legacy.get("external_warehouse_dbs") == profile.get("external_warehouse_dbs")
                and all(legacy["pipeline"][key] == profile["pipeline"][key] for key in (
                    "source_db", "unit_directory", "nginx_conf", "green_access_log", "blue_access_log",
                )), "fixed profile changes the original state, database or routing inputs")

    def path(self, key, private=False):
        return protected_path(Path(self.profile[key]), 0, private=private)

    def state(self):
        return ds.load_state(self.directory, strict=True)

    def source(self):
        from scripts.prod_agent.relay_vps import Server

        Server.source(self)

    def runtime(self, role):
        from scripts.prod_agent.relay_vps import Server

        return Server.runtime(self, role)


class Preflight:
    def __init__(self, profile, legacy, retired_blue, *, authority=FIXED_AUTHORITY):
        from scripts.prod_agent import relay_v13_linux
        from scripts.prod_agent.relay_v13 import V13

        require(profile["authority"] == str(authority)
                and not authority.is_relative_to(Path(legacy["authority"]))
                and not Path(legacy["authority"]).is_relative_to(authority),
                "fixed authority must be separate from the existing relay")
        self.view = BaselineView(profile, authority, legacy)
        self.adapter = V13(self.view)
        self.linux = relay_v13_linux
        self.retired_blue = retired_blue
        original = legacy["pr105_transition"]
        require(retired_blue == original["blue_recipes"]
                and self.adapter.config["control_lock_dir"] == original["control_lock_dir"],
                "fixed profile does not preserve the legacy recipe and control lock pins")

    @contextmanager
    def locked(self):
        with _locked_paths(self.adapter.paths, self.adapter.config["locks"]) as fds:
            yield fds

    def prove(self, fds):
        from scripts.prod_agent.relay_v13 import _systemd, handover_recipe

        view, adapter, linux = self.view, self.adapter, self.linux
        for name, fd in fds.items():
            linux.check_lock(adapter.paths[name], fd, adapter.config["locks"][name])
        state = view.state()
        view.expected, settlement = settled_predecessor(state, view.directory, view.runtime_base)
        require(view.expected == view.legacy_target, "legacy profile does not own the settlement")
        require(adapter.baseline_pins("green") == _settled_green_pins(state),
                "fixed green recipes differ from the linked settlement")
        view.source()
        require(commit_tree(view.seed, view.runtime_base) == view.expected["tree"],
                "protected seed lacks the settled application tree")
        require(adapter.config["baseline_color"] == adapter.route() == "green",
                "fixed handover requires the original green baseline")
        writer = linux.writer_record(adapter.root)
        schema = adapter.database()
        require(writer == {"attempt": view.expected["attempt"], "phase": "serving", "color": "green",
                           "master": linux.inode(adapter.master),
                           "database": view.profile["source_db_identity"]}
                and active_holds(adapter.master) is not None, "original v13 writer or holds differ")
        cgroup_root = Path("/sys/fs/cgroup")
        require((cgroup_root / "cgroup.controllers").is_file(), "v13 drain evidence requires cgroup v2")
        unit_dir = Path(view.profile["pipeline"]["unit_directory"])
        for blue, green in zip(UNITS["blue"], UNITS["green"], strict=True):
            for unit in (blue, green):
                spec = _systemd(unit, "Id", "FragmentPath", "DropInPaths", "Job")
                require(spec["Id"] == unit and spec["FragmentPath"] == str(unit_dir / unit)
                        and not spec["DropInPaths"] and spec["Job"] in {"", "0"},
                        "unexpected service recipe source or pending job")
            spec = _systemd(blue, "MainPID", "ActiveState", "ControlGroup")
            group = "/system.slice/" + blue
            require(spec["MainPID"] == "0" and spec["ActiveState"] in {"inactive", "failed"}
                    and spec["ControlGroup"] in {"", group}, "retired blue writer is present")
            cgroup = cgroup_root / group.lstrip("/")
            if cgroup.exists():
                events = cgroup / "cgroup.events"
                require("populated 0" in events.read_text().splitlines(), "retired blue cgroup is populated")
            raw = read_protected(unit_dir / green, 0, private=False)
            require(sha256(raw) == adapter.baseline_pins("green")[green]
                    and sha256(handover_recipe(view, raw, green)) == adapter.baseline_pins("blue")[blue],
                    "original green or projected blue unit differs")
        adapter._units("blue", self.retired_blue)
        blue_log = Path(view.profile["pipeline"]["blue_access_log"])
        protected_path(blue_log.parent, 0)
        info = blue_log.lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == view.profile["app_uid"]
                and info.st_mode & 0o600 == 0o600 and not info.st_mode & 0o022,
                "retired blue Web access log is unavailable to the approved service principal")
        runtime = view.runtime("previous")
        require((runtime["sha"], runtime["route"]) == (view.runtime_base, "green")
                and view.state() == state and linux.writer_record(adapter.root) == writer
                and adapter.database() == schema and adapter.route() == "green",
                "original service evidence changed during preflight")
        return {
            "baseline": view.runtime_base, "tree": view.expected["tree"], "runtime": runtime,
            "settlement": settlement, "schema": schema, "writer": writer,
            "locks": adapter.config["locks"], "nginx_layout": adapter.config["nginx_layout"],
        }


def _check_installed(path, mode, raw, anchor):
    return (stat.S_IMODE(checked_file(path, private=False, anchor=anchor).stat().st_mode) == mode
            and path.read_bytes() == raw)


def _write(path, mode, raw):
    with path.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fchmod(stream.fileno(), mode)
        os.fsync(stream.fileno())


def _publish_new(source, destination):
    """Atomically publish without replacing a slot, even if an external installer races."""
    libc = ctypes.CDLL(None, use_errno=True)
    old, new = os.fsencode(source), os.fsencode(destination)
    if sys.platform == "linux":
        result = libc.renameat2(-100, old, -100, new, 1)  # AT_FDCWD, RENAME_NOREPLACE
    elif sys.platform == "darwin":
        result = libc.renamex_np(old, new, 4)  # RENAME_EXCL
    else:
        raise ValueError("atomic no-replace publication unavailable")
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)
    sync_dir(destination.parent)


def _review_payload_runtime(profile, payload):
    # Materialize only reviewed bytes in disposable private scratch, never in an installation slot.
    with tempfile.TemporaryDirectory(prefix="fixed-authority-review-") as scratch:
        root = Path(scratch).resolve()
        for path, item in payload.items():
            if path != LAUNCHER_SOURCE:
                destination = root / path
                destination.parent.mkdir(parents=True, exist_ok=True)
                _write(destination, *item)
        return runtime_evidence(profile, root)


class Installation:
    """Publish only to unused slots. A verified launcher is the final published artifact."""

    def __init__(self, payload, profile_raw, authority, profile, launcher, *, anchor=None):
        self.tree = {path: blob for path, blob in payload.items() if path != LAUNCHER_SOURCE}
        self.authority, self.profile, self.launcher = authority, profile, launcher
        self.profile_data = (0o600, profile_raw)
        self.launcher_data = payload[LAUNCHER_SOURCE]
        self.anchor = anchor

    def _check_tree(self):
        expected_dirs = {parent for path in self.tree for parent in Path(path).parents
                         if parent != Path(".")}
        for directory in {Path("."), *expected_dirs}:
            info = protected_path(self.authority / directory, os.geteuid(), anchor=self.anchor).stat()
            require(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o755,
                    "installed authority directory protection differs")
        require({str(path.relative_to(self.authority)) for path in self.authority.rglob("*")}
                == set(self.tree) | {str(path) for path in expected_dirs}
                and all(_check_installed(self.authority / path, *data, self.anchor)
                        for path, data in self.tree.items()), "installed authority manifest differs")

    def readback(self, *, complete=True):
        for path in (self.authority, self.profile, self.launcher):
            protected_path(path.parent, os.geteuid(), anchor=self.anchor)
        authority, profile, launcher = (
            os.path.lexists(path) for path in (self.authority, self.profile, self.launcher)
        )
        require(not profile or authority, "fixed profile exists without its authority")
        require(not launcher or profile, "fixed launcher exists without its profile")
        if authority:
            self._check_tree()
        if profile:
            require(_check_installed(self.profile, *self.profile_data, self.anchor),
                    "installed fixed profile differs")
        if launcher:
            require(_check_installed(self.launcher, *self.launcher_data, self.anchor),
                    "installed fixed launcher differs")
        require(not complete or launcher, "protected installation is incomplete")
        return {"authority": authority, "profile": profile, "launcher": launcher}

    def _publish_tree(self):
        with tempfile.TemporaryDirectory(prefix=".fixed-authority-", dir=self.authority.parent) as scratch:
            tree = Path(scratch)
            for path, data in self.tree.items():
                file = tree / path
                file.parent.mkdir(parents=True, exist_ok=True)
                _write(file, *data)
            dirs = [path for path in tree.rglob("*") if path.is_dir()]
            for directory in sorted(dirs, key=lambda path: len(path.parts), reverse=True) + [tree]:
                directory.chmod(0o755)
                sync_dir(directory)
            _publish_new(tree, self.authority)

    def _publish_file(self, path, data):
        with tempfile.TemporaryDirectory(prefix=".fixed-file-", dir=path.parent) as scratch:
            source = Path(scratch) / "payload"
            _write(source, *data)
            _publish_new(source, path)

    def prepare(self, verify_boundary, *, verify_authority):
        installed = self.readback(complete=False)
        if not installed["authority"]:
            verify_boundary()
            self._publish_tree()
        self._check_tree()
        verify_authority(self.authority)
        if not installed["profile"]:
            verify_boundary()
            self._publish_file(self.profile, self.profile_data)
        if not installed["launcher"]:
            verify_boundary()
            self.readback(complete=False)
            self._publish_file(self.launcher, self.launcher_data)
        return self.readback()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    draft = commands.add_parser("draft", help="emit a read-only installation proposal")
    draft.add_argument("--repo", type=Path, required=True)
    draft.add_argument("--authority-commit", required=True)
    draft.add_argument("--authority-tree", required=True)
    draft.add_argument("--site-inputs", type=Path, required=True)
    draft.add_argument("--site-inputs-sha256", required=True)
    draft.add_argument("--baseline-manifest", type=Path, required=True)
    draft.add_argument("--baseline-sha256", required=True)
    for name in ("inspect", "prepare", "readback"):
        command = commands.add_parser(name)
        command.add_argument("--repo", type=Path, required=True)
        command.add_argument("--manifest", type=Path, required=True)
        command.add_argument("--manifest-sha256", required=True)
        command.add_argument("--profile", type=Path, required=True)
        if name == "prepare":
            command.add_argument("--inspection-sha256", required=True)
    args = parser.parse_args()
    require(sys.platform == "linux" and os.geteuid() == 0 and sys.flags.isolated
            and sys.dont_write_bytecode and not sys.flags.optimize, "protected root Linux execution required")
    repo = protected_path(args.repo, 0, private=True)
    if args.operation == "draft":
        site = strict_json_loads(_approved_file(args.site_inputs, args.site_inputs_sha256))
        baseline = strict_json_loads(read_protected(args.baseline_manifest, 0))
        require(hex_id(args.baseline_sha256, 64) and digest(baseline) == args.baseline_sha256,
                "independently approved maintenance manifest required")
        maintenance = {"manifest": baseline, "approved_sha256": args.baseline_sha256}
        result = generate_draft(repo, args.authority_commit, args.authority_tree,
                                read_protected(STATE_PATH, 0), site, maintenance)
    else:
        result = run_install_operation(args, repo)
    print(canonical(result).decode())


def run_install_operation(args, repo):
    manifest = load_install_manifest(args.manifest, args.manifest_sha256)
    profile_raw = _approved_file(args.profile, manifest["profile_sha256"])
    profile = strict_json_loads(profile_raw)
    legacy_raw = _approved_file(STATE_PATH, manifest["legacy_profile_sha256"])
    legacy = strict_json_loads(legacy_raw)
    payload = authority_payload(repo, manifest, profile)
    _verify_fixed_ports(profile, manifest["files"])
    verify_seed(profile, legacy)
    install = Installation(payload, profile_raw, FIXED_AUTHORITY, FIXED_PROFILE, FIXED_LAUNCHER)
    preflight = Preflight(profile, legacy, manifest["retired_blue_recipes"])
    with preflight.locked() as fds:
        service = preflight.prove(fds)
        approval = digest({"manifest": args.manifest_sha256, "service": service})

        def verify_authority(authority):
            require(runtime_evidence(profile, authority) == manifest["runtime"],
                    "fixed runtime or imports differ from the reviewed installation")

        if args.operation == "prepare":
            def verify_boundary():
                _approved_file(STATE_PATH, manifest["legacy_profile_sha256"])
                require(preflight.prove(fds) == service, "inspected service boundary has changed")
            require(approval == args.inspection_sha256, "prepare differs from its inspected evidence")
            require(_review_payload_runtime(profile, payload) == manifest["runtime"],
                    "fixed runtime or imports differ before installation")
            installed = install.prepare(verify_boundary, verify_authority=verify_authority)
            verify_boundary()
        else:
            installed = install.readback(complete=args.operation == "readback")
            if installed["authority"]:
                verify_authority(install.authority)
            else:
                require(_review_payload_runtime(profile, payload) == manifest["runtime"],
                        "fixed runtime or imports differ before installation")
        return {"operation": args.operation, "inspection_sha256": approval,
                "service": service, "installed": installed}


if __name__ == "__main__":
    main()
