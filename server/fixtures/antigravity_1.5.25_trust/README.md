# Antigravity CLI 1.5.25 folder-trust prompt (B811)

Captured 2026-12-07 by the B811 probe in a private tmux server (`private_tmux`), plain `agy` in a new git folder.

- `trust_120`, `trust_50`, `trust_36`: the trust prompt at 120, 50 and 36 columns (`.txt` = `capture-pane -p`,
  `.ansi` = `capture-pane -p -e`).
- `after_yes_120.txt`: the same pane 6 s after Enter on "Yes, I trust this folder". It shows the real start-up banner.

Observed on the live probe: Escape on the trust prompt ends agy (the pane closes), the same as "No, exit".
agy saves the answer in its own settings file under `trustedWorkspaces`.
The probe folder path is written as `/workspace/probe` and the account e-mail as `user@example.com`.
