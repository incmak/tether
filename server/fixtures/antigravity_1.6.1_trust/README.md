# Antigravity CLI 1.6.1 folder-trust prompt (B1539)

Captured 2026-12-19 in a private tmux server (`private_tmux`), `agy --mode auto` in an existing linked worktree whose
main checkout is in agy's saved `trustedWorkspaces`.

- `trust_120`, `trust_50`, `trust_36`: the prompt at 120, 50 and 36 columns (`.txt` = `capture-pane -p`,
  `.ansi` = `capture-pane -p -e`). Since 1.6 a status row follows the footer.
- `trust_*_joined.ansi`: the same screens with `capture-pane -p -e -J`, the way the tab close reads agy. `-J` keeps
  trailing spaces, so at 120 columns the second option reads `No, exit` and 7 spaces.
- With `--settings '{"trustedWorkspaces":["<worktree>"]}'` the same start shows no prompt, and agy changes neither its
  settings file nor its project files. No key was pressed.

The start of the folder path is replaced with one of the same length, so the rows wrap as captured.
