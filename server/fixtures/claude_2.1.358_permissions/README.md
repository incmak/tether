# Claude Code 2.1.358: /permissions

Real captures (`tmux capture-pane -e`, 24 Dec 2026) from a private tmux server with a throwaway home folder, a local fake
API and example rules. One extra folder name was shortened. The number in each name is the pane width.

| File | Screen |
|---|---|
| `recently-blocked-*.ansi` | The empty Recently blocked tab |
| `auto-mode-*.ansi` | Auto mode with a custom rule, which wraps at 60 columns |
| `workspace-*.ansi` | Workspace with one extra folder |
| `ask-120.ansi` | Ask with the cursor in the list |
| `allow-scrolled-60.ansi` | A long Allow list, scrolled |
| `allow-search-60.ansi` | Allow after `/`: the search box has the focus |

Not captured: a Recently blocked list with entries. Claude checks those commands on its server, so the fake API cannot
make one. The tests build that screen from the dialog's own source text in 2.1.337.
