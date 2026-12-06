# Antigravity CLI 1.5.25 full-screen panels (B811)

Captured 2026-12-07 by the B811 probe in a private tmux server (`private_tmux`), `agy` in a new trusted git folder,
then `/help` or `/usage` and Enter. `.txt` = `capture-pane -p`, `.ansi` = `capture-pane -p -e`. Widths 120 and 49.

In 1.5.25 the panel draws below the framed composer (rule, `>`, rule), then its footer, then the model status row.
- `/help`: header `Antigravity CLI   general    commands    shortcuts   (←/→ or tab to cycle)` at 120 columns,
  ` general    commands    shortcuts` at 49. Footer `Keyboard: ↑/↓ Navigate  ←/→ Switch View  esc Close`
  (two rows at 49).
- `/usage`: header `└ Models & Quota`. Footer `↑/↓ Scroll · pgup/pgdown Page · ctrl+end Bottom · ctrl+home Top · esc Close`
  (two rows at 49).
Escape closed each panel and brought the composer back.
The probe folder path is written as `/workspace/probe` and the account e-mail as `user@example.com`.
