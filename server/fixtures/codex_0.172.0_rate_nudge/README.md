# Codex 0.172.0 rate-limit model nudge

The "Approaching rate limits" dialog, captured on 2026-12-08 for B1214. Codex shows it after a turn when the weekly
limit is low. Its options are "Switch to gpt-6-luna", "Keep current model" and "Keep current model (never show
again)". The hints row is `enter select · esc back`.

- `nudge_120.ansi`: a 120x40 reviewer tab that sat on the dialog after "Ready.".
- `nudge_59.ansi`: the same dialog in a 59-column pane. The option details are gone.
- `nudge_47.ansi`: the same dialog in a 47-column pane. The question wraps onto two rows.

Private paths and IDs in the chat above the dialog are replaced with same-length placeholder text.
Tether starts agent tabs with `-c notice.hide_rate_limit_model_nudge=true`, so they do not show this dialog.
Close picks only "Keep current model" (option 2), never option 3, which would change the user's Codex config.
