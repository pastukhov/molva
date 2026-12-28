"""Trusted base-only gate for a clean Codex review of the exact PR head."""
import json
import os
import re
import sys
import time
from urllib.parse import urlencode
from pathlib import Path
from urllib.request import Request, urlopen

BOT_ID = 199175422
BOT_LOGIN = "chatgpt-codex-connector[bot]"
SUMMARY = "<!-- codex-pull-request-review-summary -->"
STATE = re.compile(r"^<!-- codex-review-state:v1 (\{.*\}) -->$")


def is_codex(user):
    return isinstance(user, dict) and user.get("id") == BOT_ID and user.get("login") == BOT_LOGIN


def clean_review(comments, head, inline_comments=(), reviews=()):
    authentic = [
        item for item in comments
        if is_codex(item.get("user"))
        and (item.get("body") or "").splitlines()[:1] == [SUMMARY]
    ]
    if not authentic:
        return False
    # GitHub orders issue comments by ascending ID. Do not accept an older receipt
    # after a newer authentic summary reports a running or failed review.
    latest = max(authentic, key=lambda item: item["id"])
    body = latest.get("body", "").splitlines()
    markers = [line for line in body if line.startswith("<!-- codex-review-state:v1")]
    if len(markers) != 1 or len(body) < 2 or markers[0] != body[1]:
        return False
    match = STATE.fullmatch(markers[0])
    if not match:
        return False
    try:
        review = json.loads(match[1])["code_review"]
    except (ValueError, KeyError, TypeError):
        return False
    if not isinstance(review, dict) or not (
        review.get("commit_sha") == head
        and review.get("status") == "completed"
        and review.get("has_any_findings") is False
        and review.get("has_unresolved_findings") is False
    ):
        return False
    # Fail closed if the exact head has an authentic inline finding or negative review.
    # An edited summary is not enough to override existing findings.
    if any(is_codex(c.get("user")) and (c.get("original_commit_id") or c.get("commit_id")) == head
           for c in inline_comments):
        return False
    return not any(is_codex(r.get("user")) and r.get("commit_id") == head
                   and r.get("state") == "CHANGES_REQUESTED" for r in reviews)


def github(path):
    endpoint = os.environ["GITHUB_API_URL"].rstrip("/") + path
    request = Request(endpoint, headers={
        "Authorization": "Bearer " + os.environ["GH_TOKEN"],
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "codex-review-gate",
    })
    with urlopen(request, timeout=20) as response:
        return json.load(response)


def paginated(path):
    page = 1
    while True:
        items = github(f"{path}?per_page=100&page={page}")
        if not isinstance(items, list):
            raise RuntimeError("Unexpected GitHub response")
        yield from items
        if len(items) < 100:
            return
        page += 1


def assert_current(pr, head, repo):
    if (pr.get("state") != "open" or pr.get("head", {}).get("sha") != head
            or pr.get("base", {}).get("ref") != "main"
            or pr.get("base", {}).get("repo", {}).get("full_name") != repo):
        raise RuntimeError("PR closed, retargeted, or head changed; use a fresh check")


def is_ci_run(run, head=None):
    return (run.get("name") == "CI" and run.get("event") == "pull_request"
            and (run.get("path") or "").split("@", 1)[0] == ".github/workflows/check.yml"
            and (head is None or run.get("head_sha") == head))


def ci_state(runs, number, head):
    """Use the latest authentic exact-head normal PR CI run associated with this PR."""
    exact = [run for run in runs if is_ci_run(run, head)]
    if not exact:
        return "pending"
    latest = max(exact, key=lambda run: run["id"])
    if (not any(pr.get("number") == number for pr in (latest.get("pull_requests") or []))
            or latest.get("status") != "completed"):
        return "pending"
    return "success" if latest.get("conclusion") == "success" else "failure"


def latest_ci_state(repo, number, head):
    query = urlencode({"event": "pull_request", "head_sha": head, "per_page": 100})
    result = github(f"/repos/{repo}/actions/workflows/check.yml/runs?{query}")
    runs = result.get("workflow_runs")
    if not isinstance(runs, list):
        raise RuntimeError("Unexpected GitHub CI response")
    return ci_state(runs, number, head)


def resolve_event(event_name, event, repo, api=github):
    """Resolve the live PR; never accept an arbitrary branch/SHA from a comment."""
    expected_head = None
    if event_name == "issue_comment":
        comment = event["comment"]
        if (not event["issue"].get("pull_request")
                or not is_codex(comment.get("user"))
                or not any((body or "").splitlines()[:1] == [SUMMARY] for body in (
                    comment.get("body"), event.get("changes", {}).get("body", {}).get("from")))):
            raise RuntimeError("Not an authentic Codex review summary event")
        number = event["issue"]["number"]
    elif event_name == "workflow_run":
        run = event["workflow_run"]
        if is_ci_run(run):
            expected_head = run.get("head_sha")
            if not isinstance(expected_head, str) or re.fullmatch(r"[a-f0-9]{40}", expected_head) is None:
                raise RuntimeError("Normal PR CI event missing exact head")
        elif (run.get("name") != "Codex Review Evidence Signal"
                or run.get("event") not in {"pull_request_review", "pull_request_review_comment"}
                or (run.get("path") or "").split("@", 1)[0] != ".github/workflows/codex-review-evidence.yml"):
            raise RuntimeError("Not a trusted PR CI or review evidence workflow event")
        prs = run.get("pull_requests") or []
        if len(prs) > 1:
            raise RuntimeError("Ambiguous signal PR")
        if prs:
            number = prs[0]["number"]
        else:
            # GitHub sometimes omits pull_requests in workflow_run. Resolve by the
            # authenticated event's repository+head branch and require a unique match.
            head_repo = (run.get("head_repository") or {}).get("full_name")
            branch = run.get("head_branch")
            if not head_repo or not branch:
                raise RuntimeError("Signal missing PR and branch")
            owner = head_repo.split("/", 1)[0]
            query = urlencode({"state": "open", "base": "main", "head": f"{owner}:{branch}", "per_page": 100})
            candidates = api(f"/repos/{repo}/pulls?{query}")
            matches = [p for p in candidates if p.get("head", {}).get("ref") == branch
                       and (p["head"].get("repo") or {}).get("full_name") == head_repo]
            if len(matches) != 1:
                raise RuntimeError("Could not uniquely resolve signal PR")
            number = matches[0]["number"]
    else:
        raise RuntimeError("Unsupported gate event")
    if type(number) is not int or number < 1:
        raise RuntimeError("Invalid PR number")
    pr = api(f"/repos/{repo}/pulls/{number}")
    head = pr["head"]["sha"]
    assert_current(pr, expected_head or head, repo)
    base_sha = pr["base"]["sha"]
    for sha in (head, base_sha):
        if not isinstance(sha, str) or re.fullmatch(r"[a-f0-9]{40}", sha) is None:
            raise RuntimeError("Invalid commit SHA")
    return {"number": number, "head": head, "base_sha": base_sha}


def resolve_context():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    values = resolve_event(os.environ["GITHUB_EVENT_NAME"], event, os.environ["GITHUB_REPOSITORY"])
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        for key, value in values.items():
            out.write(f"{key}={value}\n")


def main():
    repo = os.environ["GITHUB_REPOSITORY"]
    number = int(os.environ["PR_NUMBER"])
    head = os.environ["PR_HEAD"]
    if re.fullmatch(r"[a-f0-9]{40}", head) is None:
        raise RuntimeError("Invalid head SHA")
    pr_path = f"/repos/{repo}/pulls/{number}"
    deadline = time.monotonic() + 12 * 60
    print(f"Waiting for clean Codex review of PR #{number} at {head}", flush=True)
    while time.monotonic() < deadline:
        assert_current(github(pr_path), head, repo)
        state = latest_ci_state(repo, number, head)
        if state == "failure":
            raise RuntimeError("Latest exact-head normal PR CI did not succeed")
        if state != "success":
            time.sleep(15)
            continue
        comments = list(paginated(f"/repos/{repo}/issues/{number}/comments"))
        if clean_review(comments, head):
            inline = list(paginated(pr_path + "/comments"))
            reviews = list(paginated(pr_path + "/reviews"))
            # Fetch the authoritative summary a second time after the evidence reads.
            # A same-head review may have restarted while collecting the inline data.
            newest = list(paginated(f"/repos/{repo}/issues/{number}/comments"))
            if clean_review(newest, head, inline, reviews) and latest_ci_state(repo, number, head) == "success":
                assert_current(github(pr_path), head, repo)
                print("Verified clean Codex review of exact head", flush=True)
                return
        time.sleep(15)
    raise RuntimeError("Review missing, stale, incomplete or contains findings; rerun after fresh clean review")


if __name__ == "__main__":
    if sys.argv[1:] == ["--resolve"]:
        resolve_context()
    else:
        main()
