"""Offline regression fixtures for the trusted Codex review gate."""
import importlib.util
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("dependabot_review_gate", ROOT / "scripts/dependabot_review_gate.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)
HEAD = "a" * 40
OLD = "b" * 40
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
                  "repo": {"full_name": repo}}, "base": {"ref": "main", "sha": OLD,
                  "repo": {"full_name": repo}}}
        def api(path):
            if path == f"/repos/{repo}/pulls/7":
                return pr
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
        self.assertEqual(gate.resolve_event("pull_request_target", target, repo, api), expected)
        with self.assertRaises(RuntimeError):
            gate.resolve_event("pull_request_target", {"number": 7, "pull_request": {"head": {"sha": OLD}}}, repo, api)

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

    def test_privileged_workflow_uses_only_base_checkout(self):
        workflow = (ROOT / ".github/workflows/dependabot-codex-review.yml").read_text()
        self.assertIn("pull_request_target:", workflow)
        self.assertIn("ref: ${{ needs.resolve.outputs.base_sha }}", workflow)
        self.assertIn('issue_comment:', workflow)
        self.assertIn('types: [created, edited, deleted]', workflow)
        self.assertIn('github.event.comment.user.id == 199175422', workflow)
        self.assertIn('github.event.comment.user.login', workflow)
        self.assertIn('workflow_run:', workflow)
        self.assertIn('Codex Review Evidence Signal', workflow)
        self.assertIn('types: [requested, completed]', workflow)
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
