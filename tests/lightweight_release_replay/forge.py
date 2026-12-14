"""Offline GitHub response adapter for the unmodified readiness and Worker code."""

from copy import deepcopy
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from scripts.hosting import GITHUB_REPOSITORY_NODE, AccessRole, github_ff_payload
from scripts.prod_agent import lightweight_release_request as request

WORKFLOW_ID, CI_WORKFLOW_ID, REQUEST_RUN, CI_RUN = 5061, 5012, 5042, 5040
ACTOR, REPORTER = 5018, 5321
CONTEXTS = ("test", "agent-framework-reports")
BASE_API = "https://api.github.com"


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Forge:
    def __init__(self, candidate, sample, body, workflow_blob, issued, *, failing_ci=False):
        self.candidate = candidate
        self.jobs = sample["historical_successful_job_ids"]
        self.blob = workflow_blob
        self.issued = issued
        self.failing_ci = failing_ci
        self.requests = {}
        self.comments = []
        self.writes = []
        self.config = SimpleNamespace(
            repo=request.REPO, repo_id=request.REPOSITORY_ID, base_ref="main",
            api_url=BASE_API, workflow_path=".github/workflows/ci.yml", actions_app_id=15368,
        )
        self.repo = {"id": request.REPOSITORY_ID, "full_name": request.REPO, "default_branch": "main",
                     "node_id": GITHUB_REPOSITORY_NODE, "private": False, "visibility": "public"}
        self.main = candidate["base"]
        self.pr = {"number": candidate["pr"], "id": candidate["pr_id"], "node_id": candidate["pr_node"],
                   "merged": False, "state": "open", "draft": False, "body": body, "mergeable": True,
                   "mergeable_state": "clean", "head": {"ref": candidate["ref"].removeprefix("refs/heads/"),
                   "sha": candidate["head"], "repo": self.repo},
                   "base": {"ref": "main", "sha": candidate["base"], "repo": self.repo}}
        self.checks = []
        self.ci_jobs = []
        for offset, name in enumerate(CONTEXTS):
            conclusion = "failure" if failing_ci and offset == 0 else "success"
            check = {"id": 5200 + offset, "name": name, "head_sha": candidate["head"],
                     "status": "completed", "conclusion": conclusion,
                     "app": {"id": 15368, "slug": "github-actions"}, "check_suite": {"id": 5150}}
            self.checks.append(check)
            self.ci_jobs.append({
                "id": self.jobs[name], "name": name, "head_sha": candidate["head"],
                "run_id": CI_RUN, "run_attempt": 1, "status": "completed", "conclusion": conclusion,
                "check_run_url": f"{BASE_API}{request.API}/check-runs/{check['id']}",
            })

    def add_request(self, attempt):
        run_id = REQUEST_RUN + len(self.requests)
        self.requests[run_id] = {
            "id": run_id, "workflow_id": WORKFLOW_ID, "path": request.WORKFLOW,
            "event": "workflow_dispatch", "head_branch": "main",
            "head_sha": self.candidate["base"], "status": "completed", "conclusion": "success",
            "run_attempt": 1, "repository": self.repo, "head_repository": self.repo,
            "actor": {"id": ACTOR}, "triggering_actor": {"id": ACTOR},
            "display_title": request.TITLE + attempt, "created_at": iso(self.issued),
        }

    def verify_repository(self):
        return deepcopy(self.repo)

    def get(self, path):
        route = urlsplit(path)
        c = self.candidate
        endpoints = {
            f"/pulls/{c['pr']}": self.pr,
            "/branches/main": {"commit": {"sha": self.main}},
            "/git/ref/heads/main": {"ref": "refs/heads/main", "object": {"sha": self.main}},
            "/actions/workflows/ci.yml": {
                "id": CI_WORKFLOW_ID, "path": self.config.workflow_path, "state": "active",
            },
            "/branches/main/protection": {
                "url": BASE_API + request.API + "/branches/main/protection",
                "enforce_admins": {"enabled": True},
                "required_status_checks": {
                    "strict": True, "contexts": list(CONTEXTS),
                    "checks": [{"context": name, "app_id": 15368} for name in CONTEXTS],
                },
            },
            f"/compare/{c['base']}...{c['head']}": {
                "status": "ahead", "merge_base_commit": {"sha": c["base"]},
                "base_commit": {"sha": c["base"]},
            },
            f"/git/commits/{c['head']}": {"sha": c["head"], "tree": {"sha": c["tree"]}},
        }
        endpoints.update({f"/actions/runs/{k}": v for k, v in self.requests.items()})
        endpoints.update({f"/issues/comments/{row['id']}": row for row in self.comments})
        if route.path == request.API + "/contents/" + request.WORKFLOW:
            if parse_qs(route.query) != {"ref": [c["base"]]}:
                raise ValueError("fixture request workflow read used a different Git base")
            return {"type": "file", "path": request.WORKFLOW, "sha": self.blob}
        return deepcopy(endpoints[route.path.removeprefix(request.API)])

    def pages(self, path, *, key=None, params=None):
        c = self.candidate
        route = path.removeprefix(request.API)
        if route == f"/actions/workflows/{WORKFLOW_ID}/runs" and key == "workflow_runs":
            return deepcopy(list(self.requests.values()))
        if route == f"/actions/workflows/{CI_WORKFLOW_ID}/runs" and key == "workflow_runs":
            if params != {"head_sha": c["head"], "event": "pull_request"}:
                raise ValueError("fixture readiness queried a different head")
            return [{"id": CI_RUN, "workflow_id": CI_WORKFLOW_ID, "run_number": CI_RUN,
                     "check_suite_id": 5150, "path": self.config.workflow_path, "event": "pull_request",
                     "head_sha": c["head"], "repository": self.repo, "head_repository": self.repo,
                     "run_attempt": 1, "status": "completed", "conclusion": "success",
                     "updated_at": iso(self.issued), "pull_requests": [{
                         "number": c["pr"], "head": {"sha": c["head"]},
                         "base": {"sha": c["base"], "ref": "main"},
                     }]}]
        if route == f"/actions/runs/{CI_RUN}/jobs" and key == "jobs":
            return deepcopy(self.ci_jobs)
        if route == f"/commits/{c['head']}/check-runs" and key == "check_runs":
            return deepcopy(self.checks)
        if route == f"/issues/{c['pr']}/comments" and key is None:
            return deepcopy(self.comments)
        for run_id in self.requests:
            if route == f"/actions/runs/{run_id}/attempts/1/jobs" and key == "jobs":
                return [{"name": "request", "head_sha": c["base"], "run_id": run_id,
                         "run_attempt": 1, "status": "completed", "conclusion": "success",
                         "steps": [{"name": "Validate the release request ID",
                                    "status": "completed", "conclusion": "success"}]}]
        raise ValueError(f"unexpected offline pagination: {route} ({key})")

    def client(self, role):
        def send(method, path, payload=None, **fences):
            c = self.candidate
            if method == "GET" and path == request.API + "/rules/branches/main?per_page=100&page=1":
                return [], ""
            if (method, path, role) == ("POST", "/graphql", AccessRole.FINALIZE):
                if (payload != github_ff_payload(c["base"], c["head"], c["ref"], c["attempt"])
                        or not all(fences.get(key) is not None for key in ("guard_fd", "attempt_fd"))
                        or self.main != c["base"] or self.pr["merged"]):
                    raise ValueError("fixture compare-and-swap preconditions changed")
                self.writes.append("compare_and_swap")
                self.main = c["head"]
                self.pr.update(state="closed", merged=True, merge_commit_sha=c["head"],
                               merged_at=iso(datetime.now(timezone.utc).timestamp()))
                return {"data": {"updateRefs": {"clientMutationId": c["attempt"]}}}, ""
            if (method, path, role) == ("POST", request.API + f"/issues/{c['pr']}/comments", AccessRole.REPORT):
                if self.comments or fences.get("guard_fd") is None:
                    raise ValueError("duplicate/unfenced fixture report write")
                self.writes.append("comment")
                row = {"id": 5600, "body": payload["body"], "user": {"id": REPORTER},
                       "issue_url": BASE_API + request.API + f"/issues/{c['pr']}"}
                self.comments.append(row)
                return deepcopy(row), ""
            raise ValueError(f"unexpected offline request: {method} {path}")
        return SimpleNamespace(config=self.config, verify_repository=self.verify_repository, get=self.get,
                               pages=self.pages, request=send)
