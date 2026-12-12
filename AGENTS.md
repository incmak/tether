# Coding guide

Tether is a browser chat UI for Claude Code, Codex, and Antigravity in tmux, for desktop, tablet, and phone.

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
- Server checks: `python3 scripts/run_tests.py server --jobs 8`, from the repository root.
  It runs the same tests as `cd server && python3 -m unittest discover -q`, one new process for each test module, in about 3 minutes.
  It fails when a module does not load the tests that discovery found.
  CI runs the serial `discover` command. Run it too when you change test isolation or state that tests share: only one process shows leaks between modules.
  If you run a suite with `timeout`, add `-k 10s` so a leaked child cannot keep it alive after SIGTERM.
- Run agent load tests, full test suites, builds and benchmarks in a low-weight scope.
  Use `systemd-run --user --scope --quiet --collect -p CPUWeight=20 -- COMMAND`.
  On cgroup v2, `nice -n 19` only orders tasks inside the agent's own cgroup.
  Use `CPUWeight=idle` for synthetic CPU hogs. If `systemd-run --user` is unavailable, run the command directly.
- UI checks: `cd ui && pnpm install --frozen-lockfile && pnpm exec tsc -b && pnpm exec eslint .`. Build from a clean checkout before deployment.
  To migrate an existing npm install, run `cd ui && rm -rf node_modules && pnpm install --frozen-lockfile` from the repository root. pnpm can leave old npm packages in place.
- Before a commit that changes `ui/`, run `node ui/tools/verify.cjs --surface NAME` for each changed surface and look at every screenshot. Add the printed `screenshots(...)` item to the `Verified:` line only when the driver builds the UI, the source ID matches before and after the run, and all shots pass at both 320 px and 1280 px. See [.claude/skills/verify/SKILL.md](.claude/skills/verify/SKILL.md).
- Deployment and configuration: see [README.md](README.md).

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
- Restart the backend after Python or legacy UI changes. Legacy assets load at startup; React assets come from `ui/dist`.

## Flaky tests

A test that passes on one run and fails on another is a failure.

- Do not add a sleep, a longer wait, or a retry to make a test pass.
- Fix the cause: wait on a condition, isolate the state the test shares, or use a clock the test controls.
- If you cannot fix it, delete the test. Give the reason in the commit message.
- To find flaky tests, run `python3 scripts/run_tests.py server --jobs 8 --label-flaky`. It runs each failed test once more, alone, and labels it `flaky` or `failed` in the report. The run still fails.
- This rule is for tests. Network steps in CI, such as a package download, can retry.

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
- Install with `python3 scripts/deploy-ui.py --verified STAMP BUILD_DIR ui/dist`. It preserves old chunks and publishes the entry page last.
- The commit gate checks each Claude `git commit` for a valid `Verified:` line (`server/commit_gate.py`; mode in Settings › Commit & merge, log in `~/.cache/tether/commit-gate.log`). It starts in observe mode: it logs and does not block.
  Install it as a Git `commit-msg` hook for Codex and terminal commits with `python3 server/commit_gate.py install-hook`.
- The review gate refuses a push to `main` or a tag, a `deploy-ui.py` install, and an auto-merge when the commit is not the hash that every live reviewer of the tab approved. For a `main` push and a deploy only, a clean merge of remote `main` into the approved commit also passes; a tag push and auto-merge need the exact hash. Install it from the main checkout with `python3 server/review_gate.py install-hook`; it adds a block to the `pre-push` hook. Any lookup error refuses.
- Every commit and deploy says how it was verified. End each commit message with a stamp such as `Verified: tests(server 412 ok, ui 91/93) screenshots(24) review(codex APPROVED)`, or `Verified: none (reason)`. Give the same stamp to `deploy-ui.py --verified`; it refuses an install without one and adds the `DEPLOYED.md` line. For a backend-only deploy, run `python3 scripts/verification.py log --verified STAMP --commit HASH "what changed"`. List unverified work with `python3 scripts/verification.py unverified`.
- The build writes `.build-commit`; the install records it in `ui/dist/.live-commit`. The install refuses a build that does not contain the live commit, or one from uncommitted changes. To fix, rebase or merge `origin/main` and any deployed commits not yet pushed, then rebuild. Check first with `--dry-run`. Use `--force` only to remove deployed work on purpose.
- Verify the served entry page and deployed behavior after installation.
- Use `--shots DIR` with `scripts/deploy-ui.py` or `scripts/verification.py log` to record screenshot proof.
  Keep the folder outside temporary folders.
- Run `python3 scripts/checklist.py` before a review. Add a checklist row after an incident.
- A review covers one commit. The review request names the hash and [REVIEW.md](REVIEW.md) from `origin/main`; an approval for another hash is not forwarded. Tether asks a linked reviewer only when the worker reports the work done: the last reply does not end with `Needs you: yes`, and the turn leaves no uncommitted changes and a new commit or an answer to open findings (for example a dispute). Any other turn asks nothing; `resume` still asks for the work since `hold`. Commit your work before you end a turn that a reviewer checks: only an approval of a commit with a clean tree counts as an approved commit (auto-merge needs one). If you get an approval of uncommitted work, commit in the next turn; Tether then asks the reviewer to confirm that commit.
- The backend loads the shared working tree on restart. Coordinate pending server edits before a restart.
- A public release publishes an update to all users. Publish release tags, packages, or update channels only when Mak explicitly requests a release.
