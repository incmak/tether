# Claude Code 2.1.358 screens (O1)

Captured on 24 Dec 2026 from Claude Code 2.1.358 in a private tmux server with a throwaway HOME, a local fake API and no
account or model. Widths: 120 and 47 columns. Each frame is kept as `.ansi` (styled) and `.txt` (plain; OSC 8 links
removed). `/srv/tmp` replaces the real folder and `screens-abcdefgh` the random name, both the same length, so every wrap
is the one Claude drew.

The cards match 2.1.357; only the version changed, and the blinking dot is off in `canary_permission_47`.

- `canary_permission_*`: the Bash permission card the screen canary opens.
- `trust_*`: a folder inside a repository that also holds HOME ("Trust this repository and your home folder?").
- `trust_folder_*`, `trust_repository_*`, `trust_home_*`: a plain folder, a subfolder of a repository, the home folder.
- `trust_long_folder_*`, `trust_spaces_*`: paths that wrap at 47 columns.
