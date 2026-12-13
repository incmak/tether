# Antigravity file and command approval captures

The captures use Antigravity CLI 1.5.30 (auto mode, Gemini 4 Neon) on a private tmux server (`capture-pane -p -e`),
in a trusted scratch folder. agy asks before it touches a sensitive file such as `.env`, so the agent was asked to
create, read and edit `.env` there.
They replace the folder with `/workspace/agyrun` and the account email with `user@example.com`.
In the banner both replacements are padded to the original width. In the path rows they are not.
The terminal file links (OSC 8) are removed; their visible text stays.

- `create_120` and `create_50` show "Allow creation of this file?" under the "Create file" title: the path with `+3`
  and the diff. The footer is `↑/↓ Navigate · f full diff`.
- `long_120` (45 rows) and `long_50x20` (20 rows) show a 40-line create. agy fits the dialog to the pane: the title,
  the rule and the path stay on top, and the diff ends with `… N more lines (f for full diff)`. The card does not
  show the whole change, so Tether keeps it read-only.
- `edit_120` and `edit_50` show "Accept this file edit?" under "Pending edit": the path with `+1 -1` and the diff.
- `edit_esc_120` is the edit chooser after Esc. agy adds
  `Esc disabled during file edits — press 1 to accept or 2 to reject.` under the footer.
- `access_120` and `access_50` show "Allow access to this file?" under "File access" with `Read: PATH`.
  The footer is `↑/↓ Navigate`.
- `create_no_120`, `create_no_50`, `edit_no_50` and `access_no_120` are choosers after Down: No is selected. The
  create and edit footers then read `↑/↓ Navigate · tab Amend · f full diff`. The access footer does not change.
  These come from other runs, so their diffs differ from the files above.
- `delete_lines_120` is an edit that only removes lines: its path row ends with `-2`.
- `create_34` and `create_30` show panes too narrow for the path row. At 34 columns agy drops the `+1` count. At 30
  columns it also cuts the path to `/workspace/agyrun/.` with no mark. The original path row was cut at exactly 30
  columns, the pane edge; the shorter replacement folder hides that here. Tether keeps both read-only.
- `command_120` shows "Run this command?" in 1.5.30. Its layout is the same as in 1.5.25.
- `command_four_120` and `command_four_50` show the 4-row "Run this command?" in default mode for `sleep 2` (B1415).
  `_row2`, `_row3` and `_row4` are the same chooser after 1, 2 and 3 Down presses. Between frames only the `> `
  mark moves. At 50 columns the `-e` capture also pads the wrapped lines of the selected row with spaces.
  Row 3 is the standing permission (`Persist to settings.json`); a raw Enter there must never come from Tether.
- `command_short_120` and `command_short_50` show the same question in accept-edits mode for `curl --version`, with
  only two rows: `Yes, run command` and `No, cancel`. At 120 columns the status reads
  `accept-edits · Gemini 4 Neon · medium`; at 50 columns agy drops it. No was answered live on both.
- The other `command_short_*` captures show the 2-row form in auto mode, where agy asks to run a command outside the
  sandbox after the sandboxed run failed (B1391):
  - `command_short_reason_120` and `command_short_reason_50`: a `Reason: ...` paragraph above
    `Requesting permission for:`. At 50 columns agy cuts the footer at the pane edge and drops the status.
  - `command_short_review_120`: the footer ends with ` · ctrl+r Review` while agy has an artifact to review.
  - `command_short_long_120`: a command wrapped over 3 rows. Wrapped rows start at the left edge.
  - `command_short_cut_80x30`: a longer command, cut to 6 rows that end with `...`.
  - `command_short_token_100x14`: a 14-row pane. agy drops the `Command` title and cuts a 300-character token
    with `...`.
- Tether answers No on the 2-row form whenever the screen matches these captures. It offers Approve only when the
  whole request is on screen under the `Command` title and the command is the same as the one `run_command` call
  in the last transcript record. A cut command, or one with a control character, gets No only.

agy 1.5.30 has no file-delete tool (it said so live): a delete is a "Run this command?" request.
