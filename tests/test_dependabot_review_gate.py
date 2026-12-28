"""Offline regression fixtures for the trusted Codex review gate."""
import importlib.util
import json
import os
import unittest
from unittest.mock import patch
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("dependabot_review_gate", ROOT / "scripts/dependabot_review_gate.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
HEAD = "a" * 40
OLD = "b" * 40
NEW = "c" * 40
REPO_ID = 123
BOT = {"id": 199175422, "login": "chatgpt-codex-connector[bot]"}
CLEAN = {"commit_sha": HEAD, "status": "completed", "has_any_findings": False, "has_unresolved_findings": False}


def summary(state=None, user=BOT, comment_id=1):
    return {"id": comment_id, "user": user, "body": gate.SUMMARY + "\n<!-- codex-review-state:v1 "
            + json.dumps({"code_review": CLEAN if state is None else state}) + " -->"}


class ReviewGateTests(unittest.TestCase):
    def test_exact_clean_summary(self):
        self.assertTrue(gate.clean_review([summary()], HEAD))

    def test_missing_stale_incomplete_and_spoofed(self):
        for comments in ([], [summary(dict(CLEAN, commit_sha=OLD))],
                         [summary(dict(CLEAN, status="in_progress"))],
                         [summary(user={"id": 42, "login": BOT["login"]})],
                         [summary(user={"id": BOT["id"], "login": "attacker"})],
                         [summary(user={"id": 42, "login": "fake"})]):
            with self.subTest(comments=comments):
                self.assertFalse(gate.clean_review(comments, HEAD))

    def test_negative_findings_and_missing_flags(self):
        for state in (dict(CLEAN, has_any_findings=True),
                      dict(CLEAN, has_unresolved_findings=True),
                      dict(CLEAN, has_any_findings=None),
                      dict(CLEAN, has_unresolved_findings=0),
                      {"commit_sha": HEAD, "status": "completed"}):
            self.assertFalse(gate.clean_review([summary(state)], HEAD))

    def test_newest_authentic_summary_supersedes_old_clean(self):
        self.assertFalse(gate.clean_review([
            summary(), summary(dict(CLEAN, status="running"), comment_id=2)], HEAD))
        self.assertTrue(gate.clean_review([
            summary(), summary(dict(CLEAN, status="running"), user={"id": 3, "login": "fake"}, comment_id=2)], HEAD))

    def test_malformed_and_ambiguous_marker(self):
        malformed = summary()
        malformed["body"] = gate.SUMMARY + "\n<!-- codex-review-state:v1 {bad} -->"
        self.assertFalse(gate.clean_review([malformed], HEAD))
        ambiguous = summary()
        ambiguous["body"] += "\n" + ambiguous["body"].splitlines()[1]
        self.assertFalse(gate.clean_review([ambiguous], HEAD))

    def test_exact_head_inline_and_negative_review(self):
        self.assertFalse(gate.clean_review([summary()], HEAD, [{"user": BOT, "original_commit_id": HEAD}]))
        self.assertTrue(gate.clean_review([summary()], HEAD, [{"user": BOT, "original_commit_id": OLD}]))
        self.assertTrue(gate.clean_review([summary()], HEAD, [
            {"user": BOT, "original_commit_id": OLD, "commit_id": HEAD}]))
        self.assertFalse(gate.clean_review([summary()], HEAD, [
            {"user": BOT, "original_commit_id": HEAD, "commit_id": OLD}]))
        self.assertFalse(gate.clean_review([summary()], HEAD, [
            {"user": BOT, "commit_id": HEAD}]))
        self.assertFalse(gate.clean_review([summary()], HEAD, reviews=[
            {"user": BOT, "commit_id": HEAD, "state": "CHANGES_REQUESTED"}]))

    def test_current_pr_head(self):
        pr = {"state": "open", "head": {"sha": HEAD},
              "base": {"ref": "main", "repo": {"full_name": "pastukhov/example"}}}
        gate.assert_current(pr, HEAD, "pastukhov/example")
        for changed in (dict(pr, state="closed"), dict(pr, head={"sha": OLD}),
                        dict(pr, base={"ref": "other", "repo": {"full_name": "pastukhov/example"}})):
            with self.assertRaises(RuntimeError):
                gate.assert_current(changed, HEAD, "pastukhov/example")

    def test_trusted_event_resolution(self):
        repo = "pastukhov/example"
        pr = {"number": 7, "state": "open", "head": {"sha": HEAD, "ref": "dependabot/pip/example",
                  "repo": {"full_name": repo, "id": REPO_ID}}, "base": {"ref": "main", "sha": OLD,
                  "repo": {"full_name": repo, "id": REPO_ID}}}
        def api(path):
            if path == f"/repos/{repo}/pulls/7":
                return pr
            if path == f"/repos/{repo}/git/ref/heads/main":
                return {"object": {"sha": OLD}}
            if path.startswith(f"/repos/{repo}/pulls?"):
                return [pr]
            self.fail(f"unexpected API path {path}")

        issue = {"issue": {"number": 7, "pull_request": {"url": "present"}}, "comment": summary()}
        expected = {"number": 7, "head": HEAD, "base_sha": OLD}
        self.assertEqual(gate.resolve_event("issue_comment", issue, repo, api), expected)
        self.assertEqual(gate.resolve_event("issue_comment", dict(issue, comment={
            **summary(), "body": "changed"}, changes={"body": {"from": summary()["body"]}}), repo, api), expected)
        with self.assertRaises(RuntimeError):
            gate.resolve_event("issue_comment", dict(issue, comment=summary(user={"id": 42, "login": BOT["login"]})), repo, api)
        with self.assertRaises(RuntimeError):
            gate.resolve_event("issue_comment", dict(issue, comment={"user": BOT, "body": "unrelated"}), repo, api)
        target = {"number": 7, "pull_request": {"head": {"sha": HEAD}}}
        with self.assertRaises(RuntimeError):
            gate.resolve_event("pull_request_target", target, repo, api)
        with self.assertRaises(RuntimeError):
            gate.resolve_event("pull_request_target", {"number": 7, "pull_request": {"head": {"sha": OLD}}}, repo, api)

        ci = {"name": "CI", "event": "pull_request", "path": ".github/workflows/check.yml",
              "head_sha": HEAD, "head_branch": pr["head"]["ref"], "head_repository": {"full_name": repo, "id": REPO_ID},
              "pull_requests": [{"number": 7}], "status": "completed",
              "conclusion": "success"}
        self.assertEqual(gate.resolve_event("workflow_run", {"workflow_run": ci}, repo, api), expected)
        # A failed or pending CI event must target the actual PR head for invalidation,
        # but cannot authorize a merge. The live CI state is independently checked.
        for state in (dict(ci, status="in_progress", conclusion=None), dict(ci, conclusion="failure")):
            self.assertEqual(gate.resolve_event("workflow_run", {"workflow_run": state}, repo, api), expected)
        for bad in (dict(ci, event="push"), dict(ci, event="workflow_dispatch"),
                    dict(ci, path=".github/workflows/spoof.yml")):
            with self.assertRaises(RuntimeError):
                gate.resolve_event("workflow_run", {"workflow_run": bad}, repo, api)

        # An old workflow event must target the live head for fresh invalidation.
        self.assertEqual(gate.resolve_event("workflow_run", {"workflow_run": dict(ci, head_sha=OLD)}, repo, api), expected)

        run = {"name": "Codex Review Evidence Signal", "event": "pull_request_review",
               "path": ".github/workflows/codex-review-evidence.yml",
               "pull_requests": [{"number": 7}], "head_branch": "dependabot/pip/example",
               "head_repository": {"full_name": repo}}
        self.assertEqual(gate.resolve_event("workflow_run", {"workflow_run": run}, repo, api), expected)
        self.assertEqual(gate.resolve_event("workflow_run", {"workflow_run": dict(run, pull_requests=[])}, repo, api), expected)
        with self.assertRaises(RuntimeError):
            gate.resolve_event("workflow_run", {"workflow_run": dict(run, path=".github/workflows/other.yml")}, repo, api)
        with self.assertRaises(RuntimeError):
            gate.resolve_event("workflow_run", {"workflow_run": dict(run, pull_requests=[{"number": 7}, {"number": 8}])}, repo, api)
        with self.assertRaises(RuntimeError):
            gate.resolve_event("workflow_run", {"workflow_run": dict(run, pull_requests=[], head_repository={"full_name": "other/repo"})}, repo, api)

    def test_ci_state_requires_latest_associated_exact_head(self):
        pr = {"number": 7, "head": {"sha": HEAD, "ref": "bot", "repo": {"id": REPO_ID}},
              "base": {"ref": "main", "sha": OLD, "repo": {"id": REPO_ID}}}
        run = {"id": 10, "name": "CI", "event": "pull_request", "path": ".github/workflows/check.yml",
               "head_sha": HEAD, "head_branch": "bot", "head_repository": {"id": REPO_ID},
               "pull_requests": [pr], "status": "completed", "conclusion": "success"}
        self.assertEqual(gate.ci_state([run], pr, HEAD, OLD), "success")
        for invalid in (dict(run, event="push"), dict(run, head_sha=OLD),
                        dict(run, pull_requests=[{"number": 8}]), dict(run, pull_requests=[]),
                        dict(run, path=".github/workflows/other.yml"), dict(run, name="Spoof")):
            self.assertEqual(gate.ci_state([invalid], pr, HEAD, OLD), "pending")
        self.assertEqual(gate.ci_state([run, dict(run, id=11, status="in_progress", conclusion=None)], pr, HEAD, OLD), "pending")
        self.assertEqual(gate.ci_state([run, dict(run, id=11, pull_requests=[])], pr, HEAD, OLD), "pending")
        for conclusion in ("failure", "cancelled", "skipped", "timed_out", "neutral"):
            self.assertEqual(gate.ci_state([run, dict(run, id=11, conclusion=conclusion)], pr, HEAD, OLD), "failure")
        self.assertEqual(gate.ci_state([], pr, HEAD, OLD), "pending")

    def test_live_main_and_compare_required(self):
        repo = "pastukhov/example"
        pr = {"state": "open", "head": {"sha": HEAD},
              "base": {"ref": "main", "sha": OLD, "repo": {"full_name": repo}}}
        def api(path):
            if path.endswith("/git/ref/heads/main"):
                return {"object": {"sha": NEW}}
            if "/compare/" in path:
                return {"behind_by": 1, "merge_base_commit": {"sha": OLD}}
            self.fail(path)
        with self.assertRaises(RuntimeError):
            gate.require_current_base(repo, pr, HEAD, api)
        def current(path):
            if path.endswith("/git/ref/heads/main"):
                return {"object": {"sha": OLD}}
            return {"behind_by": 0, "merge_base_commit": {"sha": OLD}}
        self.assertEqual(gate.require_current_base(repo, pr, HEAD, current), OLD)

    def test_ci_base_and_head_repository_association(self):
        pr = {"number": 7, "head": {"sha": HEAD, "ref": "bot", "repo": {"id": REPO_ID}},
              "base": {"ref": "main", "sha": OLD, "repo": {"id": REPO_ID}}}
        assoc = {"number": 7, "head": pr["head"], "base": pr["base"]}
        run = {"id": 10, "name": "CI", "event": "pull_request", "path": ".github/workflows/check.yml",
               "head_sha": HEAD, "head_branch": "bot", "head_repository": {"id": REPO_ID},
               "pull_requests": [assoc], "status": "completed", "conclusion": "success"}
        self.assertEqual(gate.ci_state([run], pr, HEAD, OLD), "success")
        self.assertEqual(gate.ci_state([run], pr, HEAD, NEW), "pending")
        for a in (dict(assoc, base=dict(assoc["base"], sha=NEW)),
                  dict(assoc, head=dict(assoc["head"], sha=OLD)),
                  dict(assoc, head=dict(assoc["head"], repo={"id": 999})),
                  dict(assoc, base=dict(assoc["base"], repo={"id": 999}))):
            self.assertEqual(gate.ci_state([dict(run, pull_requests=[a])], pr, HEAD, OLD), "pending")
        self.assertEqual(gate.ci_state([dict(run, head_repository={"id": 999})], pr, HEAD, OLD), "pending")

    def test_main_fails_closed_before_review_without_green_ci(self):
        repo = "pastukhov/example"
        pr = {"state": "open", "head": {"sha": HEAD},
              "base": {"ref": "main", "repo": {"full_name": repo}}}
        env = {"GITHUB_REPOSITORY": repo, "PR_NUMBER": "7", "PR_HEAD": HEAD}
        for state in ("failure", "pending"):
            with self.subTest(state=state), patch.dict(os.environ, env), \
                    patch.object(gate, "github", return_value=pr), \
                    patch.object(gate, "require_current_base", return_value=OLD), \
                    patch.object(gate, "latest_ci_state", return_value=state), \
                    patch.object(gate, "paginated", side_effect=AssertionError("must not read or accept review")), \
                    patch.object(gate.time, "monotonic", side_effect=[0, 0, 721]), \
                    patch.object(gate.time, "sleep"):
                with self.assertRaises(RuntimeError):
                    gate.main()

    def test_main_advance_invalidates_stale_heads_only(self):
        repo = "pastukhov/example"
        prs = [{"number": 7, "state": "open", "head": {"sha": HEAD}, "base": {"ref": "main"}},
               {"number": 8, "state": "open", "head": {"sha": OLD}, "base": {"ref": "main"}}]
        calls = []
        def api(path, payload=None):
            if payload is not None:
                calls.append((path, payload))
                return {}
            return prs[0 if path.endswith("/7") else 1]
        env = {"GITHUB_REPOSITORY": repo, "GITHUB_SERVER_URL": "https://github.com", "GITHUB_RUN_ID": "10"}
        with patch.dict(os.environ, env), patch.object(gate, "paginated", return_value=prs), \
                patch.object(gate, "github", side_effect=api), \
                patch.object(gate, "require_current_base", side_effect=[RuntimeError("behind"), NEW]), \
                patch.object(gate, "latest_ci_state", return_value="success"):
            gate.invalidate_stale_base()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], f"/repos/{repo}/statuses/{HEAD}")
        self.assertEqual(calls[0][1]["state"], "pending")

    def test_normal_ci_tests_locked_dependencies_and_existing_checks(self):
        workflow = (ROOT / ".github/workflows/check.yml").read_text()
        for command in ("uv sync --locked --python 3.11", "uv run --locked --python 3.11 molva --version",
                        "uv run --locked --python 3.11 python -m unittest discover -s tests",
                        "git diff --check", "scripts/validate_conventional_commit.sh", "bash evals/check.sh"):
            self.assertIn(command, workflow)
        self.assertNotIn("contents: write", workflow)

    def test_privileged_workflow_uses_only_base_checkout(self):
        workflow = (ROOT / ".github/workflows/dependabot-codex-review.yml").read_text()
        self.assertNotIn("pull_request_target", workflow)
        self.assertIn("workflows: [CI, Codex Review Evidence Signal]", workflow)
        self.assertIn("--invalidate-stale-base", workflow)
        self.assertIn("github.event.workflow_run.event == 'pull_request'", workflow)
        self.assertIn("actions: read", workflow)
        self.assertIn("ref: ${{ github.sha }}", workflow)
        self.assertIn("ref: ${{ needs.resolve.outputs.base_sha }}", workflow)
        self.assertIn('issue_comment:', workflow)
        self.assertIn('types: [created, edited, deleted]', workflow)
        self.assertIn('github.event.comment.user.id == 199175422', workflow)
        self.assertIn('github.event.comment.user.login', workflow)
        self.assertIn('workflow_run:', workflow)
        self.assertIn('Codex Review Evidence Signal', workflow)
        self.assertIn('types: [requested, in_progress, completed]', workflow)
        self.assertIn('needs.resolve.outputs.number', workflow)
        self.assertNotIn("ref: ${{ github.event.pull_request.head.sha }}", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertIn("statuses: write", workflow)
        self.assertNotIn("contents: write", workflow)
        self.assertNotIn("pull-requests: write", workflow)
        self.assertNotIn("download-artifact", workflow)
        self.assertNotIn("gh pr merge", workflow)
        signal = (ROOT / ".github/workflows/codex-review-evidence.yml").read_text()
        self.assertIn("pull_request_review:", signal)
        self.assertIn("pull_request_review_comment:", signal)
        self.assertIn("permissions: {}", signal)
        self.assertNotIn("actions/checkout", signal)
        self.assertNotIn("secrets.", signal)
        self.assertNotIn("github.token", signal)
        self.assertNotIn("write", signal)


if __name__ == "__main__":
    unittest.main()
