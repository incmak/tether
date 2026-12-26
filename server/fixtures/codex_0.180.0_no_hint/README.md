# Codex 0.180.0 drafts with no hint row

These screens came from Codex 0.180.0 TUI panes in a private tmux on Linux (B1669). The last number is the pane width.

An idle tab with a draft and no warnings leaves the footer's hint row blank. The status block is then the last text
on the screen. The files keep that blank last row, so do not strip their end.

- `one-row`, `two-rows`: a pasted draft before Enter. `two-rows` is the `two-rows-120` message of `codex_0.177.3_draft`.
- `lookalike`: a typed rule and a typed status row. Codex indents both inside its own rules.
- `wrapped-status`: a status line of six items that wraps to a second row.
- `menu`: a draft that ends in `@sam`. The open menu blanks the hint row too, and there Enter picks a menu row.
- `hidden-menu`: the same in a pane of 8 rows. The menu is open, but Codex has no room to draw it.
- `mention`: the same `@sam` draft pasted with a space after it, before Enter (B1672). The space closes the menu.
- `mention-fill`, `mention-full`: the word leaves one free column, or none. The cursor is then on the empty next row,
  at column 2 after the space of `mention-fill` and at column 3 after the space of `mention-full`.
- `mention-emoji`, `mention-joined`: emoji whose width in Codex differs from the sum of their characters.
- `mention-wide-space`: the word leaves one free column, and the wide space (U+3000) after it wrapped.
- `mention-emoji-full`: an emoji fills the row. Codex 0.177.3 leaves a stray cell there, so Tether refuses that draft.
- `command`: `/status` before Enter (B1674). The menu is open, and Enter runs its selected row. `command-short` is the
  same in a pane of 8 rows. In `command-prefix` the draft is `/stat`, but the selected row is `/status`.
- `command-args`, `command-value`, `command-unknown`: `/rename probe name`, `/usage daily` and `/foo bar` before Enter.
  The space closes the command menu.
- `command-values`: `/raw on` before Enter, with Codex's menu of argument values open.
- `command-fill`: `/status` when Codex knows the terminal's background. The selected row has a fill, and the box has no
  rules.
- `fill-*`: the filled box (B1681). Codex fills the box, with one blank row above and below the draft, and draws no
  rules when it can read the terminal's background. `fill-empty` is the empty box, `fill-256` has 256 colors, `fill-lines`
  has a blank row in the draft, and `fill-lookalike` ends in a typed rule and status row. `fill-command-args` is
  `/rename probe name` before Enter, and `fill-command-args-after` the box after it. `fill-command-panel` is the panel of
  `/status`.
- `fill-full`, `fill-tall`: a draft that leaves no room for the footer (B1685). `fill-full` fits a pane of 8 rows
  exactly. `fill-tall` has 46 rows in a pane of 40, so a dim `↑` marks the hidden ones.
- `fill-squeezed`, `squeezed`: one row shorter, in a pane of 8 rows. The status is the only footer row.
  `fill-squeezed-empty` and `squeezed-empty` are the empty boxes before them.
- `short-status`, `tall-status`, `capped-status`: the status takes both footer rows down to the last row, with no
  hint (B1728). `short-status` is two rows in a pane of 8 rows, under a status that the empty box cut to one row.
  `tall-status` is 22 rows in a pane of 40, under a status that the empty box showed on two rows. `capped-status` is
  the same 22 rows under a status that the empty box showed on three rows. Each `-empty` is the box before it.
- `late-arrow`: a pasted draft of 7 rows in a pane of 8 rows, before Codex drew the `↑`. `late-arrow-after`: with it.
- `command-permissions`: `/permissions` before Enter.
- `command-panel`, `command-permissions-panel`: after Enter, a panel takes the place of the composer.
  At 40 columns the `/status` panel draws a compact last row with no word after `esc` (B1683).
- `command-unknown-after`: after Enter on `/foo bar`, Codex puts the text back.
- `picture-text`, `picture-mention`, `picture-lines`, `picture-long`, `picture-wrap`: a draft with uploaded pictures
  and text, before Enter (B1675). With a picture attached Codex draws no hint row, so the status block is the last row.
  `picture-long` holds a pasted text of 1200 characters.
- `picture-status`: the same under a status line that wraps to a second row. `picture-warning`: with a warning, which has
  its own row under the status.
- `picture-word-wrap`: the same under a status line that wraps between two words, not at a `·`.
- `picture-empty`, `picture-status-empty`, `picture-word-wrap-empty`: the empty box before such a draft. Its status rows
  are the same, with the hint row under them.
- `picture-search`: Ctrl+R after the full draft with a picture. The search has its own row under the status.
- `picture-menu`: Left after `@sam ` in the full draft with a picture. The menu is open again.
- `inline-search`: Ctrl+R in a tab started with `--no-alt-screen`. Blank rows follow the real hint row there.
- `empty`, `wrapped-status-empty`: the empty box, which has its hint row. Sleep refuses the made-up model name, so
  these are not named `idle`.

The model name `probe-1` and a local endpoint that answers "OK" belong to the probe. The probe folders were replaced
with `/tmp/wsample00` and the thread ids with zeros (same width).
