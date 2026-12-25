# Antigravity 1.6.4 model picker with the Orchestrator row

Captured on 25 Dec 2026 on a private tmux server (`capture-pane -p -e`), in a trusted scratch folder. The folder and
the account email are replaced at the same width. The number at the end of a file name is the pane width.

With the cursor on Orchestrator, agy draws a `Planner` row and an `Executor` row instead of the effort slider, and the
hint says `←/→ Planner  tab Next Field`. Up and Down still move between models.

- `orch_open_*`: the picker as it opens with Orchestrator current.
- `orch_up1_*`, `orch_down1_*`: the cursor one row above and one below, with Orchestrator current.
- `plain_on_orch_*`: the cursor on Orchestrator, with another model current.
- `receipt_*`: agy's answer after Enter on Orchestrator, with the Gemini Neon or Gemini Carbon planner.
- `plain_open_40`: the picker as it opens with Gemini Neon current. `orch_*_40` have a status line with no left padding.
