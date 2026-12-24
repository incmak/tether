# Claude Code 2.1.358 captures: a footer control has the keys while a turn runs

Captured from Claude Code 2.1.358 (`claude --model haiku`) on a private tmux server (`capture-pane -p -e`) at 120x40,
60x40 and 48x40 (B1700). Workspace paths are replaced with `/workspace/probe-repo` and OSC 8 terminal links are stripped.

A foreground command runs and the spinner shows in every frame except `pill_interrupted_120`. Escape only leaves the control:
- `pill_*`: Down moved the focus to the tasks pill. Claude draws the pill in reverse video.
- `draft_pill_*`: the same with a typed draft. The draft hides `enter to view tasks`, so only the reverse video shows it.
- `main_row_*`, `agent_row_*`: a row of the agent bar is selected.
- `agent_view_*`: Enter opened the agent; its row is still selected. After one Escape, the next stops this agent.

`view_*` (B1704): a background agent's own chat, on the way back to the main chat. The spinner there is the agent's.
Escape stops the agent when its input box has the keys, so Stop uses Down or Up, then Enter:
- `view_box_*`: the agent's input box has the keys ("esc to stop"). `view_main_*`: Down selected the hollow `main` row.
- `view_back_*`: Enter showed the main chat, with `main` still selected. The agent runs on.
- `view_two_*`: two agents, the second one open. Each Up moves one row (`2`, `1`, `main`), then Enter (`back`).
- `view_draft_*`: a draft typed in the agent's chat moves to the main chat's input box.
- `view_pill_*`: a background shell also runs, so the first Down focuses the tasks pill and the second one `main`.
- `view_idle_back_120`: the main chat after Enter when only the agent works. No spinner.

`pill_left_*`, `draft_left_*`, `row_left_*`: after one Escape. The turn still runs and the input box has the keys.
`pill_interrupted_120`: after the second Escape. The turn ended.
