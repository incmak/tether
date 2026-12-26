# Antigravity 1.6.4 choosers in narrow panes

Captured on 24 Dec 2026 on a private tmux server (`capture-pane -p -e` without `-J`), in a trusted scratch folder (B1544).
The folder and the account email are replaced at the same width. The terminal file links (OSC 8) are removed. The number
in a file name is the pane width. `mcp`, `url` and `denied` were opened at 60 columns and the pane was then resized.

- `command_four_*`, `command_short_*`: agy cuts the footer at the pane's edge. At 36 and 48 columns the cut comes just
  after a blank, and the capture drops that blank, so the row is one column short of the edge.
- `command_short_34` to `_38`: agy breaks the row "Requesting permission for:" too early, and a piece of it, a piece of a
  color code or nothing stands on the next row. From 40 columns the row is whole.
- `create_*`, `edit_*`: row 1 selected. `*_no`: after Down. Under 40 columns agy then puts "f full diff" on a second row,
  so the rows below it move down by one.
- `create_full_36`, `edit_full_36`: the same in a pane of 22 rows with no blank row left. After Down the top row leaves
  the screen, and Up brings it back.
- `denied_*`: the 6-row chooser after a denial (`antigravity_1.6.4_denied`). agy fills the first line of a row to the
  pane's edge, and each wrapped line to 2 columns before it.
- `access_*`, `mcp_*`, `url_*`: whole footers; no change was needed.
- `tasks_120`: the 4-row chooser while a background task runs. The last row names the task count before "1 needs you".
  At 100 columns and below agy leaves the task count out.

Checked live on 1.6.4: the real `/mobile/api/approval` handler (in process, private tmux) answered Yes and No on each of
the eight choosers at 36 and 48 columns, on the create, edit and command choosers in panes of 22 to 24 rows at 36 columns,
and on `tasks_120`.
