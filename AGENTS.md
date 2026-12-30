# Coding guide

Tether is a browser chat UI for Claude Code, Codex, and Antigravity in tmux, for desktop, tablet, and phone.

## Development pause (Mak, 2026-12-28, until further notice)

Mak: "i would want to close work on tether and asap release a stable version and pause development until further notice".
Until Mak ends the pause, this section overrides the backlog and hand-off rules, also at Full auto.

1. Do not start, hand off or open a tab for a backlog item, even when `agent_backlog_cli.py next` says `pick`.
2. Work on Tether only when Mak asks for that work in the tab. You can still add backlog items.
3. Do not push to `main`, deploy or release without such a request.

## Test pause (Mak, 2026-12-05, until 2026-12-26)

Mak: "do the manual testing definitely, live validate UI and functionality. But don't run long test cases again
and again if they are slowing you down." Until 2026-12-26, or until Mak ends it earlier, this section overrides
the rules below where they differ.

1. Live validation is required. Check every fix live on a throwaway tab or in the test browser, and exercise the
   real behavior end to end. Where the UI changes, check it at 320 px and 1280 px. Report what you checked.
2. Long test runs: do not rerun the full suite again and again. Run focused tests while you work. Run the full
   server suite at most once per change, before the push. You can still write a focused test for changed behavior.
3. Reviews: follow the review rounds in "Cost rules" below.
4. Stamp commits and deploys with what you checked, for example
   `Verified: live(2.1.337 throwaway tab: switch to Default and back at 120 and 60) tests(focused 40 ok)`.

## Cost rules (Mak, 2026-12-06)

Mak approved these rules to cut agent usage. They stay after the test pause ends.

1. Review rounds: one round for a normal fix. A risky fix gets at most 3 rounds: it presses keys in terminals, or it
   touches login, security or deploy. Put findings after the last round in the backlog; they do not block.
   After the last round, end the review with `agent_tab_cli.py stop`.
2. Models: Opus is the worker and the Claude reviewer. Effort: medium for feature work with a clear scope and for
   side jobs, high for bug fixes and all reviews, xhigh or max when a review or task requires it (say why). Tether
   starts a tab with no effort at medium and a reviewer tab at high, and does not block a higher effort (B1268).
   Use Fable only when Mak asks for it or for a critical review. Use Sonnet only for small side jobs: lookups, test
   probes, small UI nits.
3. One backlog item per tab. Close the tab when its item is done. Start the next item in a new tab.
4. Backlog picking: run `agent_backlog_cli.py next`. Its first word says what to do:
   - `priority`: take one of the listed items first. Mak marked them.
   - `pick`: fewer than 5 other agent tabs work in this tmux session. Take the listed item you judge most valuable,
     not simply the oldest.
   - `hold`: do not start a new backlog tab.
   - `none`: no open item is left. Stop.
   Run `agent_backlog_cli.py priority B12` (or `--off`) only when Mak asks.

## Layout and checks

- `server/`: Python standard-library server, agent adapters, fixtures, and tests.
- `ui/`: React/Vite UI. Production builds go to `ui/dist`, served at `/chat/`.
- `server/index.html` and `server/app.js`: legacy UI, served at `/mobile/chat/`.
- Before testing or building, read [Tests and builds](AGENT_OPERATIONS.md#tests-and-builds).
  Use the low-weight scope for full suites, builds, load tests and benchmarks.
  Before a push, run the server suite once for server changes. For UI work, run typecheck, lint
  and the surface verifier. Inspect all screenshots at 320 and 1280 px before committing.
- If a test is flaky, follow [Flaky tests](AGENT_OPERATIONS.md#flaky-tests). Never hide failures with retries.
- For deployment configuration see [README.md](README.md).

## Rules and architecture

- Keep secrets, personal paths, and private host names out of the repository.
- Use `server/paths.py` and environment overrides for agent and state paths.
- Keep the core server free of third-party Python dependencies.
- Chat comes from agent transcripts. Pending prompts come from the tmux pane.
- Auth lives in `server/auth.py`. Preserve cookie checks, Origin checks, and the `X-Codex-Mobile` header for writes.
- Bind writes to the selected pane and conversation. Reject stale identities and preserve existing terminal drafts.
- Input checks live in `terminal_input.py`, `terminal_replies.py`, `model_picker.py`, and `shortcuts.py`, under `server/`.
- For agent parser changes, inspect record types and check behavior across all three agents.
- Tests use fixtures and isolated or mocked processes. Use mocks for UI writes; they control real terminals.
- A test or a one-off live probe that starts a real agent in tmux uses `private_tmux` from `server/test_tmux_isolation.py`.
  A raw `tmux -S ... kill-server` leaves the Codex app-server daemon running: it leaves the pane's process tree (B632).
- A live check that needs a real Tether tab uses `agent_tab_cli.py start --test --agent claude|codex "TASK"`.
  The first call starts a test tab. Each later `--test` call with the same agent, `--model`, `--effort` and `--cwd`
  sends the task to your idle test tab instead of a new tab (B1149). Keep its conversation: do not `/clear` it. `list` shows your test tabs.
  Close them with `close --pane %N` when the item is done. A check of how Tether starts, links or closes tabs
  (first run, sign-in, review links) needs a fresh tab: start it without `--test`.
- To find why a send failed, run `python3 server/agent_send_log_cli.py [--pane %N] [--since "2 hours ago"]`. It reads the
  journal lines from `_log_failed_send` in `server.py` and `_wake` in `watches.py`. Code that catches a send error must log its reason.
- Restart the backend after Python or legacy UI changes. Legacy assets load at startup; React assets come from `ui/dist`.

## Terminal screens change with each agent update

Claude Code, Codex and Antigravity redraw their screens between versions. Code that reads or drives a screen must survive that.

1. Prefer a channel that does not depend on the screen: the process, transcript, session and task files. Use the screen only when no such channel exists.
2. Code that reads a screen must refuse when the screen does not match what it expects. It must never guess, press keys on an unverified row, or act on a partial match.
3. Keep real captured screens for each agent version in `server/fixtures/`, for example `server/fixtures/claude_2.1.325_tasks/`. Test the parsers against them. Remove private paths from captures before you commit them.
4. After each agent update, test each screen-driven write live on a throwaway tab, for example Stop on agents, shells and monitors. Add fixtures for any screen that changed.
5. When a refusal may come from a new version, say so in the error and name the version.

## Internal deployment and public release

- Internal deployment updates Mak's running Tether. Complete authorized work through checks, a scoped commit, and internal deployment automatically.
- Routine commits, pushes, and internal deployments need no additional approval from Mak.
- The session that completes the work owns deployment. Use another session only when Mak explicitly assigns it.
- Before committing or deploying, inspect shared files and active sessions for overlapping changes.
- Contact the sessions that own conflicting changes. Agree on file or hunk ownership, consolidate compatible changes, and verify the result.
- Resolve routine conflicts between sessions. Ask Mak only when the conflict requires a product decision or destructive action.
- Preserve unrelated work. Build the UI from the selected commit in a clean checkout, then install the output atomically.
- Before committing, reviewing, pushing or deploying, read [Commit, review and deploy](AGENT_OPERATIONS.md#commit-review-and-deploy).
  Run the checklist before review. Use the exact reviewed commit and preserve the review and verification gates.
  Add a `What's new: SENTENCE` line to the commit for each change that a user can notice.
  End each commit and deploy record with a Verified line. Use the atomic UI installer. Coordinate backend
  restarts and check the served page and live behavior after deployment.
- A public release publishes an update to all users. Publish release tags, packages, or update channels only when Mak explicitly requests a release.
