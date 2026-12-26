# Antigravity CLI 1.6.2 folder-trust prompt

Captured on 22 Dec 2026 on a private tmux server, `agy --mode auto` in a new temporary folder. No key was pressed.

- `trust_120`, `trust_50`, `trust_36`: the prompt at 120, 50 and 36 columns (`.txt` = `capture-pane -p`,
  `.ansi` = `capture-pane -p -e`). `trust_*_joined.ansi` adds `-J`, the way the tab close reads agy.
- The status row below the key hint no longer starts with the mode (`auto · ` in 1.6.1), and it is absent at 50 columns.

The folder path is replaced with one of the same length.
