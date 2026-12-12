# Codex 0.177.3 trust prompt

Codex shows the "Folder access" card before it starts a session. Tether verifies the whole card and binds the
folder path into the menu question (B1170, `choice_state.codex_trust_menu`). The pane has no Codex title yet,
so only this card may be answered on a pane with no session (`terminal_input.menu_choose`).

- `trust-120.ansi`, `trust-60.ansi`: a throwaway tab in a new git folder (B1323). The hint row reads
  `enter continue · esc back · ^c quit`. The folder path was replaced with a synthetic `~` path
  (`~/.sample/codex-canary-probe/x9999-trust-git`), padded with spaces to the same width.
- `live-wrapped-60.ansi`: a private tmux at 60 columns (B1170). The folder path wraps over two rows.
- `subdir-120.ansi`, `subdir-60.ansi`: Codex started in a subfolder of a git folder (B1170). The yellow note says
  that trust applies to the repository root, and the root path follows it. At 60 columns the note and both paths wrap.

In the B1170 captures the home folder was replaced with `~/.sample` and the Tether state folder with `.cfgdir`,
both with the same length, so every row keeps its width.
