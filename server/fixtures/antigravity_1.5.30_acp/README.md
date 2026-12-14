# Antigravity 1.5.30 over ACP (`agy acp`)

Frames captured from real agy 1.5.30 on 2026-12-12 (B1363 probes 1b, 7 and 8).
The scratch folder is `/tmp/agy-acp-fixture`, and the plan name is `<plan>`.
They were made by `extract_fixtures.py` in the B1363 work notes (tether-notes:2026-12-12/b1363-agy-acp-pilot/probes).

| File | What it shows |
| --- | --- |
| `initialize.json` | `initialize` result: loadSession, sessionCapabilities (resume, close, load, list, fork), agentInfo, authMethods |
| `session_new.json` | `session/new` result: sessionId, models, modes, configOptions (model, thought_level, mode) |
| `session_resume.json` | `session/resume` result. Config is back at the defaults (gemini-4-neon, high, default): set it again after a resume |
| `set_config_option.json` | `session/set_config_option` result: the whole configOptions list |
| `session_not_found.json` | -32002 "Session not found" for a resume or load of an unknown session |
| `permission_command.json` | `session/request_permission` for run_command. The id is the string `"1"`: agy numbers its own requests from 1 |
| `permission_env_create.json` | `session/request_permission` for write_file of `.env` at the folder root |
| `cancel_pending.jsonl` | `session/cancel` while a permission request waits; the client answers it `cancelled`; stopReason `cancelled`; the command does not run |
| `cancel_running.jsonl` | `session/cancel` 4 s into an allowed `sleep 20` command; stopReason `cancelled`; the command is stopped |
| `session_close.jsonl` | `session/close` returns `{}`; a prompt after it gets -32002; a resume after it works |

Each `.jsonl` line is `{"dir": "client" | "agent", "frame": ...}` in the order sent.

`fake_agy.py` answers from these files. It stands in for `agy acp` in `test_agy_acp_host.py`.
`fake_tether.py` stands in for the Tether server: the host accepts a socket client only when that client holds the port's single LISTEN socket.
