# Claude Code 2.1.348 screens (O1)

Captured on 16 Dec 2026 from Claude Code 2.1.348 by `claude_screen_canary.check` (private tmux server, throwaway HOME,
local fake API; no account or model). Widths: 120 and 47 columns. Each frame is kept as `.ansi` (styled) and `.txt`
(plain; OSC 8 links removed). `/srv/user` replaces the home folder and `screens-abcdefgh` the random folder suffix, both
the same length, so every wrap is the one Claude drew.

The cards match 2.1.347 line for line; only the version in the banner changed.

- `canary_permission_*`: the Bash permission card the screen canary opens (`mkdir -p canary-out && true`). At 120
  columns the long path pushes "from this project" onto its own row.
- `trust_*`: the folder-trust card at first start in a folder inside a repository.

Do not use the canary's own saved captures (`~/.cache/mobile-tmux/claude-canary/*/screen-*.ansi`) as fixtures: they
shorten the folder to `~/work`, which changes the wrap, and Tether then rightly refuses the card.
