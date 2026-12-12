# Codex 0.170.0 composer with a pasted review pointer (B1180)

Captured 2026-12-07 from a real `codex-cli 0.170.0` binary in a private tmux server, before Enter.
`live_120.ansi` has the same text and wrap as the refused live review request 9c0410c5 on a Codex 0.170.0
reviewer pane at 120x40 (the home folder replaced by `/srv/user`, same length). The row break falls after `prompt-`.
`messages.json` gives each pasted message, the composer width (pane width - 3) and the rows on screen.
Each screen equals `codex_wrap.rows(message, width)`.
