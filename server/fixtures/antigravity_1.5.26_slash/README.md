# Antigravity 1.5.26 slash command captures (B878)

The captures use Antigravity CLI 1.5.26 on a Tether Antigravity test tab on Vertex AI (Gemini 4 Carbon), at 120 and
50 columns. Each shows the screen 0.4 s after a bracketed paste, before any Enter.
The shell lines above agy's header read `$ agy`. The service account, the project and the folder are replaced and
padded to the original width.

The composer, the slash menu and the footer have the same layout as in 1.5.25.

- `args_settled_w120` and `args_settled_w50` show `/rename b878 probe name` with no menu. The footer shows only the
  status `Gemini 4 Carbon · medium`.
- `lead1_settled_w120`, `lead1_settled_w50`, `lead2_settled_w120` and `lead2_settled_w50` show the same command after
  one or two spaces. agy opens no menu. Tether refuses such a command before the paste.
- `help_settled_w50` shows `/help` with `/help` highlighted. The footer shows the hint and the status.
- `partial_settled_w50` shows `/mo` with `/model` highlighted.
