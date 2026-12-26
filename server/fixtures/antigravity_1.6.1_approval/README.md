# Antigravity 1.6.1 chooser and model picker captures

Captured on 19 Dec 2026 on a private tmux server (`capture-pane -p -e` without `-J`), in a trusted scratch folder.
The folder and the account email are replaced at the same width. The terminal file links (OSC 8) are removed.

agy 1.6.1 shows its models without the 4: Gemini Neon, Gemini Carbon and Gemini Hydrogen. Gemini Helium is new. The
choosers are otherwise as in 1.6.0. From 85 columns the last row of a chooser names the model, so Tether has to know
the name before it offers Approve. From 80 columns down the row does not show it.

- Choosers at 120 and 50 columns: `create`, `edit`, `access`, `command_four`, `command_short`, `mcp` and `url`, as in
  `antigravity_1.6.0_approval`. `command_four_85` is the narrowest width tried that shows the model.
- `models_120` and `models_50`: the `/model` picker.
- `idle_accept_edits_50`: at 50 columns agy drops the mode from the footer, as 1.5.28 did. Tether then cannot read
  the mode and refuses to switch it.

Checked live on 1.6.1 (O1): the real `/mobile/api/approval` handler (in process, private tmux) answered Yes and No on
each of the seven choosers at both widths.
