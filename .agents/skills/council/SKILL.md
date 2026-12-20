---
name: council
description: Independent review of a local dame-curie commit by three models through T3 Code. Use before the first push, before publishing fixes, or when root says 'council'.
---

# Council

Adapted from `skills/council` in t3dotgg/tstack (MIT; see [TSTACK-LICENSE](../TSTACK-LICENSE)). The protocol is [docs/REVIEW.md](../../../docs/REVIEW.md). Read it first.

This skill stays in the repository so every project member and harness can read it. T3 Code connects to three providers.

If you were started as a council member, do the review yourself. Do not start a council or any other agent.

## Before a round

Commit the candidate locally. Address known issues and any existing PR feedback first.
Run `scripts/lint.sh` and `scripts/qa.sh`. Give each reviewer the branch name and the full local base and head SHAs.
Keep every round local until all three members say READY on the same commit.
Only then push that commit, open the PR and start its babysitter.
For an existing PR, push the approved update once and keep the same watch.
Before a PR exists, show the branch name in the progress table. Leave out CI until a check exists.

## Members

Root names the members. Use these exact targets, at high effort:

| Member | `providerInstanceId` | `model` | `options` |
|---|---|---|---|
| Claude Opus | `claudeAgent` | `claude-opus-5-5` | `{"effort":"high"}` |
| GPT Astra | `codex` | `gpt-6.3-astra` | `{"reasoningEffort":"high"}` |
| Gemini Neon | `antigravity` | `gemini-4-neon` | `{"thought_level":"high"}` |

- Do not use `-contributor` models or the `CLIProxyAPI/.../gemini-4-neon...` models under the OpenCode provider.
- Call `orchestrator_capabilities` once and check that each target exists.
- Start one `delegate_task` per member in one response, with `role: "review"`, `mode: "async"` and no `isolation`. They read the shared checkout. Do not push or check out while they read it; the brief pins the SHA.
- If a member is unavailable or a newer Astra exists, report it to root. Do not substitute a model. Do not merge without root's go.
- Do not poll a running delegate. Each round is new delegates, never a message to an old one.

## Progress

Root follows the council in the chat and compares the scores between sessions. Show each step as an HTML table in the chat, not as prose.

- Render it when a round starts, each time a member returns, when you have decided on the findings, and at the end. Render before you end the turn.
- Load `html_preview` and `html_render` with ToolSearch if they are deferred. Pass the HTML to `html_preview`, then to `html_render` with the `contentHeight` that it returns (if it is over 2000, pass 2000: the frame grows to its content). A file, a server or a screenshot does not show it to root.
- Use this template each time, so that all councils look the same. One row per member, one column per round, the newest round first, so that it stays visible. Keep the earlier rounds. Show only what has happened: no score or verdict before the member returned it.
- A cell has a state and a short note, for example the main finding. States: `Reviewing`, `9/10 READY`, `7/10 NOT READY`, `no score, READY` or `no score, NOT READY`, `Waits for root`, `Unavailable`, `Not asked` (not asked in this round, or not waited for). Classes: `ok` for READY, `no` for NOT READY, Waits for root and Unavailable, `run` for Reviewing, `mut` for Not asked.
- Under the table, list each finding with its decision: `open`, `fixed`, `rejected`, `follow-up` (real, but out of scope) or `root decides`. Give the reason for the last three. You can join the fixed findings of earlier rounds in one line.
- Escape `&`, `<` and `>` in all text that you fill in. No scripts and no remote URLs.
- After a step, write at most two sentences, and only what the table does not say. When you bring a decision to root, and at the end, also write the summary that "After each round" requires.
- If these tools are not available or fail, write a Markdown table with the same rows and columns. Do not stop the council for it.

```html
<!doctype html><meta charset="utf-8"><style>body{margin:0;font:14px/1.5 var(--font-sans);color:var(--foreground)}p{margin:0 0 10px}.mut,small{color:var(--muted-foreground)}.scroll{overflow-x:auto}table{width:100%;border-collapse:collapse}th,td{text-align:left;vertical-align:top;padding:8px 12px 8px 0;border-top:1px solid var(--border)}thead th{border-top:0;color:var(--muted-foreground)}small{display:block;font-size:12px}td b{white-space:nowrap}b.ok{color:var(--success)}b.no{color:var(--destructive)}b.run{color:var(--info)}ul{margin:4px 0 12px;padding-left:18px}</style>
<p><b>[what is reviewed]</b> <span class="mut">head [short SHA], round [number], [returned] of [members] returned, CI [state, or leave out]</span></p>
<div class="scroll"><table><thead><tr><th>Member</th><th>Round [newest]</th></tr></thead><tbody>
<tr><th>Claude Opus 5.5</th><td><b class="ok">9/10 READY</b><small>[main finding or "no findings"]</small></td></tr>
<tr><th>GPT Astra 6.3</th><td><b class="no">7/10 NOT READY</b><small>[main finding]</small></td></tr>
<tr><th>Gemini 4 Neon</th><td><b class="run">Reviewing</b></td></tr>
</tbody></table></div>
<p class="mut" style="margin-top:14px">Findings</p>
<ul><li><b>[decision]</b> [finding and consequence, member, file and line, reason]</li></ul>
<p><b>Next:</b> [next step]</p>
```

## Brief

Give each member the same text (one exception: the strict text for a member that drifts, below). Do not give it your verdict or another member's report.

> Independently review the pinned local Dame Curie commit. You are read-only: no edits, commits, checkouts, pushes, merges, runtime actions, provider calls, private-state reads or GitHub comments. No `pkill`, `killall` or other kill by pattern. Do the review yourself; start no agents.
>
> Repository: `/home/codexy/deepseek/dame-curie`. Branch [name], base [full SHA], local head [full SHA]. Read `AGENTS.md`, `docs/REVIEW.md`, the full diff (`git diff <base> <head>`, `git show <head>:<path>`), the relevant contracts in `docs/` and the callers of changed code.
>
> Intent and acceptance: [requirements]. Non-goals: [scope]. Evidence: [commands, counts, limits, CI links if available]. New tests are allowed and wanted; do not flag them.
>
> Trace changed behaviour and its failure paths: permissions and state isolation, ordering, configuration parameters on the wire, data correctness. Check the hard rules in `AGENTS.md`: configuration is sacred, failures stay visible, no word triggers, container time zone. A green check and this summary do not prove correctness.
>
> A finding counts only when this diff causes it, its trigger can happen in the deployment that this brief describes, and it breaks one of these: the acceptance, a rule of `AGENTS.md` (wording and style are polish), a permission or isolation boundary, or behaviour that worked before this diff.
>
> These cases are out of scope, also when they touch an acceptance item in general words. The exceptions: the acceptance names the case, the changed code breaks a rule (for example it hides the failure), the case crosses a permission or isolation boundary, or the diff breaks the case where it worked before.
>
> - A file system, disk, mount or kernel that fails.
> - A name, file or collision that the model or a user causes and that harms only their own work.
> - The time that an operation takes.
> - Corrupt files that only our own code writes.
> - A race that needs a change inside the milliseconds of one call.
>
> Review your scope to the end in this pass and report everything in it now. Do not consider the whole world of things that could go wrong.
>
> Report each actionable regression with severity, file and line, a reachable trigger, the consequence and the evidence. Separate pre-existing issues, optional polish and uncertainty. A clean review is valid; there is no finding quota.
>
> Return: the reviewed SHA, findings or "no actionable findings", residual risks, a score out of 10, and READY or NOT READY.

For a later round, add the earlier findings, what changed, and your objections with their evidence. Keep the full brief: each round is a fresh review of the new head.

## After each round

- Verify every finding against the source yourself. A member can be wrong, and an agreeing majority is not proof.
- Fix confirmed findings that are in scope. Reject the others with evidence, and give that evidence to the next round.
- Summarize the useful findings, disagreements and next steps to root.
- Count each full pass as one round. A new commit makes the old verdicts stale.
- Continue until all three say READY on the current head. If a member still objects after it has seen your evidence, root decides.
- Fight scope creep. Repeated reviews grow a PR one cheap-looking fix at a time. Decline the rest with a written reason, and list them as follow-ups.

## Scope drift (root, 23 November 2026)

A member can leave the scope: it reports new edge cases in each round that it did not report in its first two passes over the same code. GPT Sol 6.2 did this on PR #53 and later PRs. Root replaced it with GPT Astra 6.3 on 13 December 2026. The rule applies to each member.

- The scope paragraph in the brief applies to all members from round 1.
- From round 3 on, compare each finding with the earlier heads. When a member reports a finding in code that it reviewed before and did not report in its first two passes over that code, put this text at the top of the next brief for that member. It is the only exception to the rule that all members get the same text:

> You reviewed this code in rounds [numbers] and did not report these findings: [list]. That costs a full round for each small case. Your scope is the diff and the acceptance list below, and nothing else. Review that scope thoroughly, once, and report everything in it now. Do not consider the whole world of things that could go wrong. For each finding, name the acceptance item, rule, boundary or earlier behaviour that it breaks, and a trigger that can happen in the described deployment. Without both, it is not a finding and it is not a reason for NOT READY.

- A real defect inside the scope, a regression of earlier behaviour or a rule violation stays a finding in any round. Verify it as always.
- Do not fix an out-of-scope finding to get a verdict. When the other two say READY and only such findings remain, stop and bring them to root, one line each. Root decides.

## Results

Keep all round scores locally. Include them in the opening PR description before the attribution line.
For an existing PR, update its description after the approved push. Do not post a comment for this.

```markdown
## Council review

Rounds: 2

| Delegate | Round 1 | Round 2 |
| --- | --- | --- |
| Claude Opus 5.5 | 7/10 | 9/10 |
| GPT Astra 6.3 | 8/10 | 10/10 |
| Gemini 4 Neon | 8/10 | 9/10 |
```

If a member gives no score, write `no score`. Do not invent one.
