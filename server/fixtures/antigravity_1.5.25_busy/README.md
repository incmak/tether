# Antigravity busy composer captures

The captures use Antigravity CLI 1.5.25 with `agy --sandbox` on a private tmux server at 120 and 50 columns.
They replace the folder with `/workspace/agyrun` and the account email with `user@example.com`.
Both replacements are padded to the original width.

- `busy_before_send` and `busy_narrow50` show an empty composer during generation.
- `busy_draft` shows a draft during generation.
- `queued`, `queued_multiline`, `queued_long`, and `queued_narrow50` show one queued prompt and an empty composer.
- `busy_paste_lines`, `busy_paste_lines_narrow50` and `busy_paste_chars` show a collapsed paste during generation:
  `[Pasted text #1 +20 lines]` (20 lines) and `[Pasted text #2 1489 chars]` (one 1489-character line). B1038.
- `busy_capped_draft` shows a tall paste that agy keeps as text: the composer starts with `↑ 4 more lines`. B1038.
- `queued_draft` shows a two-line draft under one queued prompt. `busy_after_clear` shows the empty composer after
  Tether cleared `busy_paste_lines` with C-e and C-u; the turn still works. B1038.
- agy 1.5.25 placeholder counts (B1038 probe): `+L lines` is `len(text.splitlines())`; `N chars` is `len(text)` in
  characters, newlines included. More than 10 lines gives the lines form; about 1000 characters or more gives the
  chars form, also for a text with a few lines.
