# Claude Code 2.1.337 screens for screen-card keys (B695)

Captured 2026-12-05 in a private tmux server (`tmux -S <scratch>/sock`), Claude Code 2.1.337,
`claude --model claude-haiku-5-5`, in a scratch git repository with one file `sample.txt`.

Each screen has two files from the same settled screen:

- `NAME.ansi`: `tmux capture-pane -p -e` (styled).
- `NAME.txt`: `tmux capture-pane -p` (plain).

After SGR codes and OSC 8 links are removed from the `.ansi` file, it is equal to the `.txt` file
(trailing spaces aside) for every screen.

All panes are 40 rows. The width is 120 columns unless the name ends in `-60`.

## Sanitizing

Replacements keep the same length, so column widths do not change:

- The scratch folder `/tmp/<random>/work` is `/workspace/probe-00/work` (also in OSC 8 `file://` links).
- In the `/permissions` Allow list (the user's global allow rules): the Linux home folder prefix is
  `/srv/user/`, the macOS home folder prefix is `/opt/users/`, and a private project name is `otherapp`.

`plan-approval` shows `~/.claude/plans/<name>.md`. It holds no user name.

## Session notes

- This install starts in `⏵⏵ auto mode on (shift+tab to cycle)`. The ask-each-time mode is labelled
  `⏸ manual mode on`. The Shift+Tab cycle is: manual → `⏵⏵ accept edits on (shift+tab to cycle)` →
  `⏸ plan mode on (shift+tab to cycle)` → `⏵⏵ auto mode on (shift+tab to cycle)` → manual.
  All tool approval screens were captured in manual mode; `plan-approval` was captured in plan mode.
- The text after the mode label varies. Seen live: `⏵⏵ auto mode on (shift+tab to cycle) · ← for agents`,
  `⏸ manual mode on · ← for agents`, `⏸ manual mode on`, and `⏸ manual mode on · esc to interrupt`.
  The `· ← for agents` forms are in no fixture.
- Row numbers below are 1-based line numbers of the `.txt` file.
- After each dialog the screen was left with Escape. The transcript shows the result:
  Bash `Did not run 1 call` / `⎿  Interrupted · What should Claude do instead?`,
  Edit `⎿  Rejected update to sample.txt`, plan `⎿  Rejected Claude's plan:`, `/model` `⎿  Kept model as Haiku 5.5`.
- The bottom status line (`Haiku 5.5 | ctx … | 7d …% | work | master`) is the user's custom status line.
- Screens after the first prompt show earlier turns in the scrollback above the dialog.

## Files

### trust (`trust.*`, 120x40)

Folder trust dialog at start.

- Title: ` Accessing workspace:`
- Options (no numbers): `❯ No, exit` (row 14, cursor), `  Yes, I trust this folder` (row 15).
- Hint (row 17): ` Enter to confirm · Esc to cancel`
- The cursor starts on `No, exit`. Down once, then Enter, accepted the folder.

### idle (`idle.*`, `idle-after.*`, 120x40)

- `idle`: just after start, empty conversation. The input row shows the dim placeholder
  `❯ Try "how does <filepath> work?"`. Footer: `  ⏸ manual mode on`.
  The row above the input shows `Advisor Tool (experimental) is on and may use more tokens · /advisor`.
- `idle-after`: after the `working` turn ended. Input row `❯ ` (empty). Footer: `  ⏸ manual mode on`.
  The last transcript row is `✻ Cogitated for 12s · done 7:14 PM`.

### working (`working.*`, 120x40)

Bash `touch probe-2 && sleep 8`, approved with Enter on `❯ 1. Yes`, captured 2.5 s later.

- Spinner row 32: `✽ Nucleating… (5s · ↓ 96 tokens)`
- Footer row 40: `  ⏸ manual mode on · esc to interrupt`
- The spinner animates, so this screen never settles. The two files were taken one command apart;
  after style removal they are equal, so they show the same frame.
- `sleep 8` alone ran with no dialog (Claude Code allows it without asking), so `touch probe-2 &&` was added.

### approval-bash (`approval-bash-120.*`, `approval-bash-60.*`, `approval-bash-down.*`)

Bash `touch probe-1`. Header ` Bash command`, description ` Create empty file probe-1 in working directory`,
command ` touch probe-1` between `╌` rules. Question ` Do you want to proceed?`.

`approval-bash-120` (120x40), cursor on row 35:

```
 ❯ 1. Yes
   2. Yes, and always allow access to /workspace/probe-00/work from this project
   3. Yes, and switch to auto mode · auto mode handles these prompts for you
   4. No

 Esc to cancel · Tab to amend · ctrl+x r to report unwanted prompt
```

`approval-bash-60` (60x40), same dialog after `resize-window -x 60`. Options 2 and 3 wrap; cursor on row 33:

```
 ❯ 1. Yes
   2. Yes, and always allow access to
      /workspace/probe-00/work from this project
   3. Yes, and switch to auto mode · auto mode handles
      these prompts for you
   4. No

 Esc to cancel · Tab to amend
```

The 60-column hint drops `ctrl+x r to report unwanted prompt`.

`approval-bash-down` (120x40), after Down once. Cursor on row 36 (`❯ 2. Yes, and always allow access to …`).
The hint drops `Tab to amend`:

```
 Esc to cancel · ctrl+x r to report unwanted prompt
```

Escape then rejected the command (`⎿  Interrupted · What should Claude do instead?`).

### approval-bash-rule (`approval-bash-rule.*`, 120x40)

Bash `npm --version`. Description ` Print npm version`. Question ` Do you want to proceed?`. Cursor on row 35:

```
 ❯ 1. Yes
   2. Yes, and don’t ask again for: npm *
   3. Yes, and switch to auto mode · auto mode handles these prompts for you
   4. No

 Esc to cancel · Tab to amend · ctrl+x r to report unwanted prompt
```

Option 2 uses a typographic apostrophe (`don’t`, U+2019).

### approval-write (`approval-write.*`, 120x40)

Write `notes.txt` with one line. Header ` Create file`, file ` notes.txt`, body `  1 first note`.
Question ` Do you want to create notes.txt?`. Cursor on row 36:

```
 ❯ 1. Yes
   2. Yes, and switch to accept edits (auto-approve file edits and common file commands) for this session (shift+tab)
   3. No

 Esc to cancel · Tab to amend · ctrl+x r to report unwanted prompt
```

### approval-edit (`approval-edit.*`, 120x40)

Edit `sample.txt` (`quick` to `slow`). Header ` Edit file`, file ` sample.txt`, diff rows
` 1  hello world`, ` 2 -the quick brown fox`, ` 2 +the slow brown fox`.
Question ` Do you want to make this edit to sample.txt?`. Cursor on row 36. Options and hint are the same as
`approval-write`.

The first Edit prompt got a text reply that asked for confirmation (it is in the scrollback, with numbered
lines `1. Confirm tool use …` and `2. Give the path …`). A parser must not read those transcript rows as options.

### approval-read-outside (`approval-read-outside.*`, 120x40)

Read `/etc/hostname`. A dialog appeared. Header ` Read file`, body ` Read(/etc/hostname)`.
Question ` Do you want to proceed?`. Cursor on row 36:

```
 ❯ 1. Yes
   2. Yes, allow reading from /etc during this session
   3. No

 Esc to cancel · Tab to amend · ctrl+x r to report unwanted prompt
```

Escape rejected it; the file content was never read.
Rows 2 and 3 hold the numbered transcript lines from the earlier text reply (`1. Confirm tool use …`).

### plan-approval (`plan-approval.*`, 120x40)

Plan mode, plan to add `# sample` to `sample.txt`. Title `   Ready to code?`, then `   Here is Claude's plan:`
and the plan between `╌` rules. Question `   Would you like to proceed?`. Cursor on row 35:

```
   ❯ 1. Yes, and use auto mode
     2. Yes, manually approve edits
     3. Tell Claude what to change
        shift+tab to approve with this feedback

   ctrl+g to edit in Vim · ~/.claude/plans/cached-seeking-swan-of-00000000-0000-0000-0000-000000000000.md
```

This dialog is indented 2 columns more than the tool dialogs. There is no `Esc to cancel` hint; Escape
still closed it (`⎿  Rejected Claude's plan:`). Option 3 has a second hint row under it.

### permissions (`permissions-*.*`)

`/permissions` + Enter. Tab row:
`  Permissions  Recently blocked   Allow   Ask   Deny   Auto mode   Workspace`
(at 60 columns it wraps after `Deny`; `Auto mode   Workspace` is on the next row).

The plain text does not show the active tab. In the `.ansi` file the active tab has one of two styles:

- `ESC[1mESC[38;5;16mESC[48;5;153m Allow ESC[0m` (bold, black on blue): when the list has no focus.
- `ESC[1;7m Allow ESC[0m` (bold, reverse): when the list has focus.

The list cursor `❯` is grey `ESC[38;5;246m` when the list has no focus, and blue `ESC[38;5;153m`
(row text blue too) when it has focus.

| File | Size | Active tab | Cursor row | Hint line |
|---|---|---|---|---|
| `permissions-open-120` | 120x40 | Allow (bold, blue bg) | `  ❯ Add a new rule…` (grey ❯) | `  ↓ to navigate · ←/→ to switch · / to search · Esc to close` |
| `permissions-open-60` | 60x40 | Allow (bold, blue bg) | `  ❯ Add a new rule…` (grey ❯) | `  ←/→ to switch · / to search · Esc to close` |
| `permissions-down` | 120x40 | Allow (bold reverse) | `  ❯ Add a new rule…` (blue ❯) | `  ↑/↓ to navigate · ←/→ to switch · / to search · Enter to select · Esc to close` |
| `permissions-down2` | 120x40 | Allow (bold reverse) | `  ❯ Bash(/usr/bin/python3 /srv/user/apps/tether/server/agent_tab_cli.py start *)` | `  ↑/↓ to navigate · ←/→ to switch · / to search · Enter to select · Esc to close` |
| `permissions-right` | 120x40 | Ask (bold reverse) | `  ❯ Add a new rule…` (blue ❯) | `  ←/→ to switch · / to search · Enter to select · Esc to close` |
| `permissions-recently-blocked` | 120x40 | Recently blocked (bold, blue bg) | none | `  ←/→ to switch · Esc to close` |
| `permissions-workspace` | 120x40 | Workspace (bold, blue bg) | `  ❯ Add directory…` (grey ❯) | `  ↓ to navigate · ←/→ to switch · Esc to close` |

Tab body text:

- Allow: `  Claude Code won't ask before using allowed tools.`, then `  ⌕ type to search`, then the list
  (`Add a new rule…` and 4 allow rules from the user's settings).
- Ask: `  Claude Code will always ask for confirmation before using these tools.`, `  ⌕ type to search`,
  `  ❯ Add a new rule…`.
- Recently blocked: `  No recent blocks. Commands auto mode blocks will appear here.` (no list, no search row).
- Workspace: `  Claude Code can read files in the workspace, and make edits when auto-accept edits is on.`,
  `  Started in:  /workspace/probe-00/work`, `  ❯ Add directory…`.

Key behavior seen:

- `permissions-open-60` is the open dialog after `resize-window -x 60`, not a fresh open. The dialog was then
  resized back to 120 before `permissions-down`.
- The dialog opens on the Allow tab with the list unfocused.
- The first Down does not move `❯`. It gives the list focus: `❯` turns blue, the active tab turns bold reverse,
  and the hint gains `↑/↓` and `Enter to select`. `permissions-down2` is a second Down: `❯` moves to row 2.
- `permissions-right` was captured after two Downs then Right (from `permissions-down2`). Right from Allow
  went to Ask, and the list cursor went back to `Add a new rule…`. Left from Ask went to Allow, then Recently blocked, then wrapped to Workspace
  (`Permissions` is a title, not a tab). `permissions-recently-blocked`
  was captured after Right from Workspace wrapped back to Recently blocked.

### side-done (`side-done.*`, 120x40)

`/btw what is 2+2` + Enter. The overlay shows `  /btw what is 2+2`, then `    4`.
Hint: `  c to copy · f to fork · Esc to close`. No cursor row.

### model-picker (`model-picker.*`, 120x40)

`/model` + Enter. Title `  Select model`, line `  Your pick is the default for new sessions. For other models, use --model.`

```
    1.  Default (recommended)  Opus 5.5 · Best for everyday, complex tasks
    2.  Opus 5.5               For complex work and everyday tasks
    3.  Fable 5.2              For your toughest challenges
    4.  Sonnet 5.5             Most efficient for simpler tasks
  ❯ 5.  Haiku 5.5 ✔            Fastest for quick answers
    ▸   More models

  ◐ Medium effort (default) ←/→ to adjust

  ↑/↓ to navigate · s to use this session only · Enter to save · Esc to cancel
```

The cursor opens on the current model (row 5, blue `❯`). Escape printed `⎿  Kept model as Haiku 5.5`.

### resume-picker (`resume-picker.*`, 120x40)

`/resume` + Enter. The list is empty: `  Resume session`, `  ⌕ type to search`, `    work`,
`  No sessions in this project yet`. Hint:
`  ctrl+a to show all projects · ctrl+b to only show current branch · Esc to close`.
ctrl+a was not pressed, because it lists other projects' sessions.

## approval-edit-named-session (added by the B695 owner, live run 2026-12-05, 120x40)
Edit approval after a plan was accepted. Claude named the session, so the dialog closes with a rule that carries the
name under the footer: `──── … ──── add-comment-to-sample ─`. Footer: `Esc to cancel · Tab to amend · ctrl+x r to
report unwanted prompt`. Options: `1. Yes` / `2. Yes, and switch to accept edits (auto-approve file edits and common
file commands) for this session (shift+tab)` / `3. No`. Paths replaced with same-length `/workspace/ppp…`.

## approval-edit-claude-folder (added by the B695 owner, live run 2026-12-05, 120x40, named session)
Edit approval for `.claude/notes.md` inside the project. Options: `1. Yes` / `2. Yes, and allow Claude to edit files in
this project's .claude folder for this session` / `3. No`. Footer: `Esc to cancel · Tab to amend · ctrl+x r to report
unwanted prompt`, then the session-name rule. The OSC 8 file link in the `.ansi` capture points at `/workspace/proj`.
The other consent rows of 2.1.337 (read from the installed binary) are tested by substitution in
`test_337_consent_rows_from_the_binary_give_keys`.
