# Claude Code 2.1.358 trust card in a linked worktree (B1566)

Captured on 26 Dec 2026 in a private tmux server with a throwaway HOME and no account or model. 120 and 60 columns,
`.ansi` (styled) and `.txt` (plain). The repository is `/var/tmp/b1566-nz3x8ji2/repo`, its linked worktree
`/var/tmp/b1566-nz3x8ji2/wt`.

From a linked worktree outside the repository the card names the main repository, then "Opened from" and the pane's
folder. Seen in the same run: a plain folder, a submodule, the home folder and a symlinked folder show the pane's
resolved folder; a subfolder or a worktree inside the repository shows the repository alone.

- `worktree_*`: started in `wt/sub`.
- `worktree_long_*`: a long folder name with spaces, so both paths carry "│ " and the second one wraps.
