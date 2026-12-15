"""Replay private release manifests through the fixed offline engine fixture."""

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ports  # noqa: E402 - isolated launcher adds only this fixture directory

TICKET = "W2-000000-00000000"
BODY = "Synthetic pre-merge reconstruction for an offline history replay."
STAGES = ("up", "verify", "promote", "switch", "observe")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def ensure(test, message):
    if not test:
        raise ValueError(message)


def private(path, data):
    from scripts.prod_agent.relay_protocol import save_file
    save_file(path, data)


def load_manifest(stream):
    payload = stream.read(2 * 1024 * 1024 + 1)
    ensure(0 < len(payload) <= 2 * 1024 * 1024, "private replay manifest size")
    manifest = json.loads(payload)
    cases = manifest.get("samples") if isinstance(manifest, dict) else None
    ensure(isinstance(cases, list) and 0 < len(cases) <= 128, "private replay manifest cases")
    seen = set()
    for sample in cases:
        ensure(isinstance(sample, dict), "private replay case shape")
        number = sample.get("number")
        ensure(type(number) is int and number > 0 and number not in seen, "private replay case ID")
        seen.add(number)
        for key in ("baseRefOid", "headRefOid"):
            ensure(isinstance(sample.get(key), str) and re.fullmatch(r"[0-9a-f]{40}", sample[key]),
                   "private replay commit identity")
        ensure(isinstance(sample.get("files"), list)
               and isinstance(sample.get("mergeCommit"), dict)
               and isinstance(sample.get("historical_successful_job_ids"), dict),
               "private replay case evidence")
    return cases


def git_facts(seed, sample):
    from scripts.prod_agent import relay_git

    def git(*args):
        return relay_git.git(seed, *args)

    base, head = sample["baseRefOid"], sample["headRefOid"]
    trees = {}
    for sha in (base, head):
        raw = git("cat-file", "commit", sha)
        ensure(relay_git.git(seed, "hash-object", "-t", "commit", "--stdin", input=raw).decode().strip() == sha,
               "exact commit content hash differs")
        trees[sha] = git("rev-parse", sha + "^{tree}").decode().strip()
    ancestry = capture(lambda: git("merge-base", base, head).decode().strip())
    merge_base = ancestry.get("result")
    if merge_base is None:
        ancestry["shallow_boundaries_from_head"] = sorted(
            set(git("rev-list", head).decode().splitlines())
            & set((seed / "shallow").read_text().splitlines())
        ) if (seed / "shallow").is_file() else []
    numstat = git("diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--numstat", "-z", base, head)
    counts = {}
    for line in numstat.split(b"\x00")[:-1]:
        added, removed, path = line.decode().split("\t", 2)
        counts[path] = [int(added), int(removed)] if added != "-" else [None, None]
    statuses = git("diff", "--no-renames", "--name-status", "-z", base, head).decode().split("\x00")[:-1]
    names = {"A": "ADDED", "M": "MODIFIED", "D": "DELETED"}
    observed = {path: [names.get(status, status), *counts[path]]
                for status, path in zip(statuses[::2], statuses[1::2], strict=True)}
    expected = {row["path"]: [row["changeType"], row["additions"], row["deletions"]] for row in sample["files"]}
    patch = git("diff", "--no-renames", "--no-ext-diff", "--no-textconv", "--binary", "--full-index", base, head)
    return {"head": head, "base": base, "head_tree": trees[head], "base_tree": trees[base],
            "merge_base": merge_base, "ancestry": ancestry,
            "historical_merge_matches_head": sample["mergeCommit"]["oid"] == head,
            "patch_sha256": sha256(patch), "changed_paths": observed,
            "inventory_match": observed == expected,
            "inventory_differences": {p: {"git": observed.get(p), "inventory": expected.get(p)}
                                      for p in sorted(observed.keys() | expected.keys())
                                      if observed.get(p) != expected.get(p)}}


def prepare_case(run, sample, facts, parent, lane):
    from forge import ACTOR, CI_RUN, REPORTER, WORKFLOW_ID, Forge

    from scripts.blue_green import deploy_state as ds
    from scripts.blue_green.publication_authority import (
        GITHUB_SOURCE_IDENTITY,
        SOURCE_KEYS,
        resolve_source_binding,
    )
    from scripts.prod_agent.relay_protocol import digest

    case = parent / lane
    case.mkdir(mode=0o700)
    state, worker, binding, permits = (case / name for name in ("state", "worker", "binding", "permits"))
    for path in (state, worker, binding, permits):
        path.mkdir(mode=0o700)
    number = sample["number"]
    source = dict(zip(SOURCE_KEYS, ("github", *GITHUB_SOURCE_IDENTITY, "issue", 923751), strict=True))
    bindings = {"version": 1, "bindings": [{
        "pr": number, "public": ds.PUBLIC_CODE_HOSTING, "source": source,
        "issue_identities": {"public": {"number": number, "id": 10000 + number}, "source": {"id": 923752}},
    }]}
    for directory in (state, binding):
        private(directory / "bindings.json", bindings)
    candidate = {
        "pr": number, "pr_id": 10000 + number, "pr_node": f"PR_offline_{number}",
        "ref": f"refs/heads/replay/pr-{number}", "generation": 21,
        "attempt": sha256(f"{TICKET}:{number}:{lane}".encode())[:32],
        "head": facts["head"], "base": facts["base"], "tree": facts["head_tree"],
        "source": resolve_source_binding(binding, number).binding_sha256,
    }
    current = ds._empty_state()
    current.update(generation=20, deployed={"sha": candidate["base"], "generation": 20, "pr": 800})
    ds.save_state(state, current)
    ports.write(case / "route.json", {"route": "blue", "sha": candidate["base"]})
    ports.write(case / "control.json", {"fail_observation": lane == "unhealthy"})
    workflow = b"# offline replay synthetic workflow response v1\n"
    blob = hashlib.sha1(b"blob " + str(len(workflow)).encode() + b"\x00" + workflow).hexdigest()
    profile = {
        "state": str(state), "authority": str(run / "engine"), "seed": str(run / "seed.git"),
        "worker_state": str(worker), "worker_binding": str(binding), "report_actor_id": REPORTER,
        "fixture_observation_seconds": 1, "fixture_fetch_url": ports.LOCAL_GIT,
        "release_workflow_id": WORKFLOW_ID, "release_actor_id": ACTOR, "release_workflow_blob": blob,
        "release_permit_directory": str(permits),
    }
    sentinel = run / "git-fixture-marker"
    profile["fixture_ca"] = str(sentinel)
    for kind, key in (("stage", "fixture_executor"), ("approval", "release_approval_checker")):
        script = case / kind
        script.write_text(f"#!{sys.executable} -I\nimport runpy, sys\n"
                          f"sys.dont_write_bytecode = True\n"
                          f"sys.argv[1:1] = [{kind!r}, {str(case)!r}]\n"
                          f"runpy.run_path({str(HERE / 'ports.py')!r}, run_name='__main__')\n")
        script.chmod(0o700)
        profile[key], profile[key + "_sha256"] = str(script), sha256(script.read_bytes())
    profile_path = case / "profile.json"
    private(profile_path, profile)

    issued = int(time.time()) - 120
    expiry = issued + 60 if lane == "expired" else issued + 1800
    permit = {
        "version": 1, "ticket": TICKET, "approval": "A-" + candidate["attempt"], "target": candidate,
        "issued_at": issued, "expires_at": expiry, "actor_id": ACTOR, "ci_run": CI_RUN, "ci_attempt": 1,
        "approved_body_sha256": sha256(BODY.encode()), "runtime_base": candidate["base"],
    }
    alternate_id = sha256(f"competing:{candidate['attempt']}".encode())[:32]
    alternate = dict(permit, approval="A-" + alternate_id, target=dict(candidate, attempt=alternate_id))
    all_permits = [permit, alternate] if lane == "unhealthy" else [permit]
    forge = Forge(candidate, sample, BODY, blob, issued, failing_ci=lane == "failed_ci")
    approvals = {}
    for row in all_permits:
        attempt = row["target"]["attempt"]
        private(permits / (attempt + ".json"), row)
        approvals[attempt] = [row["ticket"], row["approval"], digest(row)]
        forge.add_request(attempt)
    private(case / "approvals.json", approvals)
    return case, profile_path, state, permit, alternate_id, forge


def capture(call, *args, **kwargs):
    try:
        return {"result": call(*args, **kwargs)}
    except Exception as exc:
        failure = {"type": type(exc).__name__, "message": str(exc), "traceback": traceback.format_exc()}
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            failure["stderr"] = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else exc.stderr
        return {"error": failure}


def run_lane(run, sample, facts, parent, lane):
    from scripts.blue_green import deploy_state as ds
    from scripts.hosting import AccessRole
    from scripts.prod_agent import lightweight_release_engine as engine
    from scripts.prod_agent import lightweight_release_request as request
    from scripts.prod_agent.relay_worker import Worker

    case, profile, state, permit, alternate_id, forge = prepare_case(run, sample, facts, parent, lane)
    candidate = permit["target"]
    attempt = candidate["attempt"]

    def client(_worker, phase, role=AccessRole.READ):
        return forge.client(role), int(time.time()) + 300

    # These adapters are local to this runner. The server, admission, lifecycle,
    # publication and sealed-FD stage child all use the pinned engine source.
    original_client = Worker.client
    Worker.client = client
    manager = engine.LightweightReleaseEngine(profile, fixture_root=run, poll_interval=0.05, stage_timeout=15)
    try:
        first = capture(lambda: manager.execute(attempt))
        first_writes = list(forge.writes)
        replay = capture(lambda: manager.execute(attempt)) if lane in {"happy", "unhealthy"} else {}
        competitor = capture(lambda: manager.execute(alternate_id)) if lane == "unhealthy" else {}
    finally:
        Worker.client = original_client

    with closing(sqlite3.connect(f"file:{state / 'lightweight-release-claims.sqlite3'}?mode=ro", uri=True)) as conn:
        has_claim_table = conn.execute("SELECT 1 FROM sqlite_master WHERE name='lightweight_release_claim'").fetchone()
        claims = conn.execute(
            "SELECT attempt,request_run,start_intent_at,confirmed_failure FROM lightweight_release_claim"
        ).fetchall() if has_claim_table else []
    saved_state = ds.load_state(state, strict=True)
    actual = saved_state.get("worker_relay")
    public = saved_state.get("publications", {}).get(attempt) or {}
    stages_file = case / "stage-calls.jsonl"
    operations = [json.loads(line) for line in stages_file.read_text().splitlines()] if stages_file.exists() else []
    route = ports.read(case / "route.json")
    stage_names = [entry["operation"] for entry in operations]
    result = {"first": first, "duplicate": replay, "second_permit_same_head": competitor,
              "claims": claims, "published_link": public.get("state"), "comment_count": len(forge.comments),
              "fixture_hosting_writes": forge.writes, "first_hosting_writes": first_writes,
              "fixture_main": forge.main, "fixture_merged": forge.pr["merged"], "fixture_runtime": route,
              "relay": actual, "stages": operations}

    if lane in {"happy", "unhealthy"} and actual:
        observed = actual.get("observed") or actual.get("rollback_runtime") or {}
        projected = capture(lambda: request.terminal_result(
            permit, actual, actual_main=forge.main, remote_pr=forge.pr, comment={},
            live_runtime={"web_sha": route["sha"], "mcp_sha": route["sha"],
                          "healthy": True, "identity": observed.get("identity")},
            report_actor_id=forge.config.repo_id, report_status={},
        ))
        result["production_terminal_projection"] = projected

    errors = []
    if lane in {"expired", "failed_ci"}:
        expected = "release approval or pause changed" if lane == "expired" else "checks_failed"
        if expected not in first.get("error", {}).get("message", "") or claims or actual or operations or forge.writes:
            errors.append("expected refusal before any claim, start, stages or forge mutation")
    else:
        target_phase = "settled" if lane == "happy" else "rolled_back"
        if any((x.get("result", {}).get("outcome"), x.get("result", {}).get("phase")) != ("fixture", target_phase)
               for x in (first, replay)) or actual is None or actual.get("phase") != target_phase:
            errors.append(f"expected {target_phase} fixture terminal on first call and identical-request resume")
        if len(claims) != 1 or claims[0][0] != attempt or not claims[0][2] or claims[0][3] is not None:
            errors.append("expected exactly one durable local start intent and zero production failure receipts")
        if stage_names.count("up") != 1 or stage_names.count("switch") != 1:
            errors.append("expected exactly one startup and switch")
        if actual is not None and ([entry["stage"] for entry in actual["journal"]] != list(STAGES)
                                   or actual.get("source_method") != "anonymous_https"):
            errors.append("expected the entire journal and fixed direct-object admission")
        if list(state.rglob("*.bundle")):
            errors.append("fixed direct-object admission created a bundle")
        if public.get("state") != "linked" or len(forge.comments) != 1 or first_writes != forge.writes:
            errors.append("expected exactly one synthetic report linked and no duplicate POST")
        if "terminal identity is unconfirmed" not in result.get(
                "production_terminal_projection", {}).get("error", {}).get("message", ""):
            errors.append("expected fixture status to be rejected as a production terminal receipt")
        if lane == "happy":
            if (forge.writes != ["compare_and_swap", "comment"] or forge.main != candidate["head"]
                    or route != {"route": "green", "sha": candidate["head"]}
                    or not actual or actual.get("samples", 0) < 2):
                errors.append("expected healthy H readbacks and one simulated fast-forward")
        elif (forge.writes != ["comment"] or forge.main != candidate["base"]
              or route != {"route": "blue", "sha": candidate["base"]} or stage_names.count("rollback") != 1
              or not actual or actual.get("failed_stage") != "observe"
              or "earlier release still requires reconciliation" not in competitor.get("error", {}).get("message", "")):
            errors.append("expected observe failure, confirmed B rollback and distinct-permit refusal")
    return {**result, "assertion_failures": errors}


def snapshot(source, target):
    def hashes(root):
        return {str(path.relative_to(root)): sha256(path.read_bytes())
                for path in sorted((root / "scripts").rglob("*.py"))}
    before = hashes(source)
    target.mkdir()
    shutil.copytree(source / "scripts", target / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    copied = hashes(target)
    ensure(before == copied == hashes(source), "integration source changed during copy")
    return copied


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--objects", required=True, type=Path)
    parser.add_argument("--engine", required=True, type=Path)
    parser.add_argument("--engine-revision", required=True)
    args = parser.parse_args()
    ensure(re.fullmatch(r"[0-9a-f]{40}", args.engine_revision), "exact engine revision required")
    ensure(sys.platform == "linux" and os.geteuid() == 0 and sys.flags.isolated,
           "requires isolated Linux/root")
    active_interfaces = {
        name for _, name in socket.if_nameindex()
        if int(Path(f"/sys/class/net/{name}/flags").read_text(), 16) & 1
    }
    ensure(active_interfaces == {"lo"} and len(Path("/proc/net/route").read_text().splitlines()) == 1,
           "requires an isolated Linux/root network namespace with loopback only")
    samples = load_manifest(sys.stdin.buffer)
    run = Path(tempfile.mkdtemp(dir="/scratch", prefix="release-replay-")).resolve()
    snapshot(args.engine, run / "engine")
    sys.path.insert(0, str(run / "engine"))
    from scripts.prod_agent import relay_git, relay_vps

    child_entry = (
        f"import sys;sys.path.insert(0,{str(HERE)!r});"
        "sys.path.insert(0,sys.argv[1]);import ports;ports.git_port();"
    )
    relay_vps.ENTRY = child_entry + relay_vps.ENTRY
    seed = relay_git.make_store(run / "seed.git")
    shutil.copytree(args.objects / "objects", seed / "objects", dirs_exist_ok=True)
    missing_boundaries = {}
    source_shallow = args.objects / "shallow"
    if source_shallow.is_file():
        source_boundaries = source_shallow.read_text().splitlines()
        for sha in source_boundaries:
            header = relay_git.git(seed, "cat-file", "commit", sha).split(b"\n\n", 1)[0]
            parents = [line[7:].decode() for line in header.splitlines() if line.startswith(b"parent ")]
            available = capture(
                relay_git.git, seed, "cat-file", "--batch-check=%(objectname) %(objecttype)",
                input=("".join(parent + "\n" for parent in parents)).encode(),
            )
            ensure("result" in available, "unable to inspect the transferred shallow object graph")
            missing = [row.split()[0] for row in available["result"].decode().splitlines() if not row.endswith(" commit")]
            if missing:
                missing_boundaries[sha] = missing
        if missing_boundaries:
            (seed / "shallow").write_text("".join(sha + "\n" for sha in missing_boundaries))
    (run / "git-fixture-marker").write_text("offline adapter sentinel, not a TLS certificate\n")
    ports.git_port()
    passed = 0
    for ordinal, sample in enumerate(samples, start=1):
        parent = run / str(ordinal)
        parent.mkdir(mode=0o700)
        git = capture(git_facts, seed, sample)
        if "result" not in git:
            print(f"case {ordinal}: exact Git verification failed", flush=True)
            continue
        facts = git["result"]
        health_result = capture(ports.candidate_health, seed, parent, facts["base"], facts["head"])
        healthy = health_result.get("result", {})
        lanes = {lane: capture(run_lane, run, sample, facts, parent, lane)
                 for lane in ("happy", "unhealthy", "expired", "failed_ci")}
        git_ok = (facts["inventory_match"] and facts["merge_base"] == facts["base"]
                  and facts["historical_merge_matches_head"])
        health_ok = set(healthy) == {"base", "head"} and all(
            data.get(port, {}).get("status_code") == 200
            for data in healthy.values() for port in ("web", "mcp"))
        lane_ok = {lane: entry.get("result", {}).get("assertion_failures") == []
                   for lane, entry in lanes.items()}
        if git_ok and health_ok and all(lane_ok.values()):
            passed += 1
        # Only positional case labels and outcome categories leave the container.
        outcome = ", ".join(f"{lane}={'passed' if ok else 'failed'}" for lane, ok in lane_ok.items())
        print(f"case {ordinal}: git={git_ok}, health={health_ok}, {outcome}", flush=True)
    print(json.dumps({"engine_revision": args.engine_revision, "cases": len(samples),
                      "full_offline_cases": passed, "production_acceptance": "unobserved"}), flush=True)
    return 0 if passed == len(samples) else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        print("offline replay could not verify the supplied environment or manifest", file=sys.stderr)
        raise SystemExit(1) from None
