# Codex drafts with emoji of several code points in tmux 3.4 (B1677)

Each file is one real send, recorded with Codex 0.177.3 or 0.180.0 at 120 or 60 columns (2026-12-24):

- `message`: the text that Tether sent. `pasted`: the text that reached the box. They differ in `letter` and `space`.
- `empty`: the pane before the paste.
- `start`: the pane's rows, with colors, where the copy of Codex's output starts. `shown`: 1 if the cursor was visible.
- `output`: what Codex wrote after that.
- `capture`: tmux's last capture before Enter (or before the refusal). `cursor`: its column and row
  in that capture.

In `filled` the pane has its own background, so Codex fills the box instead of ruling it (B1681).
The session folder is replaced with `/tmp/wsample00`.
