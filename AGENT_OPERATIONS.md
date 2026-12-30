# Tether operations

## Tests and builds

- Server checks: `python3 scripts/run_tests.py server --jobs 8`, from the repository root.
  It runs the same tests as `cd server && python3 -m unittest discover -q`, one new process for each test module, in about 3 minutes.
  It fails when a module does not load the tests that discovery found.
  A module with more than 50 tests runs in parts, each in its own process. `--jobs` is the most jobs that run at once: while other work
  keeps all CPUs busy, the runner starts fewer (at least 2) and says so in its summary (B1877).
  CI runs the serial `discover` command. Run it too when you change test isolation or state that tests share: only one process shows leaks between modules.
  If you run a suite with `timeout`, add `-k 10s` so a leaked child cannot keep it alive after SIGTERM.
- The server suite does not run the tests in `scripts/`. After a change in `scripts/`, or in a server module that a script there imports, also run
  `python3 scripts/run_tests.py scripts --jobs 8` (under 1 minute).
- Run agent load tests, full test suites, builds and benchmarks in a low-weight scope.
  Use `systemd-run --user --scope --quiet --collect -p CPUWeight=20 -- COMMAND`.
  On cgroup v2, `nice -n 19` only orders tasks inside the agent's own cgroup.
  Use `CPUWeight=idle` for synthetic CPU hogs. If `systemd-run --user` is unavailable, run the command directly.
- UI checks: `cd ui && pnpm install --frozen-lockfile && pnpm exec tsc -b && pnpm exec eslint .`. Build from a clean checkout before deployment.
  To migrate an existing npm install, run `cd ui && rm -rf node_modules && pnpm install --frozen-lockfile` from the repository root. pnpm can leave old npm packages in place.
- Before a commit that changes `ui/`, run `node ui/tools/verify.cjs --surface NAME` for each changed surface and look at every screenshot. Add the printed `screenshots(...)` item to the `Verified:` line only when the driver builds the UI, the source ID matches before and after the run, and all shots pass at both 320 px and 1280 px. See [.claude/skills/verify/SKILL.md](.claude/skills/verify/SKILL.md).
- Deployment and configuration: see [README.md](README.md).

## Flaky tests

A test that passes on one run and fails on another is a failure.

- Do not add a sleep, a longer wait, or a retry to make a test pass.
- Fix the cause: wait on a condition, isolate the state the test shares, or use a clock the test controls.
- If you cannot fix it, delete the test. Give the reason in the commit message.
- To find flaky tests, run `python3 scripts/run_tests.py server --jobs 8 --label-flaky`. It runs each failed test once more, alone, and labels it `flaky` or `failed` in the report. The run still fails.
- This rule is for tests. Network steps in CI, such as a package download, can retry.

## Commit, review and deploy

- Install with `python3 scripts/deploy-ui.py --verified STAMP BUILD_DIR ui/dist`. It preserves old chunks and publishes the entry page last.
- The commit gate checks each Claude `git commit` for a valid `Verified:` line (`server/commit_gate.py`; mode in Settings › Commit & merge, log in `~/.cache/tether/commit-gate.log`). It starts in observe mode: it logs and does not block.
  Install it as a Git `commit-msg` hook for Codex and terminal commits with `python3 server/commit_gate.py install-hook`.
  It also installs `post-commit` and `post-merge`. They record each landed commit, so review binding does not need the reflog. Run it again in a repository that has only the old hook.
- The review gate refuses a push to `main` or a tag, a `deploy-ui.py` install, and an auto-merge when the commit is not the hash that every live reviewer of the tab approved. For a `main` push and a deploy only, a clean merge of remote `main` into the approved commit also passes; a tag push and auto-merge need the exact hash. Install it from the main checkout with `python3 server/review_gate.py install-hook`; it adds a block to the `pre-push` hook. Any lookup error refuses.
- Every commit and deploy says how it was verified. End each commit message with a stamp such as `Verified: tests(server 412 ok, ui 91/93) screenshots(24) review(codex APPROVED)`, or `Verified: none (reason)`. Give the same stamp to `deploy-ui.py --verified`; it refuses an install without one and adds the `DEPLOYED.md` line. For a backend-only deploy, run `python3 scripts/verification.py log --verified STAMP --commit HASH "what changed"`. List unverified work with `python3 scripts/verification.py unverified`.
- A commit that changes something a Tether user can notice has one line for each change: `What's new: SENTENCE`. Put it above the `Verified:` line, on one line, without line breaks. Write one plain sentence about what the user sees or can do now, with no file names, item numbers or internal words, for example `What's new: The project menu shows how many tabs wait for you in each project.` Internal commits have no such line. The build puts the lines in `updates.json`; the update bar and Settings > What's new show them. A backend-only change with such a line also needs a UI build and install, or nobody sees the sentence.
- The build writes `.build-commit`; the install records it in `ui/dist/.live-commit`. The install refuses a build that does not contain the live commit, or one from uncommitted changes. To fix, rebase or merge `origin/main` and any deployed commits not yet pushed, then rebuild. Check first with `--dry-run`. Use `--force` only to remove deployed work on purpose.
- Verify the served entry page and deployed behavior after installation.
- Use `--shots DIR` with `scripts/deploy-ui.py` or `scripts/verification.py log` to record screenshot proof.
  Keep the folder outside temporary folders.
- Run `python3 scripts/checklist.py` before a review. Add a checklist row after an incident.
- A review covers one commit. The review request names the hash and [REVIEW.md](REVIEW.md) from `origin/main`; an approval for another hash is not forwarded. Tether asks a linked reviewer only when the worker reports the work done: the last reply does not end with `Needs you: yes`, and the turn leaves no uncommitted changes and a new commit or an answer to open findings (for example a dispute). If the reviewer answers a dispute with `DEFERRED`, the findings stay open: a last reply that starts with `DISPUTED` asks again at the same commit. Any other turn asks nothing. If a finished turn leaves uncommitted changes, Tether tells the worker once for each commit why no request went out. If Tether cannot tell which commit a command made (for example `cd "$W" && git commit -F file` in a repository without the Git hooks), it asks nothing and tells the worker once: reply with the full hash, or commit with `git -C /full/path commit`. A hash finds a commit only in the repository that Tether expects. If it finds none, Tether says once to run `git -C /full/path commit --amend --no-edit` (only for a commit that is not pushed). `resume` still asks for the work since `hold`. Commit your work before you end a turn that a reviewer checks: only an approval of a commit with a clean tree counts as an approved commit (auto-merge needs one). If you get an approval of uncommitted work, commit in the next turn; Tether then asks the reviewer to confirm that commit.
- The backend loads the shared working tree on restart. Coordinate pending server edits before a restart.
