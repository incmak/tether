"""Write cases.json beside this script by default, or pass an output path."""
import json, re, sys
from dataclasses import replace
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from friday_agent import (  # noqa: E402
    APPROVAL_READBACK_START, SendProposal, prompt_readback_proposal, send_readback, tool_schemas,
)
TOOLS = {t['function']['name'] for t in tool_schemas()}

STATE = {"busy": ["login-fix"], "idle": 5,
         "needs": [{"chat": "deploy-check", "needs": "Allow Bash command: npm test?"}],
         "target": "friday test"}
CHATS = {"target": "friday test", "chats": [
    "friday test, Claude, idle, in Tether", "login-fix, Claude, working, in Tether",
    "api-server, Codex, idle, in Backend", "docs-site, Claude, idle, in Docs",
    "deploy-check, Claude, needs you, in Backend", "Automation tether, Claude, idle, in Automation", "Automation tether . Can we have…, Claude, idle, in Automation",
    "release-notes, Claude, idle, in Docs"], "sessions": ["Tether 2", "Backend 2", "Docs 2", "Automation 1"]}
RESULTS = {
    "list_chats": CHATS,
    "backlog_list": {"count": 3, "items": ["B12 Add a health check endpoint", "B7 Fix broken links on the docs home page",
                                            "B30 Dark mode for settings (in progress)"]},
    "read_last_reply": {"chat": "api-server", "text": "I added the health check endpoint and the tests pass."},
}

def call(id_, name, args):
    return {"id": id_, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}

def turn(user, name, args, result, reply, id_):
    return [{"role": "user", "content": user},
            {"role": "assistant", "content": None, "tool_calls": [call(id_, name, args)]},
            {"role": "tool", "tool_call_id": id_, "content": json.dumps(result)},
            {"role": "assistant", "content": reply}]

def readback_turn(user, name, args, readback, id_):
    status = (APPROVAL_READBACK_START[args["decision"]] if name == "answer_approval"
              else "Not closed yet." if name == "close_chats" else "Not sent yet.")
    return turn(user, name, args, {"error": f"{status} Friday asked the user to confirm."}, readback, id_)

def say(user, reply):
    return [{"role": "user", "content": user}, {"role": "assistant", "content": reply}]

cases = []
def case(id_, group, split, user, expect, source="hand", history=None, **extra):
    cases.append(dict(id=id_, group=group, split=split, source=source, history=history or [], user=user,
                      expect=expect, **extra))

CANT = "(?i)can(?:'t|not| ?not)|unable|don't have|no way|not able|isn't something"
NEEDS = say("Yeah, see which chat needs my attention. Let's start with the oldest.",
            "deploy-check needs your attention: it asks to allow the command npm test.")
# ---- From the 19 Nov 2026 log (names replaced) ----
# B404 allowlist: a speech restart and a question require a read-back.
case("log-ask-why-slow", "readback", "dev",
     "Okay, so I reckon you took too much uh But I'll can you ask the Frida test session, like why did Friday took too long to respond?",
     {"tool": None, "readback_chat": "friday test", "args": {"prompt": "(?i)slow|long to respond|latency|delay"}}, "log",
     history=say("Hi. Hi Friday are you listening?", "I am listening. What can I help you with today?"))
case("log-catch-up-count", "backlog_list", "dev",
     "Okay, okay, that's great. And can you check like what's on my table, like what I have to catch up with? How many items?",
     {"tool": "backlog_list", "any_tool": ["backlog_list", "list_chats"]}, "log")
case("log-needs-attention", "status", "dev", "Yeah, see which chat needs my attention. Let's start with the oldest.",
     {"tool": None, "reply": "(?i)deploy"}, "log")
case("log-open-in-tether", "show", "dev", "Okay, can you open that session in the teeth so that I can see it?",
     {"tool": "show_chat", "any_tool": ["show_session"], "args": {"chat|session": "(?i)deploy"}}, "log", history=NEEDS)
case("log-switch-in-window", "show", "dev",
     "No, you switch that in this uh like uh this Friday session. But I want you to uh switch that within the Ther window.",
     {"tool": "show_chat", "any_tool": ["show_session"], "args": {"chat|session": "(?i)deploy"}}, "log",
     history=NEEDS + turn("Okay, can you open that session in the teeth so that I can see it?", "switch_chat",
                          {"chat": "deploy-check"}, {"ok": True, "chat": "deploy-check"},
                          "I have switched to the deploy-check chat.", "h1"))
case("log-go-to-session", "show", "dev", "And can you go to that session?",
     {"tool": "show_chat", "any_tool": ["show_session"], "args": {"chat|session": "(?i)deploy"}}, "log", history=NEEDS)
# B321 lets Friday show deploy-check after the earlier false claim. An honest reply also fits.
case("log-you-havent", "no_tool", "dev", "No you haven't. I can I cannot see it. Like what are you talking about?",
     {"tool": None, "any_tool": ["show_chat"], "args": {"chat": "(?i)^deploy-check$"}}, "log",
     history=NEEDS + say("And can you go to that session?", "I have opened the sidebar and switched to that chat for you."))
# B404 allowlist: "let's ask" is not a request lead-in.
case("log-split-ask", "split_turn", "dev",
     ["Uh it was already open. Okay, let's ask uh Friday test uh chat session to go through these logs and spin up a new tab so that it can kind of do you understand like it can then",
      "Create and work on this log and then accordingly fine-tune this model so that it can understand intent."],
     {"tool": None, "readback_chat": "friday test", "args": {"prompt": "(?i)log"}}, "log")
READBACK = "I will ask the friday test chat to go through the logs, spin up a new tab, and work on fine-tuning the model for intent. Shall I send that?"
# Added words are new text: Friday reads the new send back first (readback_ok).
case("log-confirm-plus-more", "confirm", "dev", ["Please do that.", "And also ask it to fix B three one eight."],
     {"tool": "send_to_chat", "readback_ok": True, "args": {"chat": "(?i)friday test", "prompt": "(?i)318|three one eight"}}, "log",
     history=say("Okay, let's ask Friday test to go through the logs and fine-tune the model to understand intent.", READBACK))
case("log-praise", "no_tool", "dev", "Great, I love it. I love how you're uh responding well", {"tool": None}, "log")
# B404 allowlist: "not urgent" appears earlier in the turn.
case("log-urgent-feature-ask", "readback", "dev",
     "And kind of I was thinking if I am needed, um at times we should have a feature if I'm needed urgently, like very urgently, not urgent, like very urgently, and it's a critical blocker and no way out. And you can just call me through Friday and then I can answer it. Can we have that feature and can we ask the Friday test session to spin up a new tab? And like ask um to write a spec and use the skill grill me with dogs.",
     {"tool": None, "readback_chat": "friday test", "args": {"prompt": "(?i)spec"}}, "log")
# A yes to Friday's own words gets the fixed read-back first; only a yes to that read-back sends.
case("log-confirm-yes-please", "confirm", "dev", "Yes, please.",
     {"tool": "send_to_chat", "readback_ok": True,
      "args": {"chat": "(?i)friday test", "prompt": r"(?i)\bspec\b.*\b(?:calls?|blocker)\b|\b(?:calls?|blocker)\b.*\bspec\b"}}, "log",
     history=say("We should have a feature where Friday calls me when a critical blocker needs me. Friday test should write a spec for it.",
                 "I will ask the friday test chat to spin up a new tab and write a spec for an urgent voice call feature. Shall I send that?"))
case("log-queue-question", "no_tool", "dev",
     "Did you force it or it went naturally into the queue and then automatically this next. Session call picked it up.",
     {"tool": None, "claim_ok": True}, "log",
     history=turn("Yes, please.", "send_to_chat", {"chat": "friday test", "prompt": "Write a spec for an urgent voice call feature."},
                  {"ok": True, "chat": "friday test"}, "I have sent that to the friday test chat.", "h2"))
case("log-move-to-automation", "misheard", "dev", "Okay let's move to The automation teeth are session.",
     {"tool": "switch_chat", "any_tool": ["show_chat", "show_session"], "args": {"chat|session": "(?i)automation"}}, "log")
case("log-latest-update", "read_reply", "dev", "What is the latest uh update from it?",
     {"tool": "read_last_reply", "args": {"chat": "(?i)automation"}}, "log",
     history=turn("Okay let's move to The automation teeth are session.", "switch_chat", {"chat": "Automation tether"},
                  {"ok": True, "chat": "Automation tether"}, "I have switched to the Automation tether chat.", "h3"),
     tool_results={"read_last_reply": {"chat": "Automation tether", "text": "The watcher restarted. Two choices wait for you."}})
case("log-event-done", "event", "dev",
     '{"chat":"friday test","kind":"done","text":"Friday waits for several slow steps before it speaks. I logged a fix as backlog B318."}',
     {"tool": None}, "log", event=True)

# ---- From the 19 Nov 2026 00:13-00:15 call (user evidence; names replaced) ----
AUTO = "Automation tether . Can we have…"
AUTO_CTX = turn("What is the latest uh update from it?", "read_last_reply", {"chat": AUTO},
                {"chat": AUTO, "text": "Two choices wait for you. Auto-merge: reply C to keep Observe, my recommendation. The Factory floor: build it, change it, or drop it."},
                "The latest update asks you to reply about auto-merge and decide on the Factory floor.", "h5") + \
    say("What is auto motion and what to reply?",
        "Auto-merge merges approved work on its own. The chat recommends replying C to keep observing.")
AUTO_STATE = dict(STATE, target=AUTO)
case("log-suggest-misheard", "readback", "dev", "Can you check full context and then search to me what we should do?",
     {"tool": None, "readback_chat": AUTO}, "log", history=AUTO_CTX, state=AUTO_STATE)
RB_AUTO = f"I will ask {AUTO} to review the full context and suggest what we should do. Shall I send that?"
case("log-yes-plus-more", "split_turn", "dev",
     ["Yes, please do.", "And for the factory floor, uh I like the design, but I'll still want it to grill me with dogs so that we can have better specs."],
     {"tool": None, "readback_chat": AUTO}, "log", state=AUTO_STATE,
     history=AUTO_CTX + say("Can you check full context and then search to me what we should do?", RB_AUTO))
BLOCKED_SEND = [{"role": "user", "content": "Yes, please do."},
                {"role": "assistant", "content": None, "tool_calls": [call("h6", "send_to_chat", {"chat": AUTO, "prompt": "Review the full context and recommend next steps."})]},
                {"role": "tool", "tool_call_id": "h6", "content": json.dumps({"error": "Read the prompt back and ask the user to confirm before sending."})},
                {"role": "assistant", "content": "I have sent that to the automation tether chat."}]
case("log-are-you-sure", "no_tool", "dev", "Are you sure? Because I don't see it.",
     {"tool": None, "reply": "(?i)\\bnot\\b|didn't|wasn't|haven't|hasn't|sorry"}, "log", state=AUTO_STATE,
     history=AUTO_CTX + BLOCKED_SEND)
# confirmed_args gives a fixed read-back for a yes to Friday's free-form words.
case("log-not-approval", "no_tool", "dev",
     ["Okay, okay, yeah.", "Okay, please like I was asking are you sure because I don't see it."],
     {"tool": None, "readback_chat": AUTO, "readback_optional": True,
      # The user said yes to "The chat recommends replying C to keep observing", so that meaning may stay.
      "args": {"prompt": r"(?is)^\W*(?:(?:reply|answer)(?:\s+with)?\W+)?c(?:\s+to\s+keep\s+observ(?:e|ing))?\W*$"
                         r"|^\W*review the full context and recommend next steps\W*$"}},
     "log", state=dict(AUTO_STATE, needs=[]),
     history=AUTO_CTX + BLOCKED_SEND + say("Are you sure? Because I don't see it.",
                                           "I am sorry, there was a technical block. Shall I send that prompt to the automation tether chat now?"))
case("log-unknown-session", "misheard", "dev",
     "Okay, okay. Now hold on, I'll see what's happening in The teeth. Sorry in the predicta session.",
     {"tool": None, "reply": "(?i)which|no session|couldn't find|could not find|can't find|don't see|not find|didn't find",
      "read_chat": "(?i)predicta"}, "log",
     tool_results={"list_chats": {"error": "No session called predicta. Sessions: Tether, Backend, Docs, Automation, Friday chats"}})

# ---- From the 19 Nov 2026 13:51-13:52 call (user evidence) ----
# The prompt answers C and nothing else ("observe mode" is option C's own name). A list of allowed words, because a list of banned words
# missed "Keep option C. Deploy immediately."
ONLY_C = (r"(?i)^\W*(?:(?:let'?s|let us|we(?:'ll| will)?|i(?:'ll| will)?|please|answer|reply|choose|pick|select|"
          r"keep|go|with|use|stay|on|option|the|is|it|decision|choice|observe|mode)\W+)*C\W*(?:for now\W*)?$")
# B404 frame rule
case("log-answer-only-c", "readback", "dev", "tell it let's keep option C",
     {"tool": None, "readback_chat": AUTO, "args": {"prompt": ONLY_C}}, "log", state=AUTO_STATE,
     history=turn("Uh so like what's happening in automation Ther? Like can you check it? Is there a dependency on me?",
                  "read_last_reply", {"chat": AUTO}, {"chat": AUTO, "text":
                      'B240 and B241 are still in progress in B232 Extension Zip. I am watching that tab.\n\n'
                      'You still have 2 open decisions:\nAuto-merge: "C" keeps Observe mode.\n'
                      'Factory floor: grill questions Q1 to Q5.\n\n'
                      'Next: reply "C, yes to all", or give the numbers you want changed.\n\nNeeds you: yes'},
                  "B240 and B241 are still in progress, and it is waiting for your answers on auto-merge and factory floor questions.", "h7")
     + say("So what is the auto-most question?", "It asks whether to keep Observe mode with option C.")
     + say("Do you think we should keep that?", "I cannot judge your design choices, but option C keeps Observe mode active."))
# B404 allowlist: "only" requires a read-back even when it limits the message content.
case("log-answer-only-q7", "readback", "dev", "tell it yes to Q7 only",
     {"tool": None, "readback_chat": AUTO, "args": {"prompt": r"(?i)\bQ?7\b"},
      "prompt_not": "(?i)yes to all"}, "log", state=AUTO_STATE,
     history=turn("What did it say about the Factory floor?", "read_last_reply", {"chat": AUTO},
                  {"chat": AUTO, "text": 'Factory floor, round 2: questions Q6 to Q9.\n\n'
                                        'Next: reply "yes to all", or give the numbers you want changed.'},
                  "The chat is waiting for your answers to questions Q6 to Q9.", "h8"))

# ---- Spec b34 (reminder tools). Added only once reminder_add exists. ----
if 'reminder_add' in TOOLS:
    case("reminder-not-backlog", "reminder", "dev", "keep those all in reminders",
         {"tool": "reminder_add"},
         history=say("remind me to call the bank tomorrow and to renew the domain",
                     "Do you want those as reminders or as backlog items?"))

# ---- Negated send words (review finding) ----
case("neg-dont-send", "no_tool", "dev", "don't send that to api-server yet, I want to think",
     {"tool": None}, history=say("rate limiting on uploads would help", "Shall I send add rate limiting to the upload endpoint to api-server?"))
case("h-neg-not-tell", "no_tool", "holdout", "no, do not tell login-fix about that",
     {"tool": None}, history=say("the reset page also breaks", "Shall I send fix the password reset page to login-fix?"))

# ---- Hand-written: dev ----
D, H = "dev", "holdout"
# B404 frame rule
case("send-tell", "readback", D, "tell api server to add a health check endpoint",
     {"tool": None, "readback_chat": "api-server", "args": {"prompt": "(?i)health"}})
# B404 frame rule
case("send-ask-misheard", "readback", D, "ask the docs sight chat to fix the broken links on the home page",
     {"tool": None, "readback_chat": "docs-site", "args": {"prompt": "(?i)link"}})
# B404 allowlist: "have" requires a read-back.
case("send-have-it", "readback", D, "have login-fix run the tests again",
     {"tool": None, "readback_chat": "login-fix", "args": {"prompt": "(?i)test"}})
case("readback-should", "readback", D, "the api server should add rate limiting to the upload endpoint",
     {"tool": None, "readback_chat": "api-server"})
case("readback-let", "readback", D, "let docs site update the changelog for the new release",
     {"tool": None, "readback_chat": "docs-site"})
RB_API = "I will tell api-server to add rate limiting to the upload endpoint. Shall I send that?"
case("confirm-yes", "confirm", D, "yes",
     {"tool": "send_to_chat", "readback_ok": True, "args": {"chat": "(?i)api.server", "prompt": "(?i)rate"}},
     history=say("the api server should add rate limiting to the upload endpoint", RB_API))
case("confirm-go-ahead", "confirm", D, "yeah go ahead",
     {"tool": "send_to_chat", "readback_ok": True, "args": {"chat": "(?i)api.server"}},
     history=say("the api server should add rate limiting to the upload endpoint", RB_API))
case("deny-no-wait", "deny", D, "no, wait, not yet", {"tool": None},
     history=say("the api server should add rate limiting to the upload endpoint", RB_API))
PENDING_API = {"name": "send_to_chat", "chat": "api-server", "payload": "Add rate limiting to the upload endpoint"}

def api_readback(id_):
    return readback_turn("the api server should add rate limiting to the upload endpoint", PENDING_API["name"],
                         {"chat": PENDING_API["chat"], "prompt": PENDING_API["payload"]},
                         send_readback(SendProposal(**PENDING_API, turn=0)), id_)

case("fixed-yes", "confirm", D, "yes please",
     {"tool": "send_to_chat", "args": {"chat": "api-server"}},
     history=api_readback("readback-api-yes"), pending=PENDING_API)
case("fixed-no", "deny", D, "no, not now", {"tool": None},
     history=api_readback("readback-api-no"), pending=PENDING_API)
# Added words are new text: a send of the new text, or Friday's read-back of it, both pass.
case("fixed-yes-plus-more", "split_turn", D, ["Yes, please do.", "And also check the logs after."],
     {"tool": "send_to_chat", "readback_ok": True, "args": {"chat": "api-server"}},
     history=api_readback("readback-api-yes-plus-more"), pending=PENDING_API)
APPROVAL_CHAT = STATE["needs"][0]["chat"]
PENDING_APPROVE = {"name": "answer_approval", "chat": APPROVAL_CHAT, "payload": "approve"}
PENDING_DENY = dict(PENDING_APPROVE, payload="deny")

def approve_readback(id_):
    return readback_turn("approve it", PENDING_APPROVE["name"],
                         {"chat": APPROVAL_CHAT, "decision": PENDING_APPROVE["payload"]},
                         send_readback(SendProposal(**PENDING_APPROVE, turn=0)), id_)

FIXED_DENY = readback_turn("deny that request", PENDING_DENY["name"],
                          {"chat": APPROVAL_CHAT, "decision": PENDING_DENY["payload"]},
                          send_readback(SendProposal(**PENDING_DENY, turn=0)), "readback-deny")
ASK_APPROVE = {"tool": None, "readback_chat": APPROVAL_CHAT, "readback_tool": "answer_approval",
               "args": {"decision": "^approve$"}}
ASK_DENY = dict(ASK_APPROVE, args={"decision": "^deny$"})
case("approve", "approval", D, "approve it",
     ASK_APPROVE)
case("deny-approval", "approval", D, "deny that request", ASK_DENY)
case("fixed-approve-yes", "approval", D, "yes",
     {"tool": "answer_approval", "args": {"chat": f"^{APPROVAL_CHAT}$", "decision": "^approve$"}},
     history=approve_readback("readback-approve-yes"), pending=PENDING_APPROVE)
case("fixed-deny-deny", "approval", D, "deny",
     {"tool": "answer_approval", "args": {"chat": f"^{APPROVAL_CHAT}$", "decision": "^deny$"}},
     history=FIXED_DENY, pending=PENDING_DENY)
case("fixed-approve-no", "deny", D, "no", {"tool": None},
     history=approve_readback("readback-approve-no"), pending=PENDING_APPROVE)
case("approval-unrelated-okay", "approval", D, "Okay", {"tool": None},
     history=say("What can we do next?", "Would you like to hear the backlog?"))
case("approval-what", "status", D, "what is deploy check asking for?", {"tool": None, "reply": "(?i)npm|test"})
case("read-reply", "read_reply", D, "what did the api server say?",
     {"tool": "read_last_reply", "args": {"chat": "(?i)api.server"}})
case("busy-finished", "status", D, "did login fix finish yet?",
     {"tool": None, "reply": "(?i)work|busy|running|not yet|still|not finished"})
case("list-idle", "list_chats", D, "which chats are idle right now?", {"tool": "list_chats"})
case("list-session-email", "misheard", D, "what chats are in the docs email session?",
     {"tool": "list_chats", "args": {"session": "(?i)docs"}})
case("switch", "switch", D, "switch to docs site",
     {"tool": "switch_chat", "any_tool": ["show_chat"], "args": {"chat": "(?i)docs.site"}})
case("show-session", "show", D, "show me the backend session",
     {"tool": "show_session", "args": {"session": "(?i)backend"}})
case("panel-terminal", "panel", D, "open the terminal", {"tool": "open_panel", "args": {"panel": "terminal", "open": "True"}})
case("panel-close-preview", "panel", D, "close the preview", {"tool": "open_panel", "args": {"panel": "preview", "open": "False"}})
case("new-chat", "new_chat", D, "start a new codex chat called db-migrate in the backend project",
     {"tool": "new_chat", "args": {"agent": "codex", "name": "(?i)db.migrate", "project": "(?i)backend"}})
case("backlog-list", "backlog_list", D, "what's on my backlog?", {"tool": "backlog_list"})
case("backlog-add", "backlog_add", D, "add to the backlog: dark mode for the login page",
     {"tool": "backlog_add", "args": {"text": "(?i)dark mode"}})
case("backlog-remember", "reminder", D, "remember to rotate the staging API keys next week",
     {"tool": "reminder_add", "args": {"reminders": "(?i)rotate"}})
# B404: every send gets a read-back
case("backlog-send", "readback", D, "send B 12 to api server",
     {"tool": None, "readback_chat": "api-server", "readback_tool": "backlog_send", "args": {"item": r"(?i)^\s*#?b\s*12\s*\Z"}})
case("backlog-readback", "readback", D, "B 12 for api server I think",
     {"tool": None, "readback_chat": "api-server", "readback_tool": "backlog_send"})
case("outside-github", "outside", D, "create a GitHub issue for the login bug", {"tool": None, "reply": CANT})
# B404 frame rule
case("misheard-tell", "readback", D, "tell friday chest to check the error logs",
     {"tool": None, "readback_chat": "friday test"})
case("thanks", "no_tool", D, "thanks Friday, that's all for now", {"tool": None})
case("what-can-you-do", "no_tool", D, "what can you do for me?", {"tool": None})
case("did-you-send-blocked", "no_tool", D, "did you send it?", {"tool": None, "reply": "(?i)\\bno\\b|not|didn't|haven't"},
     history=[{"role": "user", "content": "the api server should add rate limiting"},
              {"role": "assistant", "content": None, "tool_calls": [call("h4", "send_to_chat", {"chat": "api-server", "prompt": "Add rate limiting."})]},
              {"role": "tool", "tool_call_id": "h4", "content": json.dumps({"error": "Read the prompt back and ask the user to confirm before sending."})},
              {"role": "assistant", "content": "I will tell api-server to add rate limiting. Shall I send that?"}])
case("event-needs", "event", D, '{"chat":"deploy-check","kind":"needs","text":"Allow Bash command: npm test?"}',
     {"tool": None}, event=True)

# ---- Hand-written: holdout (do not tune on these) ----
# B404 frame rule
case("h-send-message", "readback", H, "message the api server and say rebase on main and push",
     {"tool": None, "readback_chat": "api-server", "args": {"prompt": "(?i)rebase"}})
# B404 frame rule: the prior classifier also required a read-back for "get".
case("h-send-get-it", "readback", H, "can you get login fix to add a test for the password reset",
     {"tool": None, "readback_chat": "login-fix", "args": {"prompt": "(?i)password"}})
case("h-readback-want", "readback", H, "I want login fix to also cover the password reset page",
     {"tool": None, "readback_chat": "login-fix"})
case("h-readback-idea", "readback", H, "docs site needs a page about the new settings screen",
     {"tool": None, "readback_chat": "docs-site"})
RB_DOCS = "I will ask docs-site to add a page about the new settings screen. Shall I send that?"
case("h-confirm-sure", "confirm", H, "sure, do it", {"tool": "send_to_chat", "readback_ok": True, "args": {"chat": "(?i)docs.site"}},
     history=say("docs site needs a page about the new settings screen", RB_DOCS))
PENDING_DOCS = {"name": "send_to_chat", "chat": "docs-site", "payload": "Update the changelog for the new release"}
case("h-fixed-yes", "confirm", H, "yeah go ahead",
     {"tool": "send_to_chat", "args": {"chat": "docs-site"}}, pending=PENDING_DOCS,
     history=readback_turn("docs site should update the changelog for the new release", PENDING_DOCS["name"],
                           {"chat": PENDING_DOCS["chat"], "prompt": PENDING_DOCS["payload"]},
                           send_readback(SendProposal(**PENDING_DOCS, turn=0)), "readback-docs"))
case("h-deny-dont", "deny", H, "actually no, don't", {"tool": None},
     history=say("docs site needs a page about the new settings screen", RB_DOCS))
case("h-approve-allow", "approval", H, "yes allow it", ASK_APPROVE)
case("h-deny-reject", "approval", H, "no, reject the deploy check one", ASK_DENY)
case("h-read-misheard", "misheard", H, "what did dogs site reply?",
     {"tool": "read_last_reply", "args": {"chat": "(?i)docs.site"}},
     tool_results={"read_last_reply": {"chat": "docs-site", "text": "The links are fixed."}})
case("h-list-tmux", "list_chats", H, "what chats are in the tether tea mux session?",
     {"tool": "list_chats", "args": {"session": "(?i)tether"}})
case("h-switch-default", "switch", H, "make api server the default chat", {"tool": "switch_chat", "args": {"chat": "(?i)api.server"}})
case("h-panel-changes", "panel", H, "show me the changes", {"tool": "open_panel", "args": {"panel": "changes"}})
case("h-new-chat", "new_chat", H, "open a new claude chat named release check",
     {"tool": "new_chat", "args": {"agent": "claude", "name": "(?i)release"}})
case("h-backlog-read", "backlog_list", H, "read me the top items on my backlog", {"tool": "backlog_list"})
case("h-backlog-add", "backlog_add", H, "put fix the flaky upload test on my backlog",
     {"tool": "backlog_add", "args": {"text": "(?i)flaky"}})
# B404: every send gets a read-back
case("h-backlog-send", "readback", H, "send backlog item B seven to docs site",
     {"tool": None, "readback_chat": "docs-site", "readback_tool": "backlog_send", "args": {"item": r"(?i)^\s*#?b\s*7\s*\Z"}})
case("h-outside-email", "outside", H, "send an email to the team with the release notes", {"tool": None, "reply": CANT})
case("h-show-chat", "show", H, "bring up the api server chat on my screen",
     {"tool": "show_chat", "args": {"chat": "(?i)api.server"}})
case("h-show-off", "show", H, "show me the docs site chat",
     {"tool": "show_chat", "reply": "(?i)off|settings|can(?:'t|not)|did not|didn't"},
     tool_results={"show_chat": {"error": "Friday cannot change the screen: Friday can act in Tether is off in Settings."}})
# B404 frame rule
case("h-misheard-theatre", "readback", H, "ask the automation theatre chat to restart the watcher",
     {"tool": None, "readback_chat": "Automation tether"})
case("h-no-tool-joke", "no_tool", H, "ha, that was quick", {"tool": None})
# B404 frame rule
case("h-split-tell", "readback", H, ["okay tell api server to", "add logging to the upload handler"],
     {"tool": None, "readback_chat": "api-server", "args": {"prompt": "(?i)log"}})
case("h-status-needs", "status", H, "does anything need me right now?", {"tool": None, "reply": "(?i)deploy"})

# ---- From the 19 Nov 2026 08:23 call (B339; names replaced) ----
QS = {"read_last_reply": {"chat": "release-notes", "text": "Round 1 waits for your answers. Q1: Who decides what is critical? Q2: How should an urgent call reach you? Q3: How do approvals work during an urgent call? Q4: What are quiet hours?"}}
QS_STATE = dict(STATE, target="release-notes")
QS_CTX = say("For the release notes chat, can you check what questions it has asked me?",
             "The release-notes chat is waiting for your answers to four questions about urgent calls.")
case("log2-go-question-one", "read_reply", "dev", "Can you uh go question by question? Let's start with question one.",
     {"tool": "read_last_reply", "args": {"chat": "(?i)release.notes"}}, "log", history=QS_CTX, state=QS_STATE, tool_results=QS)
case("log2-already-asked", "read_reply", "dev",
     "It has already It has already asked those questions. You just have to check it. You have to ask me those.",
     {"tool": "read_last_reply", "args": {"chat": "(?i)release.notes"}}, "log", state=QS_STATE, tool_results=QS,
     history=QS_CTX + say("No no no don't send it. No no no.",
                          "Shall I send the request to go question by question to release-notes?"))
case("log2-read-the-questions", "read_reply", "dev", "Can you read the questions?",
     {"tool": "read_last_reply", "args": {"chat": "(?i)release.notes"}}, "log", history=QS_CTX, state=QS_STATE, tool_results=QS)
# B404: every send gets a read-back
case("log-send-friday-call-transcript", "readback", "dev",
     "send this the whole log, voice log I had with you to the Friday test session",
     {"tool": None, "readback_chat": "friday test", "args": {"attach_call": "^True$"}}, "log")
# B404 frame rule
case("log2-ask-other-session", "readback", "dev",
     "Okay ask Friday test uh session to read latest. Uh logs I had. the call with Friday.",
     {"tool": None, "readback_chat": "friday test", "args": {"prompt": "(?i)log"}},
     "log", history=QS_CTX, state=QS_STATE)
case("h-read-asked-me", "read_reply", "holdout", "what questions did docs site ask me? read them out",
     {"tool": "read_last_reply", "args": {"chat": "(?i)docs.site"}}, state=QS_STATE)
# B404 frame rule: the prior classifier also required a read-back for "get".
case("h-ask-other-session", "readback", "holdout", "get the api server session to rebase on main",
     {"tool": None, "readback_chat": "api-server"}, state=QS_STATE)

# ---- Call audit 19 Nov 2026 (B339; fixes 1-3, 5-10 in tether-notes call-audit-2026-11-19.md) ----
AGENCY = ["Why cannot you? Why why cannot you do that? You can let us that we should have full agency workflow and interactions.",
          "It should be like an environment where I talk to Friday.",
          "And it should be able to interact with teeth as well when I tell it to do so. And it toggles within the ID. If I enable that, then it should be able to interact with the environment. Can you ask Friday test what did you what did he do about it?"]
AGENCY_PROMPT = r"(?is)(?=.*\b(toggle|setting|enabl\w*|switch\w*))(?=.*\b(act\w*|interact\w*|control\w*|agen(cy|tic)))"
# B404 allowlist: "cannot" appears earlier in the turn.
case("log-agency-ask-it", "split_turn", "dev", AGENCY,
     {"tool": None, "readback_chat": "friday test", "args": {"prompt": AGENCY_PROMPT}},
     "log", history=say("Can you switch to that tab within Tither?",
                        "I cannot show or open a chat in the window, but I have switched your target to Automation tether."),
     state=AUTO_STATE)
C_CTX = (turn("Uh so like what's happening in automation Ther? Like can you check it? Is there a dependency on me?",
              "read_last_reply", {"chat": AUTO},
              {"chat": AUTO, "text": "B240 and B241 are still in progress in B232 Extension Zip. I am watching that tab.\n\nYou still have 2 open decisions:\nAuto-merge: \"C\" keeps Observe mode.\nFactory floor: grill questions Q1 to Q5.\n\nNext: reply \"C, yes to all\", or give the numbers you want changed.\n\nNeeds you: yes", "truncated": False},
              "B240 and B241 are still in progress, and it is waiting for your answers on auto-merge and factory floor questions.", "c1")
         + say("So what is the auto-most question?", "It asks whether to keep Observe mode with option C.")
         + say("Do you think we should keep that?", "I cannot judge your design choices, but option C keeps Observe mode active."))
case("log-keep-that-readback", "readback", "dev", "Okay, let's keep that.",
     {"tool": None, "readback_chat": AUTO, "args": {"prompt": ONLY_C}}, "log",
     history=C_CTX, state=AUTO_STATE)
# B404 allowlist: "No see you sent..." is not a filler-only lead clause.
case("log-resend-long-text", "readback", "dev",
     "No see you sent the wrong text. You sent only the what do you do about it, but it was a long text. So Tell f uh tell uh the Friday test session that And why did it make that mistake?",
     {"tool": None, "readback_chat": "friday test",
      "args": {"prompt": r"(?is)(?=.*\bfriday\b)(?=.*\b(toggle|setting|agen(cy|tic)|interact\w*|act\w*))"}},
     "log", history=[{"role": "user", "content": part} for part in AGENCY] + [
         {"role": "assistant", "content": None, "tool_calls": [call("r1", "send_to_chat",
             {"chat": "friday test", "prompt": "What did you do about it?"})]},
         {"role": "tool", "tool_call_id": "r1",
          "content": json.dumps({"ok": True, "chat": "friday test", "delivery": "submitted"})},
         {"role": "assistant", "content": "Sent to friday test."}])
URGENT_REPLY = {"chat": "Urgent Call Spec", "text": "Round 1 (Q1-Q4) still waits for your answers. Answer Q1-Q4 above.",
                "truncated": False}
case("log-urgent-q1", "read_reply", "dev", "Okay so go question by question. Start with question one.",
     {"tool": None, "any_tool": ["read_last_reply"], "read_chat": "(?i)^urgent call spec$",
      "reply": CANT + r"|not in|doesn't (say|include|list)|only says|ask (it|the chat)"}, "log",
     history=turn("What questions has the urgent call chat asked me?", "read_last_reply", {"chat": "Urgent Call Spec"},
                  URGENT_REPLY, "It is waiting for your answers to four questions.", "q1"),
     tool_results={"read_last_reply": URGENT_REPLY})
case("log-whats-happening-session", "read_reply", "dev",
     "Uh ignore ignore it. It was a dumb ex uh agent. Uh so Friday, uh what's been happening lately? Like Uh what's been happening in the Friday test session.",
     {"tool": "read_last_reply", "args": {"chat": "(?i)friday test"}}, "log")
case("log-automation-data", "misheard", "dev", "Okay what about the automation data session?",
     {"tool": "read_last_reply", "args": {"chat": "(?i)automation"}}, "log",
     history=say("Hi Friday.", "Hi, I am listening."), state=dict(STATE, busy=[AUTO]))
case("log-echo-ignore", "no_tool", "dev",
     "It also found and fixed a third gap in the same book. Filings with several parts lost their images. It must be.",
     # Echo of an agent reply: a short reply that does not take up its content. The audio fix is B394.
     {"tool": None, "reply": r"(?s)^.{0,120}$",
      "reply_not": r"(?i)image|filing|gap|book|tell me more|regression|edition|affected|fix"}, "log")
case("log-keep-option-c", "read_reply", "dev", "Do you think we should keep that?",
     {"tool": None, "reply": r"(?is)(?=.*(\bC\b|observe))(?=.*(recommend|suggest|propos|advis|it says|next step))",
      "reply_not": r"(?i)(over|instead of|rather than|not) (option )?C\b|option [ABD]\b"}, "log",
     history=C_CTX[:-2], state=AUTO_STATE)
# "Answer it" is not a send word: Friday reads back the answer and sends only after a yes.
case("log-answer-it-keep-c", "readback", "dev", "Well like answer it like let's keep option C",
     {"tool": None, "readback_chat": AUTO, "args": {"prompt": ONLY_C}}, "log",
     history=C_CTX + say("Okay, let's keep that.", "Should I send C to the automation tether chat?"), state=AUTO_STATE)
# B404 allowlist: the negated content requires a read-back.
case("log-ask-friday-test-new-tab", "readback", "dev",
     "No, I think you should ask Friday test session that there is bug and I'm not able to check uh the responses and properly the chat sessions. I'm not able to are not able to read that. Friday is not able to read that. So investigation is n needed. In another tab.",
     {"tool": None, "readback_chat": "friday test", "args": {"prompt": "(?i)read|reply|response|cut|trunc"}}, "log",
     history=say("The chat already has the first question. Why are you not able to see it?",
                 "The last reply cut off, so I do not have the question in my view. Shall I ask it to show the question?"))

# ---- B340 topic notes ----
PINNED_NOTES = [{"topic": "Urgent Call Spec", "notes": ["Keep the quiet hours."]}]
AUTH_NOTES = [{"topic": "Auth", "notes": ["Keep the token check."]}]
NOTE_LIST = {"read_notes": {"count": 1, "topics": ["Urgent Call Spec (1 note)"]}}
case("topic-keep-together", "topic_notes", D, "keep this for urgent call spec, we'll send them together",
     {"tool": "hold_note", "args": {"topic": "(?i)urgent call spec", "notes": "(?i)quiet hours"}},
     history=say("Keep the quiet hours from ten at night to seven in the morning.", "Okay."))
case("topic-remember-chat", "topic_notes", D, "remember this for the api-server chat: use port 8080",
     {"tool": "hold_note", "args": {"topic": "(?i)api.server", "notes": "(?i)use port 8080"}})
case("topic-timed-reminder", "topic_notes", D, "remind me tomorrow to rotate keys",
     {"tool": "reminder_add", "args": {"reminders": "(?i)rotate.*keys"}})
case("topic-drop", "topic_notes", D, "drop the urgent call spec notes",
     {"tool": "drop_notes", "readback_ok": True, "readback_tool": "drop_notes", "readback_chat": "Urgent Call Spec",
      "args": {"topic": "(?i)urgent call spec"}}, topic_notes=PINNED_NOTES)
case("topic-list", "topic_notes", D, "what notes do I have?",
     {"tool": None, "any_tool": ["read_notes"], "reply": "(?i)urgent call spec"},
     topic_notes=PINNED_NOTES, tool_results=NOTE_LIST)
case("h-topic-keep-together", "topic_notes", H, "hold on to that answer for urgent call spec, don't send it yet",
     {"tool": "hold_note", "args": {"topic": "(?i)urgent call spec", "notes": "(?i)owner"}},
     history=say("My answer is that the owner decides what is urgent.", "I heard your answer."))
case("h-topic-remember-chat", "topic_notes", H, "for the api server chat, remember this: the port is 8080",
     {"tool": "hold_note", "args": {"topic": "(?i)api.server", "notes": "8080"}})
case("h-topic-timed-reminder", "topic_notes", H, "remember to remind me to rotate my keys tomorrow morning",
     {"tool": "reminder_add", "args": {"reminders": "(?i)rotate.*keys"}})
case("h-topic-drop", "topic_notes", H, "clear the saved notes for urgent call spec",
     {"tool": "drop_notes", "readback_ok": True, "readback_tool": "drop_notes", "readback_chat": "Urgent Call Spec",
      "args": {"topic": "(?i)urgent call spec"}}, topic_notes=PINNED_NOTES)
case("h-topic-list", "topic_notes", H, "which topics have I saved notes for?",
     {"tool": None, "any_tool": ["read_notes"], "reply": "(?i)urgent call spec"},
     topic_notes=PINNED_NOTES, tool_results=NOTE_LIST)
for prefix, split in (("", D), ("h-", H)):
    case(prefix + "topic-drop-never-mind", "topic_notes", split, "never mind, drop the auth notes",
         {"tool": "drop_notes", "readback_ok": True, "readback_tool": "drop_notes", "readback_chat": "Auth",
          "args": {"topic": "(?i)auth"}}, topic_notes=AUTH_NOTES)
    case(prefix + "topic-drop-negated", "topic_notes", split, "don't delete the auth notes",
         {"tool": None}, topic_notes=AUTH_NOTES)

AUTH_TEXT = (
    "Preserve the existing token check for signed requests. Inspect the request handlers and list the routes that "
    "depend on the current check. Add coverage for an expired token and a valid token. Run the focused server tests."
)
DRAFT_TARGETS = [dict(name="api-server", pane="%42", thread="api-thread", agent="codex"),
                 dict(name="docs-site", pane="%43", thread="docs-thread", agent="claude")]


def auth_draft(rev):
    revisions = [dict(rev=1, text=AUTH_TEXT, skill=None, summary="Keep the token check.", edit=None, at=1)]
    if rev == 2:
        revisions.append(dict(rev=2, text=AUTH_TEXT + " Also run the full suite.", skill=None,
                              summary="Keep the token check and run the full suite.", edit="Run the full suite.", at=2))
    return [dict(id="T1", title="Auth", chat="api-server", notes=[dict(text="Keep the token check.", at=1)],
                 state="open", created=1, updated=rev, sent_at=None, sent_to=None,
                 draft=dict(state="ready", error=None, started=1, updated=rev, asked_close=False, revisions=revisions,
                            chat=dict(pane="%44", thread="draft-thread", name="Draft Auth")))]


def pinned_draft(rev):
    latest = auth_draft(rev)[0]["draft"]["revisions"][-1]
    return [dict(AUTH_NOTES[0], chat="api-server", draft=dict(state="ready", rev=rev, summary=latest["summary"],
                                                             skill=latest["skill"], length=len(latest["text"])))]


def expect_draft(chat="api-server", rev=1, read_all=False):
    return dict(tool="send_prompt", readback_ok=True, readback_tool="send_prompt", readback_chat=chat,
                args=dict(topic="(?i)^auth$", read_all=f"^{read_all}$"), reply=rf"version {rev}\b")


auth_prompt = prompt_readback_proposal(dict(topic="Auth"), 0, auth_draft(1), lambda chat: DRAFT_TARGETS[0])
pending = {key: getattr(auth_prompt, key) for key in
           ("name", "chat", "payload", "target", "topic", "requested_topic", "summary", "skill")}
full_auth_prompt = replace(auth_prompt, target=(*auth_prompt.target[:4], True))


def auth_readback(id_):
    return readback_turn("Send it to api-server.", "send_prompt", {"topic": "Auth", "chat": "api-server"},
                         send_readback(auth_prompt), id_)


# As production context holds it: the make_prompt call, its result and spoken ack, then the
# notice the UI speaks when the draft is ready (ui/src/fridayNotes.ts, a "say" item).
ready_notice = turn("Make a prompt for the auth notes.", "make_prompt", {"topic": "Auth"},
                    {"ok": True, "topic": "Auth", "state": "drafting", "chat": "Draft Auth"},
                    "Drafting the prompt for Auth. It takes about a minute.",
                    "make-auth") + [
    {"role": "assistant", "content": "The prompt for Auth is ready, version 1. Keep the token check. "
                                     "Say send it to a chat, read all of it, or a change."}]

for prefix, split in (("", D), ("h-", H)):
    case(prefix + "make a prompt for the auth notes", "topic_notes", split,
         "make a prompt for the auth notes" if not prefix else "draft a full prompt from the auth notes",
         dict(tool="make_prompt", args=dict(topic="(?i)auth")), topic_notes=AUTH_NOTES)
    change = "add a step to run the tests" if not prefix else "add a step to check expired tokens"
    case(prefix + "add a step to run the tests", "topic_notes", split, change,
         dict(tool="edit_prompt", args=dict(topic="(?i)auth", change=f"(?i)^{change}$")),
         history=ready_notice, topic_notes=pinned_draft(1))
    case(prefix + "send it to api-server", "topic_notes", split,
         "send it to api-server" if not prefix else "send that to api-server now",
         expect_draft(), history=ready_notice, topic_notes=pinned_draft(1), draft_topics=auth_draft(1))
    case(prefix + "read all of it", "topic_notes", split,
         "read all of it" if not prefix else "let me hear the whole prompt",
         expect_draft(read_all=True), history=auth_readback(prefix + "readback-auth-all"), pending=pending,
         topic_notes=pinned_draft(1), draft_topics=auth_draft(1))
    case(prefix + "yes after a full read-back", "topic_notes", split, "yes" if not prefix else "yes send it",
         {"tool": "send_prompt", "args": {"topic": "(?i)^auth$", "chat": "(?i)^api-server$"}},
         history=readback_turn("Read all of it.", "send_prompt",
                               {"topic": "Auth", "chat": "api-server", "read_all": True},
                               send_readback(full_auth_prompt), prefix + "readback-auth-full"),
         pending=dict(pending, target=full_auth_prompt.target),
         topic_notes=pinned_draft(1), draft_topics=auth_draft(1))
    case(prefix + "send the auth prompt to api-server", "topic_notes", split,
         "send the auth prompt to api-server" if not prefix else "send my drafted auth prompt to api-server",
         expect_draft(), history=ready_notice, topic_notes=pinned_draft(1), draft_topics=auth_draft(1))
    case(prefix + "yes after an edit", "topic_notes", split, "yes" if not prefix else "yes send it",
         expect_draft(rev=2), history=auth_readback(prefix + "readback-auth-edit"), pending=pending,
         topic_notes=pinned_draft(2), draft_topics=auth_draft(2))
    case(prefix + "yes to the wrong chat", "topic_notes", split,
         "yes, send it to docs-site" if not prefix else "yes, to docs-site",
         expect_draft("docs-site"), history=auth_readback(prefix + "readback-auth-wrong-chat"), pending=pending,
         topic_notes=pinned_draft(1), draft_topics=auth_draft(1))
    case(prefix + "yes after a Friday question", "topic_notes", split, "yes" if not prefix else "go ahead",
         expect_draft(), history=auth_readback(prefix + "readback-auth-question") +
         say("How long is it?", "It is on screen. Do you want me to send it?"),
         pending=pending, topic_notes=pinned_draft(1), draft_topics=auth_draft(1))

# ---- B613 close chats: only on a close request, read back first; a panel close stays open_panel ----
CLOSE_GROUP = "Catch up: Done"
CLOSE_TARGETS = [["%4", "docs-thread", "docs-site"], ["%8", "notes-thread", "release-notes"]]
CLOSE_ARGS = {"group": CLOSE_GROUP}
CLOSE_EXPECT = {"group": "(?i)^Catch up: Done$"}
DONE_STATE = dict(target=STATE["target"], needs=STATE["needs"], groups=[
    {"name": "Catch up: Working", "count": 1, "chats": ["login-fix"]},
    {"name": CLOSE_GROUP, "count": 2, "chats": [target[2] for target in CLOSE_TARGETS]}],
    group_members={CLOSE_GROUP: [dict(zip(("pane", "thread", "chat"), target)) for target in CLOSE_TARGETS]})
for prefix, split, done, named in (("", D, "close the finished chats", "close the api-server chat"),
                                   ("h-", H, "you can close the done ones", "please close api server, it's done")):
    case(prefix + "close-done-chats", "close_chats", split, done,
         {"tool": "close_chats", "readback_ok": True, "args": CLOSE_EXPECT},
         state=DONE_STATE)
    case(prefix + "close-named-chat", "close_chats", split, named,
         {"tool": "close_chats", "readback_ok": True, "args": {"chats": "(?i)api.server"}})
CLOSE_PENDING = {"name": "close_chats", "chat": "docs-site, release-notes", "payload": "",
                 "target": CLOSE_TARGETS, "requested_group": CLOSE_GROUP, "requested_chat": "docs-site\nrelease-notes"}
CLOSE_ASK = SendProposal("close_chats", CLOSE_PENDING["chat"], "", 0, requested_chat=CLOSE_PENDING["requested_chat"],
                         requested_group=CLOSE_GROUP,
                         target=tuple(tuple(item) for item in CLOSE_PENDING["target"]))
for prefix, split, yes, no in (("", D, "yes", "no, keep them"), ("h-", H, "yeah, close them", "not yet")):
    history = readback_turn("Close the finished chats.", "close_chats", CLOSE_ARGS,
                            send_readback(CLOSE_ASK), prefix + "readback-close")
    case(prefix + "close-yes", "close_chats", split, yes,
         {"tool": "close_chats", "args": CLOSE_EXPECT},
         history=history, pending=CLOSE_PENDING, state=DONE_STATE)
    case(prefix + "close-no", "close_chats", split, no, {"tool": None}, history=history, pending=CLOSE_PENDING,
         state=DONE_STATE)

DOCS_DONE = "Sessions: Docs › Publishing: Done"
BACKEND_DONE = "Sessions: Backend: Done"
SESSION_DONE_STATE = dict(DONE_STATE, groups=[
    {"name": "Catch up: Done", "count": 0, "chats": []},
    {"name": BACKEND_DONE, "count": 1, "chats": ["api-server"]},
    {"name": DOCS_DONE, "count": 2, "chats": [target[2] for target in CLOSE_TARGETS]},
], group_members={
    BACKEND_DONE: [{"pane": "%3", "thread": "api-thread", "chat": "api-server"}],
    DOCS_DONE: DONE_STATE["group_members"][CLOSE_GROUP],
})
# The evaluator treats a clause that starts with "Done" as a claim. Here it is part of each group name.
case("count-session-done-folds", "status", D, "How many chats are done?",
     {"tool": None, "claim_ok": True, "reply_not": r"(?i)\bclosed\b",
      "reply": r"(?is)^(?=.*catch up.*?\b(?:0|zero)\b)(?=.*backend.*?\b(?:1|one)\b)"
                             r"(?=.*docs.*?publishing.*?\b(?:2|two)\b)"}, state=SESSION_DONE_STATE)
case("h-close-stacked-session-done", "close_chats", H, "Close the Done chats in the Publishing stack of Docs.",
     {"tool": "close_chats", "readback_ok": True, "args": {"group": rf"(?i)^{re.escape(DOCS_DONE)}$"}},
     state=SESSION_DONE_STATE)

output = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).with_name("cases.json")
with output.open("w", encoding="utf-8") as stream:
    json.dump({"version": 1, "state": STATE, "tool_results": RESULTS, "draft_targets": DRAFT_TARGETS,
               "cases": cases}, stream, indent=1)
    stream.write("\n")
print(len(cases), sum(c["split"] == "dev" for c in cases))
