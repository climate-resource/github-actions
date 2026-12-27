"""Say in one pull request comment whether the pull request is ready for review."""

import argparse
import fnmatch
import html
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

MARKER = "<!-- pr-readiness -->"
AUTHOR = "github-actions[bot]"
BLOCKED, UNKNOWN, PASSED = "❌", "❔", "✅"
SEVERITIES = ("critical", "high", "medium", "low")
BLOCKING = ("critical", "high")
PASSING = ("SUCCESS", "NEUTRAL", "SKIPPED")
# GitHub rejects a comment above 65536 characters.
FINDINGS_LIMIT = 50_000
POLL_SECONDS = 30

STATE = """
query($owner: String!, $repo: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $repo) { pullRequest(number: $number) {
    state headRefOid mergeable
    latestOpinionatedReviews(first: 100) { nodes { state author { login } } }
    commits(last: 1) { nodes { commit { statusCheckRollup { contexts(first: 100, after: $endCursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        ... on CheckRun {
          name status conclusion startedAt
          checkSuite { workflowRun { event workflow { name } } }
        }
        ... on StatusContext { context state }
      }
    } } } } }
  } }
}"""
THREADS = """
query($owner: String!, $repo: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $repo) { pullRequest(number: $number) {
    reviewThreads(first: 100, after: $endCursor) {
      pageInfo { hasNextPage endCursor } nodes { isResolved }
    }
  } }
}"""


def gh(*args, body=None):
    command = ["gh", "api", *args] + (["--input", "-"] if body is not None else [])
    # A write may have landed before it failed, so only reads are tried again.
    attempts = 3 if body is None else 1
    while True:
        try:
            result = subprocess.run(
                command, input=body and json.dumps(body), stdout=subprocess.PIPE, text=True, check=True, timeout=60
            )
            return json.loads(result.stdout)
        except subprocess.SubprocessError:
            attempts -= 1
            if not attempts:
                raise
            time.sleep(5)


def query(text, repository, number):
    """Return the pull request from every page of a GraphQL query."""
    owner, repo = repository.split("/")
    pages = gh(
        "graphql", "--paginate", "--slurp", "-f", f"query={text}",
        "-f", f"owner={owner}", "-f", f"repo={repo}", "-F", f"number={number}",
    )  # fmt: skip
    return [page["data"]["repository"]["pullRequest"] for page in pages]


def fetch_state(repository, number):
    pages = query(STATE, repository, number)
    rollups = [page["commits"]["nodes"][0]["commit"]["statusCheckRollup"] for page in pages]
    return {**pages[0], "checks": [check for rollup in rollups if rollup for check in rollup["contexts"]["nodes"]]}


def fetch_threads(repository, number):
    return [thread for page in query(THREADS, repository, number) for thread in page["reviewThreads"]["nodes"]]


def latest_checks(checks, own_workflow):
    """List each check with its newest result, None while it runs, without this workflow's own jobs."""
    newest = {}
    for check in checks:
        if "context" in check:
            name, event, started = check["context"], "", ""
            result = None if check["state"] in ("PENDING", "EXPECTED") else check["state"]
        else:
            run = (check.get("checkSuite") or {}).get("workflowRun")
            if run and run["workflow"]["name"] == own_workflow:
                continue
            name = f"{run['workflow']['name']} / {check['name']}" if run else check["name"]
            event = run["event"] if run else ""
            # A queued check has no start time, and is newer than any that has one.
            started = check["startedAt"] or "9999"
            result = check["conclusion"] if check["status"] == "COMPLETED" else None
        if started >= newest.get((name, event), ("", None))[0]:
            newest[name, event] = (started, result)
    return [(name, result) for (name, _), (_, result) in newest.items()]


def names(items):
    extra = len(items) - 5
    return ", ".join(f"`{item}`" for item in sorted(items)[:5]) + (f" and {extra} more" if extra > 0 else "")


def plural(count, noun):
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def judge_review(review, outcome):
    status = review.get("status")
    budget_exceeded = (review.get("summary") or {}).get("budget_exceeded")
    if status == "skipped" and outcome == "success":
        return PASSED, "Code review skipped, because no changed file is a type it covers"
    coverage = (review.get("manifest") or {}).get("coverage") or {}
    counts = {key: len(coverage.get(key) or []) for key in ("completed", "failed", "excluded")}
    covered = f"{counts['completed']} of {plural(sum(counts.values()), 'changed file')} covered"
    blocking = sum(finding.get("severity") in BLOCKING for finding in review.get("comments") or [])
    found = f"{plural(blocking, 'critical or high finding')}" if blocking else "no critical or high findings"
    whole = counts["completed"] and not counts["failed"] and not budget_exceeded
    if status == "complete" and outcome == "success" and whole:
        return (BLOCKED if blocking else PASSED), f"Code review: {found} ({covered})"
    if budget_exceeded:
        reason = "It reached the token limit."
    elif status == "complete" or not review.get("message"):
        reason = "It did not finish."
    else:
        reason = defuse(" ".join(review["message"].split())[:300])
    if blocking:
        return BLOCKED, f"Code review: {found}, and the review is incomplete. {reason}"
    return UNKNOWN, f"Code review is incomplete. {reason}"


def judge_checks(checks):
    failed = {name for name, result in checks if result and result not in PASSING}
    running = {name for name, result in checks if not result}
    if failed:
        return BLOCKED, f"{plural(len(failed), 'check')} did not pass: {names(failed)}"
    if running:
        return UNKNOWN, f"{plural(len(running), 'check')} still running: {names(running)}"
    if not checks:
        return UNKNOWN, "No checks have reported"
    return PASSED, f"Checks pass ({len(checks)})"


def judge_conflicts(mergeable):
    return {
        "MERGEABLE": (PASSED, "No merge conflicts"),
        "CONFLICTING": (BLOCKED, "Merge conflicts with the base branch"),
    }.get(mergeable, (UNKNOWN, "GitHub has not worked out whether it merges cleanly"))


def judge_reviewers(threads, reviews):
    unresolved = sum(not thread["isResolved"] for thread in threads)
    requested = {(r["author"] or {}).get("login", "ghost") for r in reviews if r["state"] == "CHANGES_REQUESTED"}
    results = [(BLOCKED, f"{plural(unresolved, 'unresolved review thread')}")] if unresolved else []
    if requested:
        results.append((BLOCKED, f"Changes requested by {names(requested)}"))
    return results or [(PASSED, "No unresolved review threads or requested changes")]


def judge_changelog(pattern, number, files):
    pattern = pattern.replace("{pr}", str(number))
    present = any(f["status"] != "removed" and fnmatch.fnmatch(f["filename"], pattern) for f in files)
    return (PASSED, "Changelog entry present") if present else (BLOCKED, f"Changelog entry missing: `{pattern}`")


def defuse(text):
    """Stop model output from notifying people or closing the comment's own markup."""
    text = re.sub(r"@(?=\w)", "@\u200b", text)
    return re.sub(r"<(?=[/!a-zA-Z])", "<\u200b", text)


def render_finding(finding, blob_url):
    severity = finding["severity"] if finding.get("severity") in SEVERITIES else "unrated"
    place, anchor = finding["path"], ""
    start, end = finding.get("start_line") or 0, finding.get("end_line") or 0
    if start:
        place += f":{start}"
        anchor = f"#L{start}-L{end}" if end > start else f"#L{start}"
    content = defuse(finding["content"].strip())
    title = re.split(r"(?<=[.!?])\s|\n", content, maxsplit=1)[0].replace("`", "")
    title = title if len(title) <= 160 else title[:157] + "..."
    link = f'<a href="{html.escape(blob_url + finding["path"] + anchor)}"><code>{html.escape(place)}</code></a>'
    # A quote ends any code fence the content leaves open.
    quote = "\n".join(f"> {line}" for line in content.splitlines())
    return f"<details><summary><b>{severity.capitalize()}</b> {link} {html.escape(title)}</summary>\n\n{quote}\n\n</details>"


def render_findings(findings, blob_url):
    rank = {severity: index for index, severity in enumerate(SEVERITIES)}
    ordered = sorted(findings, key=lambda f: rank.get(f.get("severity"), len(rank)))
    lines, size = [], 0
    for index, finding in enumerate(ordered):
        text = render_finding(finding, blob_url)
        size += len(text)
        if size > FINDINGS_LIMIT:
            lines.append(f"{len(ordered) - index} more in the run's review artifact.")
            break
        lines.append(text)
    return lines


def render(results, findings, *, head, server, repository, run_id, tokens):
    blocked = sum(icon == BLOCKED for icon, _ in results)
    unknown = sum(icon == UNKNOWN for icon, _ in results)
    if blocked:
        title = f"{BLOCKED} Not ready: {plural(blocked, 'blocker')}"
    elif unknown:
        title = f"{UNKNOWN} Unknown: {plural(unknown, 'check')} could not be settled"
    else:
        title = f"{PASSED} Ready for review"
    order = (BLOCKED, UNKNOWN, PASSED)
    lines = [MARKER, f"### {title}", ""]
    lines += [f"- {icon} {text}" for icon, text in sorted(results, key=lambda item: order.index(item[0]))]
    if findings:
        lines += ["", "**Findings.** Critical and high ones block, and the rest are advice.", ""]
        lines += render_findings(findings, f"{server}/{repository}/blob/{head}/")
    used = f" The review used {tokens:,} tokens." if tokens else ""
    run = f"[This run]({server}/{repository}/actions/runs/{run_id})"
    lines += ["", f"<sub>{run} checked {head[:7]}.{used} Comment `/ready-check` to check again.</sub>"]
    return "\n".join(lines)


def publish(repository, number, body):
    comments = gh(f"repos/{repository}/issues/{number}/comments", "--paginate")
    ours = [c for c in comments if c["user"]["login"] == AUTHOR and c["body"].startswith(MARKER)]
    if ours:
        return gh(f"repos/{repository}/issues/comments/{ours[-1]['id']}", "-X", "PATCH", body={"body": body})
    return gh(f"repos/{repository}/issues/{number}/comments", body={"body": body})


def read_review(path):
    try:
        review = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return review if isinstance(review, dict) else {}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("number", type=int, help="pull request number")
    parser.add_argument("--head", required=True, help="commit that was reviewed")
    parser.add_argument("--review", type=Path, required=True, help="JSON from `ocr review --format json`")
    parser.add_argument("--review-outcome", default="success", help="outcome of the step that ran the review")
    parser.add_argument("--changelog", default="", help="glob one changed file must match, or empty")
    parser.add_argument("--wait-minutes", type=float, default=30, help="how long to wait for other checks")
    parser.add_argument("--dry-run", action="store_true", help="print the comment instead of posting it")
    args = parser.parse_args(argv)

    repository, own_workflow = os.environ["GITHUB_REPOSITORY"], os.getenv("GITHUB_WORKFLOW", "")
    deadline = time.monotonic() + args.wait_minutes * 60
    while True:
        facts = fetch_state(repository, args.number)
        if facts["state"] != "OPEN":
            print(f"Pull request {args.number} is {facts['state'].lower()}, so there is nothing to say.")
            return 0
        moved = facts["headRefOid"] != args.head
        checks = latest_checks(facts["checks"], own_workflow)
        settled = facts["mergeable"] != "UNKNOWN" and checks and all(result for _, result in checks)
        if moved or settled or time.monotonic() >= deadline:
            break
        time.sleep(POLL_SECONDS)

    review = read_review(args.review)
    if not moved:
        results = [
            judge_review(review, args.review_outcome),
            judge_checks(checks),
            judge_conflicts(facts["mergeable"]),
            *judge_reviewers(fetch_threads(repository, args.number), facts["latestOpinionatedReviews"]["nodes"]),
        ]
        if args.changelog:
            files = gh(f"repos/{repository}/pulls/{args.number}/files", "--paginate")
            results.append(judge_changelog(args.changelog, args.number, files))
        moved = fetch_state(repository, args.number)["headRefOid"] != args.head
    if moved:
        results = [(UNKNOWN, f"New commits arrived during the check, which covered {args.head[:7]}")]

    body = render(
        results,
        review.get("comments") or [],
        head=args.head,
        server=os.getenv("GITHUB_SERVER_URL", "https://github.com"),
        repository=repository,
        run_id=os.getenv("GITHUB_RUN_ID", "0"),
        tokens=(review.get("summary") or {}).get("total_tokens"),
    )
    print(body)
    if not args.dry_run:
        print(f"Posted {publish(repository, args.number, body)['html_url']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
