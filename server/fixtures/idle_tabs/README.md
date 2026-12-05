# Idle pane process fixtures

The Claude 2.1.332 and Codex 0.170.0 baselines and the detached Claude job were measured on 2026-11-25.
The process rows list fake PID, PPID, PGID, SID, controlling tty number, start ticks, fd 0, fd 1, and process name (comm).
The `held` rows list the object targets in the agent's fd table. The `peer` rows list the socket-diagnostic inode pairs.
The `argv` rows record the raw launcher arguments before the terminating NUL. The Playwright and shadcn shell rows retain
npm's single quotes. The fixtures under `config/` declare the matching stdio MCP servers. The Codex plugin also needs its
declared working directory under the fixture's plugin cache.
The code-mode, detached, and tool-command files add processes to the corresponding idle scope.
The code-mode process started after a tool call. Its original start-time offset exceeds the startup window.

`unix_peer.hex` records the Linux socket-diagnostic replies for a synthetic Unix socket pair. It uses fake inode numbers and zeros for cookies and the netlink port.
