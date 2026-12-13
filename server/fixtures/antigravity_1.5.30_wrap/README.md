# Antigravity CLI 1.5.30: how the composer wraps a typed draft

Captured on 2026-12-13 in a private tmux at 50 and 120 columns. Tether typed each text with `send-keys -l` and no
Enter, then captured the plain screen. Each block is one `TEXT 'typed text' box=(start, end)` line, then the composer
frame between its rule rows, each row between `|` marks (trailing spaces cut by tmux).

What the captures show (B1415, `agy_draft_is`):

- agy word-wraps into width - 3 columns (47 at 50, 117 at 120).
- Spaces that still fit on a wrapped row are dropped (two spaces after 44 x at 50). Spaces past the width start
  the next row (` yy zz` after 46 or 47 x at 50).
- A word that would reach the last usable column moves down (112 x, a space and `yyyy` at 120).
- Only a word longer than a row breaks inside a word, on a full row.
- Double spaces inside a row stay.
