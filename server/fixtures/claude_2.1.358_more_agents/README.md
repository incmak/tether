# Claude Code 2.1.358 captures: more agents than the list shows (B1727)

Captured from Claude Code 2.1.358 (`claude --model haiku`) on a private tmux server (`capture-pane -p -e`) with 7
background agents. The number in each name is the pane width.

- `idle_*`: the input box has the keys. "↓ 2 more" is under the 5 listed agents.
- `focus_*`: the agent list has the keys, so no mode row shows. A scrolled list has "↑ N more" right of "main".
- `waiting_*` (B1730): 7 agents that each wait on a background shell, with a custom status line above the footer.
  `first`, `middle` and `last` are the selected row: agent 1, agent 6 (scrolled once) and agent 7.
- `tasks_*` (B1730): the /tasks list and one detail view with 7 running agents. At 60 columns the list has no arrow hint.
