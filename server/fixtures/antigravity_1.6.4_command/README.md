# Antigravity 1.6.4 command chooser with long and multi-line commands (B1382)

Captured on 25 Dec 2026 on a private tmux server (`capture-pane -p -e` without `-J`), in a trusted scratch folder, in
accept-edits mode. The folder and the account email are replaced at the same width. The terminal file links (OSC 8) are
removed. The name is CASE_WIDTH, or CASE_WIDTHxHEIGHT for a short pane (else 45 rows). `commands.json` holds the
`CommandLine` that each screen's transcript recorded.

- `wrap_*`, `token_50`, `lines_*`, `short_*`: the whole command is on the screen. agy wraps at the left edge and drops
  the space there, breaks a long word mid-word, and indents each line of a multi-line command by 3 spaces.
- `long_120`: whole, wrapped on 7 rows. `long_50`, `long_50x20`: cut, "..." ends the last row.
- `many_*`: cut, "⋯ (8 lines hidden)".
- `short_30`: under 34 columns the "Requesting permission for:" row breaks in a way Tether does not read.
- `*_ctrlg`: the "Expanded Tool Permission Editor" that ctrl+g opens. Enter confirms there, so no key reaches it.
