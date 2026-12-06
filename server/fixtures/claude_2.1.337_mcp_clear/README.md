# Claude Code 2.1.337: a background MCP call outlives /clear

Captured on 2026-12-05 on a throwaway tab. A Playwright MCP call that waited 150 s moved to the background as task
kysh9t1jg after 120 s; then `/clear` started a new session. The status line still showed "1 MCP task". The start is in
the old transcript (5a71d2db…); the new transcript (e12ba2d4…) opens with a `derived-from` record (`via: clear`) that
names the old session, and later holds the `completed` notice. Only the records Tether reads are kept.
