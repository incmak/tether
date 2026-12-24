# Antigravity 1.6.3 mode captures

Captured on 24 Dec 2026 on a private tmux server (`capture-pane -p -e` without `-J`), in a trusted scratch folder.
The folder and the account email are replaced at the same width. The number in a file name is the pane width.

- `idle_*`: a settled session with an empty input box. At 36 columns, and for accept-edits also at 50, the footer has
  no status. Then the grey hint in the box names the mode. Default has no hint.
- `draft_accept_edits_*`: with a draft, the status can start at column 0 or 1 when it fills the pane.
- `working_*`: during a turn.
- `starting_120`: the first composer of a session started with `--mode auto`. It shows no mode. Then the
  footer reads as default, and for up to 2 seconds the Shift+Tab cycle has no auto. Then agy adds it, and moves there
  if no mode key was pressed.
