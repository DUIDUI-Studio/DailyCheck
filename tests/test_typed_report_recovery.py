import fcntl
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.prod_agent import typed_report_recovery as recovery

ACTOR = recovery.EXPECTED["actor"]
BODY = "typed deployment outcome\n<!-- exact marker -->"
MARKER = "<!-- exact marker -->"
ISSUE = recovery.ISSUE_URL
PLAN = {"state": "uncertain", "comment_id": 0, "intent": "a" * 32, "outcome": "b" * 64, "facts": {}}
REMOTE = {
    "pr_id": recovery.EXPECTED["pr_id"],
    "pr_node": recovery.EXPECTED["pr_node"],
    "head": recovery.EXPECTED["head"],
    "main": recovery.EXPECTED["head"],
    "merged_at": "2026-12-12T15:41:20Z",
}


def row(comment_id=11, *, body=BODY, actor=ACTOR):
    return {"id": comment_id, "body": body, "issue_url": ISSUE, "user": {"id": actor}}


class FakeWorker:
    expected = {
        "pr": 97,
        "generation": 62,
        "attempt": recovery.EXPECTED["attempt"],
        "head": recovery.EXPECTED["head"],
    }

    def __init__(self):
        self.linked = []
        self.publication = PLAN.copy()

    def remote(self, gh, *, merged):
        self.assert_merge = merged
        return REMOTE.copy()

    def ssh(self, op, **kwargs):
        if op == "report_link":
            self.linked.append(kwargs["comment_id"])
            self.publication = {**PLAN, "state": "linked", "comment_id": kwargs["comment_id"]}
            return {"publication": self.publication.copy()}
        if op == "status":
            return {
                "phase": "settled",
                "live": True,
                "remote": REMOTE.copy(),
                "publication": (
                    {"state": "linked", "comment_id": self.linked[-1]}
                    if self.linked
                    else {"state": "uncertain", "comment_id": 0}
                ),
            }
        if op == "report_status":
            return {"phase": "settled", "publication": self.publication.copy()}
        raise AssertionError(op)


class FakeGh:
    def __init__(self, comments=(), *, post_error=False, actor=ACTOR):
        self.comments = list(comments)
        self.post_error = post_error
        self.actor = actor
        self.posts = 0

    def verify_admin(self):
        if self.actor != ACTOR:
            raise recovery.RecoveryError(
                "configured GitHub identity is not the approved report administrator"
            )

    def pages(self):
        return list(self.comments)

    def comment(self, comment_id):
        return next(item for item in self.comments if item["id"] == comment_id)

    def post(self, body, guard_fd, worker_fd):
        if guard_fd != 10 or worker_fd != 11:
            raise AssertionError("original report and worker locks not inherited")
        self.posts += 1
        if self.post_error:
            raise recovery.UncertainTransport("unknown")
        new = row(comment_id=22, body=body)
        self.comments.append(new)
        return new


class TypedReportRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.intent = Path(self.temp.name) / "restore.json"
        self.worker = FakeWorker()

    def tearDown(self):
        self.temp.cleanup()

    def run_recovery(self, gh, execute=False):
        status = {"phase": "settled", "remote": REMOTE.copy()}
        with (
            patch.object(
                recovery,
                "publication_facts",
                return_value=(status, self.worker.publication.copy(), BODY, MARKER),
            ),
            patch.object(recovery, "RECOVERY_INTENT", self.intent),
        ):
            return recovery.recover(self.worker, gh, execute=execute, guard_fd=10, worker_fd=11)

    def test_original_lock_can_be_exclusively_flocked_read_only(self):
        lock_path = Path(self.temp.name) / ".guard.lock"
        lock_path.write_bytes(b"")
        lock_path.chmod(0o600)
        first = recovery.existing_lock_file(Path(self.temp.name), ".guard.lock")
        second = recovery.existing_lock_file(Path(self.temp.name), ".guard.lock")
        try:
            fcntl.flock(first, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                fcntl.flock(second, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            first.close()
            second.close()

    def test_success_posts_once_links_and_reads_back(self):
        gh = FakeGh()
        result = self.run_recovery(gh, execute=True)
        self.assertEqual(gh.posts, 1)
        self.assertEqual(result["publication"], {"state": "linked", "comment_id": 22})
        self.assertEqual(recovery.read_intent(self.intent)["state"], "complete")
        result = self.run_recovery(gh)
        self.assertEqual(gh.posts, 1)
        self.assertEqual(result["publication"], {"state": "linked", "comment_id": 22})

    def test_existing_exact_comment_links_without_post(self):
        gh = FakeGh([row()])
        result = self.run_recovery(gh, execute=True)
        self.assertEqual(gh.posts, 0)
        self.assertEqual(result["publication"], {"state": "linked", "comment_id": 11})
        self.assertTrue(recovery.read_intent(self.intent)["post_consumed"])

    def test_conflicting_author_or_body_is_rejected(self):
        for conflict in (row(actor=123), row(body="different body\n" + MARKER)):
            with self.subTest(conflict=conflict):
                with self.assertRaisesRegex(recovery.RecoveryError, "conflicting"):
                    recovery.matching_comment([conflict], MARKER, BODY, ISSUE, ACTOR)

    def test_timeout_then_restart_only_reconciles_and_never_reposts(self):
        gh = FakeGh(post_error=True)
        result = self.run_recovery(gh, execute=True)
        self.assertEqual(result["recovery"], "post_consumed_reconciliation_only")
        self.assertEqual(gh.posts, 1)
        gh.comments.append(row(comment_id=33))
        result = self.run_recovery(gh, execute=True)
        self.assertEqual(gh.posts, 1)
        self.assertEqual(result["publication"], {"state": "linked", "comment_id": 33})

    def test_wrong_administrator_is_rejected_before_post(self):
        gh = FakeGh(actor=123)
        with self.assertRaisesRegex(recovery.RecoveryError, "identity"):
            self.run_recovery(gh, execute=True)
        self.assertEqual(gh.posts, 0)

    def test_target_drift_is_rejected_before_post(self):
        gh = FakeGh()
        with (
            patch.object(
                recovery, "publication_facts", side_effect=recovery.RecoveryError("target drift")
            ),
            patch.object(recovery, "RECOVERY_INTENT", self.intent),
        ):
            with self.assertRaisesRegex(recovery.RecoveryError, "target drift"):
                recovery.recover(self.worker, gh, execute=True)
        self.assertEqual(gh.posts, 0)

    def test_unconsumed_intent_still_requires_explicit_admin_flag(self):
        from scripts.prod_agent.relay_protocol import digest

        binding = {
            "target": self.worker.expected,
            "outcome": PLAN["outcome"],
            "intent": PLAN["intent"],
            "body_sha256": hashlib.sha256(BODY.encode()).hexdigest(),
            "actor": ACTOR,
        }
        recovery.write_once(
            self.intent,
            {
                "version": 1,
                "binding": binding,
                "binding_sha256": digest(binding),
                "post_consumed": False,
            },
        )
        gh = FakeGh()
        with self.assertRaisesRegex(recovery.RecoveryError, "explicit administrator"):
            self.run_recovery(gh)
        self.assertEqual(gh.posts, 0)

    def test_duplicate_exact_markers_are_rejected(self):
        with self.assertRaisesRegex(recovery.RecoveryError, "multiple"):
            recovery.matching_comment([row(1), row(2)], MARKER, BODY, ISSUE, ACTOR)


if __name__ == "__main__":
    unittest.main()
