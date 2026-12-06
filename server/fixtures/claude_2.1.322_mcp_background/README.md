# Claude Code MCP call moved to the background

Captured on 2026-11-12 from Claude Code 2.1.322: an MCP tool call that ran longer than 120 s, the tool result that
moved it to the background as a task, and the queued and delivered `<task-notification>` that settled it. The call
input and the result body are trimmed. The Claude Code 2.1.337 binary has eight wordings for such results: five leave
a call running and three report a server-side task that did not run on. `test_live.py` covers all eight with
synthetic records; only this first form is a live capture.
