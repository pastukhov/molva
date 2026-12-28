"""Trusted base-only gate for a clean Codex review of the exact PR head."""
import json
import os
import re
import time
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
    if any(is_codex(c.get("user")) and head in (c.get("commit_id"), c.get("original_commit_id"))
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


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    repo = os.environ["GITHUB_REPOSITORY"]
    number = int(event["number"])
    head = event["pull_request"]["head"]["sha"]
    if re.fullmatch(r"[a-f0-9]{40}", head) is None:
        raise RuntimeError("Invalid head SHA")
    pr_path = f"/repos/{repo}/pulls/{number}"
    deadline = time.monotonic() + 12 * 60
    print(f"Waiting for clean Codex review of PR #{number} at {head}", flush=True)
    while time.monotonic() < deadline:
        assert_current(github(pr_path), head, repo)
        comments = list(paginated(f"/repos/{repo}/issues/{number}/comments"))
        if clean_review(comments, head):
            inline = list(paginated(pr_path + "/comments"))
            reviews = list(paginated(pr_path + "/reviews"))
            if clean_review(comments, head, inline, reviews):
                assert_current(github(pr_path), head, repo)
                print("Verified clean Codex review of exact head", flush=True)
                return
        time.sleep(15)
    raise RuntimeError("Review missing, stale, incomplete or contains findings; rerun after fresh clean review")


if __name__ == "__main__":
    main()
