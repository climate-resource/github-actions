# PR readiness

A reusable workflow that posts one comment saying whether a pull request is ready for review, and updates it on each run.

> ### ❌ Not ready: 2 blockers
>
> - ❌ Code review: 1 critical or high finding (5 of 7 changed files covered)
> - ❌ Changelog entry missing: `changelog/123.*.md`
> - ✅ Checks pass (7)
> - ✅ No merge conflicts
> - ✅ No unresolved review threads or requested changes

The verdict is advice. The workflow passes whatever it says, so do not make it a required check.

## What it checks

| Check            | Blocks when                                                          | Unknown when                                    |
| ---------------- | -------------------------------------------------------------------- | ----------------------------------------------- |
| Code review      | There is a critical or high finding                                  | The review failed, hit a limit or had no key    |
| Other checks     | One did not pass                                                     | One still runs after 30 minutes, or none ran     |
| Merge conflicts  | The branch conflicts with its base                                   | GitHub has not worked it out                    |
| Reviewers        | A review thread is unresolved, or a reviewer's change request stands | Never                                           |
| Changelog        | No changed file matches the `changelog` input                        | Never                                           |

An unknown result is never reported as ready.

[Open Code Review](https://github.com/alibaba/open-code-review) reviews the diff.
It skips file types it does not cover, such as Markdown, and the comment says how many changed files it covered.
Findings stay in the comment rather than in review threads, so they never count as unresolved threads.

## Consumer recipe

`.github/workflows/pr-readiness.yml` in the consumer repo:

```yaml
name: PR readiness

on:
  pull_request:
    types: [opened, ready_for_review]
  issue_comment:
    types: [created]

jobs:
  readiness:
    uses: climate-resource/github-actions/.github/workflows/pr-readiness.yml@v1
    permissions:
      actions: read
      checks: read
      contents: read
      pull-requests: write
      statuses: read
    with:
      authors: '["octocat"]'
      changelog: "changelog/{pr}.*.md"
    secrets:
      anthropic-api-key: ${{ secrets.ANTHROPIC_API_KEY }}
```

A check runs when a listed author opens a pull request that is not a draft, marks one ready,
or comments exactly `/ready-check`, which also works on a draft.
The author and whoever starts or re-runs the check must both be listed.

- A later push does not start a new check. The comment names the commit it covers.
- GitHub does not run `pull_request` workflows while a branch has conflicts. Comment `/ready-check` there instead.
- Keep this in a workflow of its own, because the verdict ignores every job in the workflow it runs in.

Repository-specific review rules go in `.opencodereview/rule.json`.
They are read from the base branch, so a pull request cannot change the rules it is reviewed against.
The reviewer also leaves out any file the pull request's own `.gitignore` matches.
Such a file still counts as changed in the comment.

## Cost

Each review is billed to the API key.
`max-tokens` caps a single review, and the comment says how many tokens it used.
The cap counts cached input, which costs far less than the rest.

## Security

- The diff, and any file the reviewer opens for context, is sent to Anthropic.
- The review job holds the API key and has read-only access. The job that comments never sees the key.
- Code from the pull request is read but never run.
- Pull requests from forks are refused.
- Anyone who can push a branch to the repository can use the key, as with any Actions secret. Give the key a spend limit.
- Use runners that start clean for each job, because both jobs run on the same label.
