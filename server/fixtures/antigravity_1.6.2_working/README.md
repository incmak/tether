# Antigravity 1.6.2 working screens (B1591)

Captured on 22 Dec 2026 on a private tmux server (`capture-pane -p -e`), in a trusted scratch folder. The folder and the
account email are replaced at the same width. The terminal file links (OSC 8) are removed.

agy 1.6.2 draws one space after the spinner (`⣯ Generating...`). 1.6.1 drew two.

Each screen at 120 and 50 columns:

- `generating`, `thought`, `tool`: a turn that starts, thinks (the row shows the thought) and runs a command.
- `queue`: a turn with a queued message. `task`: a turn with a background task below the composer.
- `steps`: a turn with an `update_steps` checklist. `tip`: a tip between the spinner and the composer.
- `stopped`: after Tether's Stop. `task_idle`: the turn ended and the background task still runs.
