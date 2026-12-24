# Antigravity 1.6.3 drafts and queue rows

Captured on 24 Dec 2026 on a private tmux server (`capture-pane -p -e -J`), in a trusted scratch folder (B1226).
Folders are replaced at the same width. File names end with the pane size, `WIDTHxHEIGHT`.

- `short`, `long900`, `long3000`, `lines14`, `lines16`, `capped`, `file2`, `emoji`, `cjk`, `busy2`, `busy3`, `busy4`:
  the last screen before Enter. `test_agy_prompt_draft.py` holds the message of each one.
  A paste of 16 lines, or of about 1000 characters, folds into one `[Pasted text ...]` row.
  The composer shows at most 20 rows and fewer in a short pane, under `↑ N more lines`.
- `foreign1` to `foreign3`: the same, but `Z`, ` @` or `!` was typed after Tether's paste. ` @` opens the file list.
- `queue2_*`, `queue3_*`: three and four queued messages. Below 40 columns agy leaves out
  ` (alt+m to send immediately)` on the last queued row.
- `pasted_rows.json`: random pastes with CJK, emoji, long words and many spaces: the pasted text, the pane width
  and the composer rows as tmux captured them, without agy's 2-column prompt.
