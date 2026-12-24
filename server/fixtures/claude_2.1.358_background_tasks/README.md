# Claude Code 2.1.358 captures: the "N background tasks" label (B1707)

Captured from Claude Code 2.1.358 (`claude --model haiku`) on a private tmux server (`capture-pane -p -e`), with the
pane resized to the width in each name. Claude shows this label when tasks of different kinds run.

- `idle_*`, `spinner_*`: a background shell and a background agent. Without and with a running main turn.
- `monitor_agent_120`: a monitor and an agent. `two_agents_120`: a shell and two agents.
- `reply_120`: Claude writes reply text, so no spinner shows.

As the last part, Claude cuts the label with no "…" and can drop whole words (`2 background task`, `2 background`, `2`).
The agent's own view with the same label is in `../claude_2.1.358_stop_focus/view_pill_*`.
