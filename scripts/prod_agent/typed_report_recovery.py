"""One-shot, administrator-authorized recovery of an uncertain typed release report.

This command is intentionally pinned to PR 97 generation 62 and its original
attempt. A durable local reservation is written before its only possible POST.
After a reservation exists, every invocation is reconciliation-only.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

EXPECTED = {
    "pr": 97,
    "generation": 62,
    "attempt": "739c278f36ca432292c4fda9252c51b4",
    "head": "bf11e68192d326d4acade3a6c6a5dde06a73dfc6",
    "receipt": "8d74ed02-951b-4ffe-9dc3-ec70d25465f9",
    "actor": 345924843,
    "outcome": "8be9ab14b6b488f75f87008c787d467772251be5df08428aa2f71e5612b701cb",
    "base": "f406e44cd68a55ae523d9d69d20f30a1e2639304",
    "ref": "refs/heads/fix/issue-94-compat-ci",
    "source": "4e3715b8741e4d176612dd146088ec580668a82544cec4159be0e7d917b7f943",
    "tree": "d63654321bc2d6d81375f7d306914c1452c0542d",
    "pr_id": 5793448331,
    "pr_node": "PR_kwDOVl3HNc8AAAABWVEBiw",
}
PROJECT = "repos/DUIDUI-Studio/DailyCheck"
COMMENT_ROUTE = PROJECT + "/issues/97/comments"
ISSUE_URL = "https://api.github.com/repos/DUIDUI-Studio/DailyCheck/issues/97"
RECOVERY_INTENT = Path(
    "/Users/ericmr/Library/Application Support/LucyV2/state/runs/"
    "W2-261212-DA5607F4.T005/attempt-2/outputs/pr97-gen62-recovery-intent.json"
)
PROFILE_PATH = Path(
    "/Users/ericmr/.local/state/dailycheck/release-relay/pr97-prepared-20261212/"
    "operator-pr97-bf11e68-gen62/profile.json"
)
WORKER_STATE_PATH = Path(
    "/Users/ericmr/.local/state/dailycheck/release-relay/pr97-prepared-20261212/"
    "operator-pr97-bf11e68-gen62/state"
)


class RecoveryError(RuntimeError):
    pass


class UncertainTransport(RecoveryError):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def existing_lock_file(directory: Path, name: str):
    """Open the already-created original lock inode read-only for flock fencing."""
    path = directory / name
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
        or info.st_mode & 0o022
    ):
        os.close(fd)
        raise RecoveryError("original lock inode is not protected")
    return os.fdopen(fd, "rb")


def write_once(path: Path, value):
    parent = path.parent.lstat()
    if not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid() or parent.st_mode & 0o022:
        raise RecoveryError("recovery artifact directory is writable by another user")
    payload = canonical(value)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def replace_durable(path: Path, value):
    fd, name = tempfile.mkstemp(prefix=".recovery-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(canonical(value))
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, 0o600)
        os.replace(name, path)
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        Path(name).unlink(missing_ok=True)


def read_intent(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_mode & 0o077
        ):
            raise RecoveryError("recovery intent file is not private and owned")
        stream_fd = fd
        fd = -1
        with os.fdopen(stream_fd, "rb") as stream:
            value = json.loads(stream.read(65536))
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(value, dict) or value.get("version") != 1:
        raise RecoveryError("recovery intent malformed")
    return value


def matching_comment(comments, marker, body, issue_url, actor):
    marked = [row for row in comments if marker in str(row.get("body", ""))]
    if len(marked) > 1:
        raise RecoveryError("multiple comments share the exact publication marker")
    if not marked:
        return None
    row = marked[0]
    if (
        row.get("body") != body
        or row.get("issue_url") != issue_url
        or row.get("user", {}).get("id") != actor
        or type(row.get("id")) is not int
        or row["id"] <= 0
    ):
        raise RecoveryError("publication marker has conflicting body, destination, or author")
    return row["id"]


class GhClient:
    """Thin gh adapter. It never includes credential values in errors or output."""

    def __init__(self):
        self.env = {
            k: os.environ[k] for k in ("HOME", "GH_CONFIG_DIR", "PATH", "LANG") if k in os.environ
        }
        self.env.pop("GH_TOKEN", None)
        self.env.pop("GITHUB_TOKEN", None)
        try:
            token = (
                subprocess.run(
                    ["/opt/homebrew/bin/gh", "auth", "token", "--hostname", "github.com"],
                    env=self.env,
                    capture_output=True,
                    timeout=10,
                    check=True,
                )
                .stdout.decode()
                .strip()
            )
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as exc:
            raise RecoveryError("approved GitHub session unavailable") from exc
        if not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
            raise RecoveryError("approved GitHub session malformed")
        # Pin one in-memory credential for the entire invocation; never print or persist it.
        self.env["GH_TOKEN"] = token

    def api(self, path, *args, payload=None, paginate=False, pass_fds=()):
        cmd = ["/opt/homebrew/bin/gh", "api", "--hostname", "github.com", path]
        if paginate:
            cmd += ["--paginate", "--slurp"]
        cmd += list(args)
        try:
            result = subprocess.run(
                cmd,
                input=None if payload is None else canonical(payload),
                env=self.env,
                capture_output=True,
                timeout=50,
                check=False,
                pass_fds=pass_fds,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise UncertainTransport("GitHub request transport uncertain") from exc
        if result.returncode:
            raise UncertainTransport("GitHub request failed or was uncertain")
        try:
            return json.loads(result.stdout)
        except (ValueError, UnicodeDecodeError) as exc:
            raise UncertainTransport("GitHub response malformed") from exc

    def verify_repository(self):
        actor = self.api("user")
        repo = self.api(PROJECT)
        if (actor.get("login"), actor.get("id")) != ("blairchen819-sudo", EXPECTED["actor"]):
            raise RecoveryError(
                "configured GitHub identity is not the approved report administrator"
            )
        if (
            repo.get("id") != 1448986421
            or repo.get("visibility") != "public"
            or repo.get("permissions", {}).get("admin") is not True
        ):
            raise RecoveryError("report destination identity or admin permission changed")
        return repo

    def verify_admin(self):
        self.verify_repository()

    def get(self, path):
        return self.api(path.lstrip("/"))

    def pages(self):
        pages = self.api(COMMENT_ROUTE + "?per_page=100", paginate=True)
        if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
            raise RecoveryError("complete comment pagination could not be verified")
        return [row for page in pages for row in page]

    def comment(self, comment_id):
        return self.api(PROJECT + "/issues/comments/" + str(comment_id))

    def post(self, body, guard_fd, worker_fd):
        # gh inherits both original locks; the parent retains them through reconciliation.
        if guard_fd is None or worker_fd is None:
            raise RecoveryError("original report and worker locks are required for POST")
        return self.api(
            COMMENT_ROUTE,
            "--method",
            "POST",
            "--input",
            "-",
            payload={"body": body},
            pass_fds=(guard_fd, worker_fd),
        )


def publication_facts(worker, gh):
    from scripts.blue_green.deploy_report import (
        PublicDeployFacts,
        _payload_digest,
        publication_marker,
        render_public,
    )
    from scripts.prod_agent.relay_protocol import digest

    target = worker.expected
    target_expected = {
        "pr": EXPECTED["pr"],
        "generation": EXPECTED["generation"],
        "attempt": EXPECTED["attempt"],
        "head": EXPECTED["head"],
        "base": EXPECTED["base"],
        "ref": EXPECTED["ref"],
        "source": EXPECTED["source"],
        "tree": EXPECTED["tree"],
        "pr_id": EXPECTED["pr_id"],
        "pr_node": EXPECTED["pr_node"],
    }
    if target != target_expected:
        raise RecoveryError("bound release target changed")
    worker.source()
    status = worker.ssh("status")
    snapshot = worker.ssh("report_status")
    pub = snapshot.get("publication", {})
    if (
        snapshot.get("phase") != "settled"
        or status.get("phase") != "settled"
        or status.get("live") is not True
        or status.get("receipt") != EXPECTED["receipt"]
        or snapshot.get("phase") != status.get("phase")
        or pub.get("state") not in {"uncertain", "linked"}
        or not re.fullmatch(r"[0-9a-f]{32}", pub.get("intent", ""))
    ):
        raise RecoveryError("signed terminal/report status is not the approved uncertain outcome")
    expected_comment = status.get("publication", {}).get("comment_id", 0)
    if (pub["state"] == "uncertain" and (pub.get("comment_id") != 0 or expected_comment != 0)) or (
        pub["state"] == "linked"
        and (pub.get("comment_id") <= 0 or expected_comment != pub.get("comment_id"))
    ):
        raise RecoveryError("signed publication readback changed")
    facts = PublicDeployFacts(**pub["facts"])
    body = render_public(facts)
    if (
        facts.pr != EXPECTED["pr"]
        or facts.sha != EXPECTED["head"]
        or facts.receipt != EXPECTED["receipt"]
        or pub.get("outcome") != EXPECTED["outcome"]
        or pub.get("outcome")
        != digest({"target": target, "payload": _payload_digest(body), "receipt": facts.receipt})
    ):
        raise RecoveryError("typed outcome does not match the signed target and body")
    remote = worker.remote(gh, merged=True)
    if (
        remote.get("head") != EXPECTED["head"]
        or remote.get("main") != EXPECTED["head"]
        or status.get("remote") != remote
    ):
        raise RecoveryError("GitHub target or main drifted")
    marker = publication_marker(facts)
    return status, pub, body, marker


def recover(worker, gh, *, execute=False, guard_fd=None, worker_fd=None):
    from scripts.prod_agent.relay_protocol import digest

    gh.verify_admin()
    status, pub, body, marker = publication_facts(worker, gh)
    body_hash = hashlib.sha256(body.encode()).hexdigest()
    binding = {
        "target": worker.expected,
        "outcome": pub["outcome"],
        "intent": pub["intent"],
        "body_sha256": body_hash,
        "actor": EXPECTED["actor"],
    }
    binding_hash = digest(binding)
    comments = gh.pages()
    comment_id = matching_comment(comments, marker, body, ISSUE_URL, EXPECTED["actor"])
    if pub["state"] == "linked" and comment_id != pub["comment_id"]:
        raise RecoveryError("linked signed comment is missing or changed")

    intent_path = RECOVERY_INTENT
    if intent_path.exists():
        intent = read_intent(intent_path)
        if intent.get("binding_sha256") != binding_hash or intent.get("binding") != binding:
            raise RecoveryError("persisted recovery intent belongs to another target or outcome")
        if intent.get("post_consumed") is True:
            # A reserved attempt is never replayed, even after restart or timeout.
            pass
        elif intent.get("post_consumed") is not False:
            raise RecoveryError("recovery intent state malformed")
    else:
        if not execute:
            raise RecoveryError("explicit administrator recovery execution flag required")
        intent = {
            "version": 1,
            "binding": binding,
            "binding_sha256": binding_hash,
            "prior_uncertain_preserved": True,
            "post_consumed": comment_id is not None,
            "created_at": int(time.time()),
            "marker": marker,
            "body": body,
            "state": "exact_comment_observed" if comment_id is not None else "recovery_authorized",
        }
        if comment_id is not None:
            intent["comment_id"] = comment_id
        write_once(intent_path, intent)

    if comment_id is None and intent["post_consumed"] is False:
        if not execute:
            raise RecoveryError("explicit administrator recovery execution flag required for POST")
        current_status, current_pub, current_body, current_marker = publication_facts(worker, gh)
        if (
            current_status != status
            or current_pub != pub
            or current_body != body
            or current_marker != marker
        ):
            raise RecoveryError("target or typed report changed before the reserved POST")
        # Mark the sole POST as consumed and fsync before any network write.
        intent["post_consumed"] = True
        intent["post_reserved_at"] = int(time.time())
        intent["state"] = "post_consumed_uncertain"
        replace_durable(intent_path, intent)
        # Pagination is repeated immediately before the sole POST under both held locks.
        comment_id = matching_comment(gh.pages(), marker, body, ISSUE_URL, EXPECTED["actor"])
        try:
            if comment_id is None:
                gh.post(body, guard_fd, worker_fd)
        except UncertainTransport:
            # A POST response can be lost after GitHub committed it. Never replay.
            pass
        comments = gh.pages()
        comment_id = matching_comment(comments, marker, body, ISSUE_URL, EXPECTED["actor"])

    if comment_id is not None and intent["post_consumed"] is False:
        # Observing any exact candidate permanently consumes POST entitlement, even if
        # a later link attempt fails or the comment is subsequently removed.
        intent["post_consumed"] = True
        intent["state"] = "exact_comment_observed"
        intent["comment_id"] = comment_id
        intent["last_reconciled_at"] = int(time.time())
        replace_durable(intent_path, intent)

    if comment_id is None:
        intent["state"] = "awaiting_reconciliation"
        intent["last_reconciled_at"] = int(time.time())
        replace_durable(intent_path, intent)
        return {
            "phase": status["phase"],
            "publication": {"state": "uncertain", "comment_id": 0},
            "recovery": "post_consumed_reconciliation_only",
        }

    exact = gh.comment(comment_id)
    if (
        exact.get("id") != comment_id
        or exact.get("body") != body
        or exact.get("issue_url") != ISSUE_URL
        or exact.get("user", {}).get("id") != EXPECTED["actor"]
    ):
        raise RecoveryError("individual comment readback differs from paginated exact candidate")
    intent["state"] = "exact_comment_observed"
    intent["comment_id"] = comment_id
    intent["last_reconciled_at"] = int(time.time())
    replace_durable(intent_path, intent)
    if worker.remote(gh, merged=True) != status["remote"]:
        raise RecoveryError("GitHub target drifted before linking")
    final_comment = matching_comment(gh.pages(), marker, body, ISSUE_URL, EXPECTED["actor"])
    if final_comment != comment_id:
        raise RecoveryError("complete comment reconciliation changed before linking")
    if pub["state"] == "linked":
        linked = {"publication": pub}
    else:
        linked = worker.ssh(
            "report_link",
            outcome=pub["outcome"],
            intent=pub["intent"],
            comment_id=comment_id,
            author=EXPECTED["actor"],
        )
    signed_status = worker.ssh("status")
    signed_report = worker.ssh("report_status")
    fresh = matching_comment(gh.pages(), marker, body, ISSUE_URL, EXPECTED["actor"])
    if (
        linked.get("publication", {}).get("state") != "linked"
        or linked.get("publication", {}).get("comment_id") != comment_id
        or signed_status.get("phase") != "settled"
        or signed_status.get("live") is not True
        or signed_status.get("publication") != {"state": "linked", "comment_id": comment_id}
        or signed_report.get("publication", {}).get("state") != "linked"
        or signed_report["publication"].get("comment_id") != comment_id
        or fresh != comment_id
    ):
        raise RecoveryError("signed linked readback or exact comment reconciliation failed")
    intent["state"] = "complete"
    intent["linked_at"] = int(time.time())
    replace_durable(intent_path, intent)
    return {
        "phase": "settled",
        "live": True,
        "head": EXPECTED["head"],
        "receipt": EXPECTED["receipt"],
        "publication": {"state": "linked", "comment_id": comment_id},
        "recovery": "linked_and_signed_readback",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--execute-admin-recovery",
        action="store_true",
        help="explicitly authorize the one reserved POST when no exact comment exists",
    )
    args = parser.parse_args()
    # Capture the approved GitHub CLI environment before Worker clears ambient env.
    gh = GhClient()
    sys.path.insert(0, str(PROFILE_PATH.resolve().parent / "authority"))
    from scripts.prod_agent.relay_worker import Worker

    worker = Worker(PROFILE_PATH, None)
    if (
        worker.directory != WORKER_STATE_PATH
        or worker.profile.get("report_actor_id") != EXPECTED["actor"]
        or worker.profile.get("target", {}).get("attempt") != EXPECTED["attempt"]
    ):
        raise RecoveryError("operator profile, worker state, or fixed actor changed")
    with (
        existing_lock_file(worker.directory, ".guard.lock") as guard,
        existing_lock_file(worker.directory, ".worker.lock") as lock,
    ):
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = recover(
            worker,
            gh,
            execute=args.execute_admin_recovery,
            guard_fd=guard.fileno(),
            worker_fd=lock.fileno(),
        )
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
