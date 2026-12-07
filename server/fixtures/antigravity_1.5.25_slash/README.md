# Antigravity slash command captures (B878)

The captures use Antigravity CLI 1.5.25 with `agy --sandbox` on a private tmux server at 120 and 50 columns.
They replace the folder with `/workspace/agyrun` and the account email with `user@example.com`.
Both replacements are padded to the original width. Menu rows for installed skills are replaced with
`/example-skill-N` and `An installed skill.`, cut or padded to the original width.

- `args_settled_w50` shows `/rename b878 probe name` in the composer with no menu.
- `carbon_help_settled_w120` and `carbon_help_settled_w50` show `/help` with `/help` highlighted on a Vertex AI test tab
  (B1145). The footer shows `Gemini 4 Carbon · medium`. The header lines with the service account, the project and
  the folder are replaced, and the shell command lines read `$ agy`.
- `cs_settled_w120` shows `/cs` with `/codesearch (cs)` highlighted.
- `exitalias_settled_w120` shows `/quit` with `/exit (quit)` highlighted.
- `goal_settled_w50` shows a long `/goal` command whose 70-letter word agy breaks on a full row. Tether refuses it.
- `goal_settled_w120` shows the same command wrapped at a space. A pasted newline there draws the same rows, so Tether refuses it.
- `help_after_enter_w120` shows the help panel, which hides the composer.
- `help_settled_w120` shows `/help` with `/help` highlighted at 120 columns.
- `help_settled_w50` shows `/help` with `/help` highlighted at 50 columns.
- `modelarg_settled_w120` shows `/model gemini` with a list of models under the composer. Enter picks a model.
- `model_settled_w120` shows `/model` with `/model` highlighted.
- `modelsp_settled_w120` shows the model picker that opens after `/model` and a space.
- `multi_settled_w120` shows a two-line `/goal` command with no menu.
- `new_settled_w120` shows `/new` with `/clear (new)` highlighted.
- `partial_settled_w120` shows `/mo` with `/model` highlighted at 120 columns.
- `partial_settled_w50` shows `/mo` with `/model` highlighted at 50 columns.
