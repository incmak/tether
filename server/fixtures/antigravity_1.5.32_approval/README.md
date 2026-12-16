# Antigravity 1.5.32 chooser captures

Captured on 16 Dec 2026 exactly as `antigravity_1.5.31_approval` (same probes, scrub and widths: 120 and 50 columns,
40 rows, `capture-pane -p -e` without `-J`). The screens match 1.5.31 line for line; only the version in the banner
changed.

- `create_120` and `create_50`: "Allow creation of this file?" for `.env` (auto mode).
- `command_four_120` and `command_four_50`: the 4-row "Run this command?" for `sleep 2 && echo done`
  (`agy --mode accept-edits`).

Checked live on 1.5.32 at both widths (O1): the parser reads every chooser as actionable; raw keys are refused; the
real `/mobile/api/approval` handler (in process, private tmux) answered No, cancel (command not run) and Yes, run
command (command ran); Stop refuses on idle and on a draft and stops a working turn.
