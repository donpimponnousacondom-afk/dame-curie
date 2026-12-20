---
name: babysit-pr
description: Monitor a published dame-curie pull request through CI and comments. Start once after council approval or when root asks to monitor a PR.
---

# Babysit PR

Adapted from `skills/babysit-pr` in t3dotgg/tstack (MIT; see [TSTACK-LICENSE](../TSTACK-LICENSE)). `scripts/pr-wait` is an unchanged copy. The protocol is [docs/REVIEW.md](../../../docs/REVIEW.md).

Root's assignment: a Claude Haiku agent babysits each PR. The babysitter watches and reports. It is not a council member and gives no merge verdict. It does not edit, push, merge, or post comments.

## Start it

The director starts one babysitter when the PR opens after local council approval. Local council rounds need no babysitter.
Keep that assignment across pushes. Send any follow-up to the existing babysitter.

- In Claude Code: the `Agent` tool with `model: "haiku"` and `run_in_background: false`.
- In another harness: `delegate_task` with provider `claudeAgent` and model `claude-haiku-5-5`.

## Waiting

Use one watch for the life of the PR. Never write your own watcher, polling loop or `sleep` loop.

In T3 Code the director owns `watch_pull_request`. It stays active across pushes.
The babysitter reads the head, checks and comments with `pull_request_read` and reports them. It starts no watcher.
The director checks the latest head after each approved update. A new push does not require a new babysitter.

Outside T3 Code, the babysitter runs `pr-wait`. Resume it in the same assignment if a later push needs a new check.

From the repository root:

```bash
.agents/skills/babysit-pr/scripts/pr-wait <pr> --until green
```

Use `--until green`. This repository has no Greptile or Macroscope, so the default `ready` never finishes.

- The command exits 0 when the checks are green on the head or the PR merged.
- It exits 1 when it needs action: a failed check, a conflict, a closed PR, or GitHub stayed unreachable. With `--until green` a BEHIND branch is only an event line, so report it.
- It exits 2 on bad input, or when another pr-wait watches this PR.
- Stdout has one line per real event. It remembers what it reported, in `~/.local/state/pr-wait/`, so a restart loses nothing.
- If your shell limits one command, run it again until it exits. Do not start a second copy. If it says another pid watches the PR, report that.

## Report

Return, for the head you watched:

- The full head SHA, and if the head changed while you watched.
- Each check with its run URL and its result. This repository has one workflow, `quality`, with one job, `lint`. CI does not run the tests.
- For a failed check, read its log and state the cause. Separate a repository failure from an infrastructure failure. Do not rerun it.
- Each new comment or review, with its author and link, and the merge state.

Only report checks and comments that are newer than the latest push.

## GitHub rate limits

`gh pr create`, `gh pr view` and `gh pr checks` use GraphQL. When GraphQL is used up, the REST limit is separate. Use `gh api repos/<owner>/<repo>/pulls/<n>` to read a PR, and `gh api repos/<owner>/<repo>/commits/<sha>/check-runs` for checks.

## The director's part

- A green report is news, not a merge decision. Check the gate in `docs/REVIEW.md` yourself.
- Verify each finding from a bot or a person against the source. Fix real findings. Reply with a written reason to the others.
- Right before a merge, run `git fetch` and read the PR again. Do not merge when it is BEHIND or DIRTY.
- Resolve base changes locally. Run checks and the council on the resulting commit before pushing it to the same PR.
