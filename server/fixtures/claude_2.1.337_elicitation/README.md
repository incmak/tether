# Claude Code 2.1.337: MCP elicitation screens

Captured 2026-12-05 (B670) from a throwaway Claude Code 2.1.337 session (`--setting-sources project --model haiku`) in a 120x40 pane on a private tmux server. A probe MCP server sent `elicitation/create` from a tool call. Home paths are replaced with a neutral home folder. Each screen has a plain `.txt` capture and a styled `.ansi` capture (`capture-pane -e`).

| File | What it shows |
|---|---|
| `form_first` | Form elicitation as it first shows (the Elicitation hook exited with no output). Header "MCP server “probe” requests your input", the message, one row per field (`Name*` required, an enum, a boolean), then `Accept    Decline`. Footer: `Esc to cancel · ↑/↓ to navigate · Backspace to unset`. |
| `form_field_focused` | Same form after Tab: the focus moved to the enum row, which shows `▸ not set` and the footer adds `→ to expand`. |
| `form_after_esc` | After Esc on the form: the MCP server got `cancel`; the turn went on. |
| `url_first` | URL elicitation: "MCP server “probe” wants to open a URL", the message, the URL, `❯ Accept    Decline`, footer `Esc to cancel · ←/→ to switch`. |
| `hook_waiting_form` | While a blocking Elicitation hook waits, the form does NOT show: only the spinner line `(running Elicitation hook · 2s)`. |
| `hook_waiting_url` | The same for a URL elicitation. |

Probe method, hook payloads and the full findings: work notes `b670-hook-card/probe-elicitation/FINDINGS.md`.
