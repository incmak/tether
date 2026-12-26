# Antigravity 1.5.31 sandbox watcher fixtures

Scrubbed log fixtures for `server/agy_sandbox_watch.py` and `server/test_agy_sandbox_watch.py`.
All personal paths are replaced with `/srv/user` and PIDs with `42001`–`42003`.

## Provenance and synthetic lines

No real `Terminal sandbox unavailable` failure occurred on Antigravity 1.5.31 on the capture host
(the host AppArmor profile allowed user namespaces). The failure line format
(`W... store.go:34] Terminal sandbox unavailable: %s`) is taken from real Antigravity 1.5.27
sandbox-failure logs, and the format string `Terminal sandbox unavailable: %s` was verified in the
Antigravity 1.5.31 binary.

- `cli-20261216_091620.log` (healthy TUI session):
  - Real scrubbed 1.5.31 lines: lines 1–5, 7–8, 10.
  - Synthetic lines: line 6 (`cli_setting_manager.go:107` quoting `Terminal sandbox unavailable` in
    settings) and line 9 (`HandleUserInput` quoting `Terminal sandbox unavailable: fake reason`),
    added to test false-positive rejection.
- `cli-20261216_091625.log` (failing TUI session):
  - Real scrubbed 1.5.31 lines: lines 1–7, 9.
  - Synthetic line: line 8 (`W1216 09:16:28.027589 ... store.go:34] Terminal sandbox unavailable: ...`),
    using the 1.5.27 log format and 1.5.31 binary string.
- `acp-server-20261216_091630-42003.log` (failing ACP session):
  - Real scrubbed 1.5.31 lines: lines 1–5.
  - Synthetic line: line 6 (`W1216 09:16:33.112400 ... store.go:34] Terminal sandbox unavailable: ...`),
    using the 1.5.27 log format and 1.5.31 binary string.
