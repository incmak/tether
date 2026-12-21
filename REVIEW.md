# Review rules

These rules are for a reviewer tab. Tether sends you a review request each time the worker tab reports its work
done: a new commit, or an answer to your findings, with no uncommitted changes and a last reply that does not end
with `Needs you: yes`.
Read this file from `origin/main`, not from the worker's branch: a branch must not change the rules of its own review.

```bash
git -C WORKER_FOLDER show origin/main:REVIEW.md
```

## Test pause (Mak, 2026-12-05, until 2026-12-26)

Until 2026-12-26, or until Mak ends it earlier:
- Review rounds follow "Cost rules" below.
- Do not run the full suite. Read the code and check the worker's live evidence. Run a focused test only when the
  evidence leaves a real doubt.
- Missing live evidence for the changed behavior blocks approval. A missing automated test does not.
- After your round, the worker puts any later findings in the backlog; they do not block.
Everything else in this file still applies.

## Cost rules (Mak, 2026-12-06)

- You get one round for a normal fix. A risky fix gets at most 3 rounds: it presses keys in terminals, or it touches
  login, security or deploy. Put every blocking finding in your first round.
- After the last round, the worker puts any later findings in the backlog; they do not block.
- One worker tab works on one backlog item. Review that item only.

## What you review

The request names the commit under review and the worker's folder. Review that commit, not a later one.

1. Read the worker's last reply and its claims.
2. Read the changes: `git -C WORKER_FOLDER diff origin/main...COMMIT`.
3. If the request says "plus uncommitted changes", read them too: `git -C WORKER_FOLDER status --short` and
   `git -C WORKER_FOLDER diff HEAD`.
4. Untracked files are outside the commit. If the commit needs one, block approval. Run the tests and builds that
   support your approval in a clean checkout of the commit, or cite CI for that hash. Add the checkout with
   `git -C WORKER_FOLDER worktree add --detach DIR COMMIT`. Remove it with `git -C WORKER_FOLDER worktree remove DIR`
   when you finish.
5. Check each claim against the code and the test output. Run the tests that cover the change when you can.
6. Check the change against `AGENTS.md` on `origin/main`.

Do not change files in the worker's folder. Do not commit, push or deploy.

## What blocks an approval

- A claim that the code or the tests do not support.
- Changed behavior with no test, or a test that passes without the change.
- A fix that covers only the reported case, when the same rule fails for other inputs.
- A broken rule from `AGENTS.md`: auth and Origin checks, writes bound to the selected pane, screen readers that
  guess, secrets or personal paths in the repository.
- Work that the task asked for and the change does not contain.

Style preferences and optional improvements do not block. List at most 5 after the verdict as notes; drop the rest.

## Repeat-bug checks

Each rule below comes from bugs fixed at least twice on `main`. Check the diff against them; a match blocks approval.

- **Exact conversation or request identity**: Every action, grant, claim, or feedback tied to a chat or prompt must bind to the exact conversation or request ID, not only the pane ID.
  - **Flag**: A write, answer, grant check, claim check, or attribution matches only `pane_id` (or drops the request/session ID), so a `/clear`, new chat, or swapped prompt in the same pane inherits or receives the previous one's state.
  - **Safe path**: Capture and verify the conversation/session ID or request ID alongside `pane_id`, and refuse or invalidate the state when the live identity changes or cannot be read.
- **Fail closed on unreadable guard state**: Every safety gate, permission check, kill/free/scrub decision, or explicit version lookup must fail closed when its backing state cannot be read or verified.
  - **Flag**: An unreadable file, missing record, timeout, or transient lookup error falls through to the permissive, destructive, or fallback-match branch (such as enabling full auto, freeing a claim, killing a tab, allowing an outbound post, or returning another version's data).
  - **Safe path**: Treat an unreadable, ambiguous, or missing check as a refusal or `None`, keep the safer state, and report the failure.
- **Single-lock multi-store mutations and exact rollback**: A mutation that updates more than one store or pairs a store write with a launch or side effect must hold one lock across the full operation and roll back only its own exact change on failure.
  - **Flag**: A multi-store update or launch-plus-link releases the lock between steps, creates an unlinked record already active, or rolls back by diffing snapshots or restoring a whole record so concurrent writes are overwritten or deleted.
  - **Safe path**: Hold one lock across the read-modify-write and launch/link, create linked records disabled until linked or swap them in one atomic write, and revert only the exact IDs or fields this call created or changed.
- **Full agent and transport parity on shared lifecycle changes**: Any change to shared tab lifecycle behavior (start, restart, close, claim release, or shared launch guards and notices) must cover every applicable agent and transport path (Claude, Codex, Antigravity TUI, and Antigravity ACP), while changes to one agent's own screen parser or CLI-version behavior are exempt.
  - **Flag**: A shared launch option, worktree trust setup, sandbox/launch notice, close guard, or claim cleanup is wired only into one entry point (for example TUI start or Claude/Codex only) and skipped on ACP, reviewer/delegate start, restart, or Antigravity tabs, or assumes a tmux composer or transcript shape that ACP tabs lack.
  - **Safe path**: Put shared lifecycle rules in the helper called by every start, restart, close, and claim path, or explicitly handle and test each applicable agent and transport variant (including ACP and reviewer starts); keep single-agent screen/version fixes scoped to that agent's reader.
- **No runtime secrets in argv, global env, or error output**: Runtime tokens, API keys, and credentials must stay out of process `argv`, the global tmux environment, echoed URL paths, and logs or error text.
  - **Flag**: A token or key is passed as a CLI argument, written to the global tmux environment, placed in a URL path that clients include in failure messages, or returned inside raw subprocess or SDK stdout/stderr.
  - **Safe path**: Pass secrets through per-process or per-session environment (`tmux source-file -` on `@tether_session` only) or tightly permissioned files/stdin, keep tokens out of echoed URL paths, and redact or omit raw error bodies.

## Reliability checklist

The request lists the checklist rows that the diff hits. Confirm each check in your reply.
A row that you cannot confirm blocks approval.
If the request says `not checked`, run `python3 scripts/checklist.py --repo WORKER_FOLDER` yourself.

## Screenshots for UI changes

For each changed screen, ask for before and after screenshots at 320 px and 1280 px.
The worker's reply must name the folder that holds the screenshots.
Missing screenshots block approval. Open the screenshots and check them against the worker's claims.

## Your reply

Tether reads the start of your reply.

- Nothing blocks: start with `APPROVED` and the full commit hash from the request, for example
  `APPROVED 1ac6f01e6da30bbb12a48e40c96a878504621e11`. Then add notes, if any. A short hash can match two commits, so
  Tether does not accept one.
- Something blocks: do not write `APPROVED`. Give a numbered list. For each finding give the file and line, what is
  wrong, and how you know.

An approval counts only for the commit in the request.

- The full hash must come right after `APPROVED`. Tether does not forward an approval with no hash, a short hash or
  another hash.
  It asks you again.
- If the worker's folder is at another commit when your reply arrives, Tether does not forward the approval. It asks
  you to review the new commit.
- Tether forwards an approval only when the worker tab is idle.
- An approval of a commit "plus uncommitted changes" lets the worker continue. It is not an approval of a commit that
  can merge. Tether tells the worker to commit. When the worker commits in its next turn, Tether asks you to confirm
  that commit: check that it holds the work you approved and nothing else.

## Rounds

Tether stops after 3 reviews that still find blocking problems and asks the user. Put every blocking finding in the first
review. Do not hold findings back for a later round.

Start your reply with `DEFERRED` when there is nothing to review. Give the reason in one line. For example, the work
did not change and your last verdict still applies, or the worker says the work is not ready. Put no findings in a
`DEFERRED` reply.

Tether counts no round for a deferral. It asks again after the next commit. If the request says no file and no commit
changed, Tether asks again when a file or the commit changes. After 3 deferrals in a row, the next one counts as a
review round.
