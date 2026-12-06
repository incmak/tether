# Idle pane process fixtures

The Claude 2.1.332 and Codex 0.170.0 baselines and the detached Claude job were measured on 2026-11-25.
The process rows list fake PID, PPID, PGID, SID, controlling tty number, start ticks, fd 0, fd 1, and process name (comm).
The `held` rows list the object targets in the agent's fd table. The `peer` rows list the socket-diagnostic inode pairs.
The `argv` rows record the raw launcher arguments before the terminating NUL. The Playwright and shadcn shell rows retain
npm's single quotes. The fixtures under `config/` declare the matching stdio MCP servers. The Codex plugin also needs its
declared working directory under the fixture's plugin cache.
The code-mode, detached, and tool-command files add processes to the corresponding idle scope.
The SID column carries the launch proof (B602). Claude Code and Codex start stdio MCP servers in the agent's session and
every tool command in a new session, so a tool-launched copy of an MCP command has its own SID. Measured on Claude Code
2.1.332 to 2.1.337 on 2026-12-05; for Codex 0.172.0 read from its source (rmcp-client `stdio_server_launcher.rs`,
`core/src/spawn.rs`, `utils/pty`). The Codex `systemd-inhibit` row is Codex's own sleep inhibitor, not a tool command.
The code-mode process started after a tool call. Its original start-time offset exceeds the startup window.

`unix_peer.hex` records the Linux socket-diagnostic replies for a synthetic Unix socket pair. It uses fake inode numbers and zeros for cookies and the netlink port.
