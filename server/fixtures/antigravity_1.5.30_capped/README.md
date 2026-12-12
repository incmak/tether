# Antigravity capped composer captures (B1040)

The captures use Antigravity CLI 1.5.30 with `agy --sandbox` on a private tmux server, 40 rows high, at 120 and 50
columns. They replace the folder with `/workspace/agyrun` and the account email (with its plan label) with
`user@example.com`. Both replacements are padded to the original width. Each capture waited until two captures 1 s
apart were the same.

agy shows at most 20 composer rows. When the draft has more, it replaces the first or last visible row with a row in
SGR 90 (gray) that counts the hidden rows. It writes "lines" also for one row: `↑ 1 more lines`.

- `short` shows a draft that fits. It is complete.
- `cap_top` shows the end of a long draft: the first row is `> ↑ N more lines`.
- `cap_bottom` shows the start of a long draft after Ctrl+Home: the last row is `  ↓ N more lines`.
- `cap_both` shows the middle after Down presses: `> ↑ 1 more lines` first and `  ↓ N more lines` last.

The draft readers must not read a count row as draft text, and must mark these drafts incomplete.
