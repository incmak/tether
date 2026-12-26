# Claude Code 2.1.358: "Teach auto mode about your environment?"

Real captures (`tmux capture-pane -e`, 24 Dec 2026) from a private tmux server with a throwaway home folder and a local
fake API. The folder path was replaced with `/srv/tmp`.

| File | Screen |
|---|---|
| `fullscreen-120.ansi` | Fullscreen mode: the card, then the input box and its status row |
| `fullscreen-second-47.ansi` | The same at 47 columns, after Down: the cursor is on "Not now" |
| `named-120.ansi` | A session name in the top rule of the input box |
| `named-inline-47.ansi` | Normal mode with a session name: the card is below the input box |
| `draft-120.ansi` | "half a draft" was typed before the card opened. It stays in the box |
| `narrow-30.ansi` | The title and the key hint wrap. Tether must not answer this one |
| `answered-120.ansi` | After "Not now": the card is gone and the box is empty |

What Claude does while the card shows: it drops a paste, ignores Shift+Tab, moves the cursor on Up and Down, and Enter
answers. "Yes" opens the `/auto-mode-setup` dialog. "Not now" and Esc save `autoModeEnvSetup.dismissedAt`, and "Don't
show again" saves `autoModeEnvSetup.dismissed`.

To get the card again: a `.claude.json` with `numStartups` of 5 or more, `autoModeEnvSetup.denials` of 5,
`hasSeenAutoModeEntryWarning`, and `envOnboarding: true` in the cached `tengu_auto_mode_config` flag. Then finish one
turn with `--permission-mode auto`.
