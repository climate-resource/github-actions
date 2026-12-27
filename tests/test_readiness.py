import json
import subprocess
from unittest.mock import MagicMock

import pytest
import readiness

HIGH = {"path": "a.py", "start_line": 3, "end_line": 5, "severity": "high", "content": "Wrong result. Fix it."}
LOW = {"path": "b.py", "start_line": 1, "end_line": 1, "severity": "low", "content": "Add a docstring."}


def check(name, conclusion="SUCCESS", workflow="CI", started="2026-01-01T00:00:00Z", event="pull_request"):
    return {
        "name": name,
        "status": "COMPLETED" if conclusion else "QUEUED",
        "conclusion": conclusion,
        "startedAt": started,
        "checkSuite": {"workflowRun": {"event": event, "workflow": {"name": workflow}}},
    }


def suite(status="COMPLETED", workflow="CI"):
    return {"status": status, "workflowRun": workflow and {"workflow": {"name": workflow}}}


def review(status="complete", comments=(), completed=1, failed=0, excluded=0, too_large=(), **extra):
    skipped = [{"path": "a.md", "exclude_reason": "unsupported_ext"}] * excluded
    skipped += [{"path": path, "exclude_reason": "too_large"} for path in too_large]
    coverage = {"completed": [{}] * completed, "failed": [{}] * failed, "excluded": skipped}
    return {"status": status, "comments": list(comments), "manifest": {"coverage": coverage}, **extra}


def facts(**changes):
    return {
        "state": "OPEN",
        "headRefOid": "abc1234def",
        "mergeable": "MERGEABLE",
        "latestOpinionatedReviews": {"nodes": []},
        "changedFiles": 3,
        "checks": [check("test")],
        "suites": [suite()],
        **changes,
    }


@pytest.fixture
def run(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("GITHUB_REPOSITORY", "octo/repo")
    monkeypatch.setenv("GITHUB_WORKFLOW", "PR readiness")
    monkeypatch.setattr(readiness.time, "sleep", lambda seconds: None)

    def _run(*states, report=None, files=(), threads=(True,), args=()):
        # The last state is read again just before the verdict.
        monkeypatch.setattr(readiness, "fetch_state", MagicMock(side_effect=[*states, states[-1]]))
        monkeypatch.setattr(readiness, "fetch_threads", lambda *_: [{"isResolved": done} for done in threads])
        monkeypatch.setattr(readiness, "gh", MagicMock(return_value=list(files)))
        path = tmp_path / "review.json"
        path.write_text(report if isinstance(report, str) else json.dumps(report or review()))
        code = readiness.main(["7", "--head", "abc1234def", "--review", str(path), "--dry-run", *args])
        assert code == 0
        return capsys.readouterr().out

    return _run


def test_ready_when_everything_passes(run):
    out = run(facts())
    assert out.startswith("<!-- pr-readiness -->\n### ✅ Ready for review")
    assert "Findings" not in out


@pytest.mark.parametrize(
    "changes,expected",
    [
        ({"mergeable": "CONFLICTING"}, "Merge conflicts"),
        ({"checks": [check("test", "FAILURE")]}, "1 check did not pass: `CI / test`"),
        ({"checks": [{"context": "lint", "state": "ERROR"}]}, "1 check did not pass: `lint`"),
        (
            {"latestOpinionatedReviews": {"nodes": [{"state": "CHANGES_REQUESTED", "author": {"login": "sam"}}]}},
            "Changes requested by `sam`",
        ),
    ],
)
def test_blockers(run, changes, expected):
    out = run(facts(**changes))
    assert "### ❌ Not ready: 1 blocker\n" in out
    assert expected in out


def test_unresolved_threads_block(run):
    assert "❌ 1 unresolved review thread" in run(facts(), threads=[True, False])


def test_only_critical_and_high_findings_block(run):
    assert "✅ Ready for review" in run(facts(), report=review(comments=[LOW]))
    out = run(facts(), report=review(comments=[LOW, HIGH], excluded=1))
    assert "❌ Code review: 1 critical or high finding (1 of 3 changed files covered)" in out
    assert out.index("a.py:3") < out.index("b.py:1")
    assert "https://github.com/octo/repo/blob/abc1234def/a.py#L3-L5" in out


@pytest.mark.parametrize(
    "report,reason",
    [
        ("", "It did not finish."),
        ("not json", "It did not finish."),
        ({"status": "failed", "message": "No Anthropic API key is set."}, "No Anthropic API key is set."),
        ({"status": "failed", "comments": None, "message": "Review failed."}, "Review failed."),
        (review("partial", summary={"budget_exceeded": True, "total_tokens": 9}), "It reached the token limit."),
        (review("a status added later"), "It did not finish."),
        ({"status": "complete"}, "It did not finish."),
        (review(failed=1), "It did not finish."),
        (review(summary={"budget_exceeded": True}), "It reached the token limit."),
        (review(warnings=[{"type": "review_limit_reached", "file": "a.py"}]), "It reached a limit on some files."),
        (review(too_large=["a.py"]), "Too large to review: `a.py`."),
        (review("skipped", completed=0, too_large=["a.py"]), "Too large to review: `a.py`."),
    ],
)
def test_unfinished_review_is_never_ready(run, report, reason):
    out = run(facts(), report=report)
    assert "### ❔ Unknown" in out
    assert reason in out


def test_review_that_covers_no_changed_file_passes(run):
    out = run(facts(changedFiles=2), report=review("skipped", completed=0, excluded=1))
    assert "✅ Code review: nothing to review (0 of 2 changed files covered)" in out


def test_review_command_that_failed_is_never_ready(run):
    assert "### ❔ Unknown" in run(facts(), args=["--review-outcome", "failure"])


def test_unfinished_review_still_blocks_on_what_it_found(run):
    assert "### ❌ Not ready" in run(facts(), report=review("partial", comments=[HIGH]))


def test_waits_for_running_checks_and_mergeability(run):
    out = run(facts(checks=[check("test", None)]), facts(mergeable="UNKNOWN"), facts(checks=[]), facts())
    assert "✅ Ready for review" in out


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"checks": [check("test", None)]}, "1 check still running: `CI / test`"),
        ({"checks": []}, "No checks have reported"),
        ({"suites": [suite("IN_PROGRESS")]}, "1 check still running: `CI`"),
        ({"checks": [check("test", None)], "suites": [suite("QUEUED")]}, "1 check still running: `CI / test`"),
    ],
)
def test_unknown_when_the_wait_runs_out(run, changes, reason):
    out = run(facts(**changes), args=["--wait-minutes", "0"])
    assert "### ❔ Unknown" in out
    assert reason in out


def test_new_commits_make_the_result_unknown(run):
    out = run(facts(headRefOid="fff"), report=review(comments=[HIGH]))
    assert "### ❔ Unknown" in out
    assert "New commits arrived" in out


def test_commit_pushed_while_the_evidence_is_read_makes_the_result_unknown(run):
    out = run(facts(), facts(headRefOid="fff"))
    assert "### ❔ Unknown" in out
    assert "New commits arrived" in out


def test_verdict_uses_the_state_read_last(run):
    assert "❌ Merge conflicts" in run(facts(), facts(mergeable="CONFLICTING"))


@pytest.mark.parametrize("states", [[facts(state="MERGED")], [facts(), facts(state="CLOSED")]])
def test_closed_pull_request_gets_no_comment(run, states):
    out = run(*states)
    assert "nothing to say" in out
    assert readiness.MARKER not in out


def test_push_between_pages_of_checks_is_noticed(monkeypatch):
    def page(head, name):
        commit = {
            "checkSuites": {"nodes": [suite()]},
            "statusCheckRollup": {"contexts": {"nodes": [check(name)]}},
        }
        return {"headRefOid": head, "commits": {"nodes": [{"commit": commit}]}}

    monkeypatch.setattr(readiness, "query", lambda *_: [page("old", "one"), page("new", "two")])
    state = readiness.fetch_state("octo/repo", 7)
    assert state["headRefOid"] == "new"
    assert [c["name"] for c in state["checks"]] == ["one", "two"]
    assert state["suites"] == [suite()]


@pytest.mark.parametrize(
    "files,title",
    [
        ([{"filename": "changelog/7.fix.md", "status": "added"}], "✅ Ready"),
        ([{"filename": "changelog/7.fix.md", "status": "removed"}], "❌ Not ready"),
        ([{"filename": "changelog/77.fix.md", "status": "added"}], "❌ Not ready"),
    ],
)
def test_changelog_entry_must_match_this_pull_request(run, files, title):
    assert title in run(facts(), files=files, args=["--changelog", "changelog/{pr}.*.md"])


def test_newest_result_of_each_check_counts():
    checks = [
        check("test", "SUCCESS", started="2026-01-02T00:00:00Z"),
        check("test", "CANCELLED", started="2026-01-01T00:00:00Z"),
        check("build", "FAILURE"),
        check("build", None, started=None),
        check("Verdict", None, workflow="PR readiness"),
        {"context": "deploy", "state": "PENDING"},
    ]
    suites = [suite("IN_PROGRESS", "PR readiness"), suite("QUEUED", None)]
    assert readiness.latest_checks(checks, suites, "PR readiness") == [
        ("CI / test", "SUCCESS"),
        ("CI / build", None),
        ("deploy", None),
    ]


def test_same_check_from_another_event_is_kept():
    checks = [check("test", "FAILURE", event="push"), check("test", started="2026-01-02T00:00:00Z")]
    assert [result for _, result in readiness.latest_checks(checks, [], "")] == ["FAILURE", "SUCCESS"]


def test_commit_status_is_kept_apart_from_a_check_of_the_same_name():
    external = {**check("scan"), "checkSuite": {"workflowRun": None}}
    checks = [{"context": "scan", "state": "FAILURE"}, external]
    assert [result for _, result in readiness.latest_checks(checks, [], "")] == ["FAILURE", "SUCCESS"]


@pytest.mark.parametrize("fence", ["```", "````", "~~~"])
def test_findings_cannot_notify_people_or_break_the_comment(run, fence):
    content = f"Ask @octocat. </details><!-- hidden\n{fence}\nopen fence"
    out = run(facts(), report=review(comments=[{**HIGH, "content": content, "severity": "<b>@octocat"}, LOW]))
    assert "@octocat" not in out
    assert "<!-- hidden" not in out
    assert out.count("</details>") == 2
    # A quote ends any fence left open inside it.
    assert f"\n> {fence}\n> open fence\n\n</details>" in out


def test_finding_title_and_link_stay_on_one_line(run):
    finding = {**HIGH, "path": "a dir/b#1.py", "content": "Finding\r\r~~~\rrest"}
    out = run(facts(), report=review(comments=[finding]))
    assert "\r" not in out
    assert "blob/abc1234def/a%20dir/b%231.py#L3-L5" in out


def test_review_message_cannot_notify_people_or_break_the_comment(run):
    out = run(facts(), report={"status": "failed", "message": "@octocat <!-- x\n### ✅ Ready" + "x" * 9000})
    assert "@octocat" not in out
    assert "<!-- x" not in out
    assert "\n### ✅ Ready" not in out
    assert len(out) < 1500


def test_long_reviews_fit_in_one_comment(run):
    out = run(facts(), report=review(comments=[{**HIGH, "content": "x" * 9000}] * 20))
    assert len(out) < 65536
    assert "15 more in the run's review artifact." in out


@pytest.mark.parametrize("ours,path", [([], "issues/7/comments"), ([5], "issues/comments/5")])
def test_updates_its_own_comment(monkeypatch, ours, path):
    others = [
        {"id": 1, "user": {"login": "octocat"}, "body": readiness.MARKER},
        {"id": 2, "user": {"login": "github-actions[bot]"}, "body": "hello"},
        {"id": 9, "user": {"login": "other[bot]"}, "body": readiness.MARKER},
    ]
    ours = [{"id": id_, "user": {"login": "github-actions[bot]"}, "body": readiness.MARKER + "\nold"} for id_ in ours]
    gh = MagicMock(side_effect=[ours + others, {"html_url": "url"}])
    monkeypatch.setattr(readiness, "gh", gh)
    readiness.publish("octo/repo", 7, "new")
    assert gh.call_args.args[0] == f"repos/octo/repo/{path}"
    assert gh.call_args.kwargs == {"body": {"body": "new"}}


def test_reads_are_retried_and_writes_are_not(monkeypatch):
    error = subprocess.CalledProcessError(1, "gh")
    call = MagicMock(side_effect=[error, MagicMock(stdout="{}"), error])
    monkeypatch.setattr(readiness.subprocess, "run", call)
    monkeypatch.setattr(readiness.time, "sleep", lambda seconds: None)
    assert readiness.gh("read") == {}
    with pytest.raises(subprocess.CalledProcessError):
        readiness.gh("write", body={})
    assert call.call_count == 3
