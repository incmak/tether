# Claude Code 2.1.353 screens (O1, B1556)

Captured on 19 Dec 2026 from Claude Code 2.1.353 in a private tmux server with a throwaway HOME and no account or model.
Widths: 120 and 47 columns. Each frame is kept as `.ansi` (styled) and `.txt` (plain; OSC 8 links removed). `/srv/user`
and `/srv/tmp` replace the real folders and `screens-abcdefgh` the random suffix, all the same length, so every wrap is
the one Claude drew.

2.1.353 redrew the folder-trust card. The title names what Yes trusts, the path and one warning follow it.

- `canary_permission_*`: the Bash permission card the screen canary opens. Same as 2.1.352.
- `trust_*`: a folder inside a repository that also holds HOME ("Trust this repository and your home folder?").
- `trust_folder_*`: a plain folder. A repository's own top folder draws the same card.
- `trust_repository_*`: a subfolder of a repository ("Trust this repository?"; the path is the repository).
- `trust_home_*`: the home folder; Yes lasts for one session.
- `trust_long_folder_*`, `trust_long_repository_*`, `trust_spaces_*`: paths that wrap at 47 columns. Claude then draws
  "│ " before each path row and breaks at a space or in the middle of a name.
- `trust_home_repository_*`, `trust_home_repository_long_*`: the repository also holds the home folder. At 47 columns
  "Opened from" stands alone on its row when the path after it does not fit.
