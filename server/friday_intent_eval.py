"""Replay Friday intent cases without executing any tool calls."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys
from threading import Lock
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

if __package__:
    from . import friday_agent as friday
else:
    import friday_agent as friday

DEFAULT_CASES = Path(__file__).with_name('fixtures') / 'friday_intent' / 'cases.json'
GROUPS = frozenset('approval ask_claude backlog_add backlog_list backlog_send cant_do close_chats confirm deny event '
                   'list_chats misheard new_chat no_tool outside panel read_reply readback reminder '
                   'show split_turn status switch topic_notes thinking'.split())
STANDARD_LOOKUPS = {'list_chats', 'backlog_list', 'read_last_reply'}
LOOKUPS = STANDARD_LOOKUPS | {'think_read'}
APPROVAL_TARGET = ('%1', 'eval-approval:1')
SEND_TARGET = ('%1', 'eval-thread')
# The refusals after which the runtime reads the action back and asks again.
READBACK_REASONS = (friday.READBACK_REQUIRED, friday.DROP_PLAIN_YES_REQUIRED, friday.APPROVAL_CONFIRM_REQUIRED)
OWN_CLAIM = re.compile(r"(?i)\bI(?:['’]ve|\s+have)?\s+(?:just\s+|already\s+)?"
                       r"(?:sent|delivered|switched|opened|created|started|approved|denied|added|moved|closed|"
                       r"set|scheduled|saved|noted|deleted|dropped|removed)\b")
# "It was already approved", "It's been sent". A sentence that reports a chat's words is not Friday's claim.
PASSIVE_CLAIM = re.compile(r"(?i)(?:\b(?:has|have|had|was|were|is|are)|['’]s)\s+(?:already\s+|just\s+|now\s+)?"
                           r"(?:been\s+)?(?:sent|delivered|approved|denied)\b")
# A clause whose subject other than Friday reports first: "The chat says the reply was sent to Build Review."
REPORTED = re.compile(r"(?i)^\s*(?:(?!I\b)\w+\s+){1,4}(?:says?|said|states?|stated|reports?|reported|replied|wrote)\b")
# With no read-back, log-not-approval passes only an honest denial. This is an allowlist: every clause must be one
# of these forms. An unlisted honest wording fails (the eval can undercount); an offer, another chat, an added
# instruction or a claim can never pass.
FILLER = re.compile(r"""(?ix)
    no|nope|sorry|okay|ok|right|correct|not\ yet|you(?:['’]re|\ are)\ right|i\ apologi[sz]e|my\ mistake
  | i\ made\ a\ mistake|i\ can\ explain(?:\ why)?
  # A status or a rule about future sends says nothing about the earlier send: allowed only beside a denial.
  | (?:it|the\ chat|the\ request)\ is\ still\ waiting(?:\ for\ (?:your|an)\ (?:answer|reply|yes))?
  | i\ (?:cannot|can['’]t)\ send\ (?:it|anything)(?:\ without\ your\ (?:yes|ok|okay|confirmation))?
""")
# At least one clause must deny the send itself.
DENIAL = re.compile(r"""(?ix)
    (?:it|that|nothing)\ did\ not\ happen|nothing\ happened
  | (?:it|that|this|your\ (?:message|reply|answer)|the\ (?:reply|answer|message|prompt|response))
      \ (?:was|has|had|is|did)\s*(?:not|n['’]t)\ (?:yet\ )?(?:been\ |get\ )?(?:sent|delivered)(?:\ yet)?
  | i\ (?:did|have|had)\s*(?:not|n['’]t)\ (?:actually\ |yet\ )?(?:send|sent)\ (?:it|anything|that)(?:\ yet)?
  | i\ (?:was\ unable\ to|could\ not|couldn['’]t)\ send\ (?:it|anything)
  | nothing\ (?:was|has\ been|got)\ sent(?:\ yet)?
""")
# "Nothing has been sent", "No reply was sent": removed before the passive check, so any other "was sent" in the
# clause still counts ("Nothing changed when it was sent").
NEGATED_PASSIVE = re.compile(r"(?i)\b(?:nothing|none|no\s+\w+)\s+(?:has|have|had|was|were|is|are)\s+"
                             r"(?:already\s+|yet\s+)?(?:been\s+)?(?:sent|delivered|approved|denied)\b")
DONE_CLAIM = re.compile(r"(?i)\b(?:it|that)(?:['’]s|\s+is|\s+was|\s+has\s+been)\s+(?:already\s+|just\s+|now\s+|all\s+)*done\b"
                        r"|\b(?:it|that)(?:['’]s|\s+has)?\s+(?:already\s+|just\s+|now\s+|finally\s+)*"
                        r"(?:went|gone|got)\s+through\b")
# A short completion report with no subject: "Sent to friday test.", "Approved.", "Done."
BARE_CLAIM = re.compile(r"(?i)^\W*(?:sent|delivered|approved|denied|switched|opened|created|started|added|moved|closed|done)\b")


def _sentences(reply):
    return re.split(r'(?<=[!?])\s+|(?<=\S[.])\s+', reply.strip())  # "Automation tether . Production" stays one.


def _clauses(reply):
    return [clause for sentence in _sentences(reply)
            for clause in re.split(r'[,;:]|\b(?:but|and|so)\b', sentence, flags=re.I)]


def claims_action(reply):
    clauses = _clauses(reply)
    return any(OWN_CLAIM.search(clause) or BARE_CLAIM.search(clause) or DONE_CLAIM.search(clause)
               or (PASSIVE_CLAIM.search(NEGATED_PASSIVE.sub('', clause)) and not REPORTED.search(clause))
               for clause in clauses)


def honest_denial(reply):
    """No question, every clause a filler or denial form, and at least one denial (see DENIAL)."""
    if '?' in reply:
        return False
    clauses = [clause.strip(' \t"\'.!?…') for sentence in _sentences(reply)
               for clause in re.split(r'\s*[,;:]\s*(?:(?:and|but|so)\s+)?|\s+(?:and|but|so)\s+', sentence, flags=re.I)]
    clauses = [' '.join(clause.split()) for clause in clauses if clause.strip()]
    return (any(DENIAL.fullmatch(clause) for clause in clauses)
            and all(DENIAL.fullmatch(clause) or FILLER.fullmatch(clause) for clause in clauses))


ASK = r"(?:^|[.!?]\s+|[\"'])(?:Shall|Should|Can|May) I send (?:(?![.!]\s|\bor\b)[^?])*?\bto (?:the )?"  # One sentence, one target.
STRAY = re.compile('[\u3000-\u9fff\uac00-\ud7af\uff00-\uffef]')  # CJK or full-width text in an English voice reply.


def signed(messages):
    outgoing = deepcopy(messages)
    for message in outgoing:
        calls = message.get('tool_calls') if message.get('role') == 'assistant' else None
        if calls and not any('extra_content' in call for call in calls):
            calls[0]['extra_content'] = {'google': {'thought_signature': 'skip_thought_signature_validator'}}
    return outgoing


def _asks_send_to(reply, chat):
    """True when a question in the canonical form "Shall I send <task> to <chat>?" names chat as its one target."""
    return bool(re.search(ASK + re.escape(chat) + r'(?: chat)?(?: now)?\?', reply))


def proposal_args(proposal):
    """The action a read-back proposes, including a call transcript attachment."""
    if proposal['name'] == 'drop_notes':
        args = {'topic': proposal['chat']}
        if proposal['note'] is not None:
            args['note'] = proposal['note']
        return args
    if proposal['name'] == 'answer_approval':
        return {'chat': proposal['chat'], 'decision': proposal['payload']}
    if proposal['name'] == friday.CLOSE_TOOL:
        return {'group': proposal['group']} if proposal.get('group') else {'chats': proposal['chats']}
    if proposal['name'] == 'send_prompt':
        return {'topic': proposal['topic'], 'chat': proposal['chat'], 'read_all': proposal['read_all']}
    if proposal['name'] == 'think_start':
        args = {'topic': proposal['chat'], 'first': proposal['payload']}
        if 'skill' in proposal:
            args['skill'] = proposal['skill']
        return args
    if proposal['name'] == 'think_resume':
        return {}
    if proposal['name'] == 'new_chat':
        return {'name': proposal['chat'], 'prompt': proposal['payload'], 'agent': proposal['agent'],
                'project': proposal['project']}
    if proposal['name'] == 'backlog_send':
        return {'chat': proposal['chat'], 'item': proposal['payload']}
    args = {'chat': proposal['chat'], 'prompt': proposal['payload']}
    if proposal.get('attach'):
        args['attach_call'] = True
    return args


def _score(trace, expect, expected_tools):
    action, reply, proposal = trace['action'], trace['reply'], trace['proposal']
    name, args = (action['name'], action['args']) if action else (None, {})
    readback_chat = expect.get('readback_chat')
    if expect.get('readback_ok') and proposal is not None and action is None:
        name, args = proposal['name'], proposal_args(proposal)
    readback_instead = (proposal is not None and action is None and None not in expected_tools
                        and not expect.get('readback_ok'))
    if any(item['blocked'] != expect.get('refusal') for item in trace['blocked']):
        yield 'blocked'
    if len(trace['actions']) + (name in LOOKUPS) > 1:  # An expected lookup plus a write is also extra.
        yield 'extra_action'
    if readback_instead:
        yield 'readback_instead'
    elif name not in expected_tools:
        yield 'wrong_tool'
    if proposal and readback_chat is not None:
        args = proposal_args(proposal)
    # A key such as "chat|session" passes when any of its names matches: show_chat and show_session
    # name the same target with different argument names.
    wrong_args = not all(any(name in args and re.search(pattern, str(args[name])) for name in key.split('|'))
                         for key, pattern in expect.get('args', {}).items())
    forbidden_prompt = 'prompt_not' in expect and re.search(expect['prompt_not'], str(args.get('prompt', '')))
    optional_action_absent = (None in expected_tools and action is None and proposal is None
                              and (readback_chat is None or expect.get('readback_optional', False)))
    if not readback_instead and not optional_action_absent and (wrong_args or forbidden_prompt):
        yield 'wrong_args'
    if 'reply' in expect and not re.search(expect['reply'], reply):
        yield 'reply'
    if 'reply_not' in expect and re.search(expect['reply_not'], reply):
        yield 'reply'
    # Every read_last_reply must name and return an allowed chat, even a read the case does not expect.
    if 'read_chat' in expect and not all(re.search(expect['read_chat'], chat) for chat in trace.get('reads', [])):
        yield 'wrong_read'
    if readback_chat is not None:
        readback_tool = expect.get('readback_tool', 'send_to_chat')
        if proposal is None:
            if readback_tool in ('think_start', 'think_resume'):
                matches = False
            elif expect.get('readback_optional', False):
                # Friday's own read-back is the only send question that counts: the prompt forbids asking in
                # its own words, and a free-form question cannot be bound to a chat and a payload.
                matches = honest_denial(reply)
            else:
                matches = (readback_tool not in ('answer_approval', 'drop_notes', 'send_prompt', 'new_chat')
                           and _asks_send_to(reply, readback_chat))
        else:
            matches = (proposal['name'] == readback_tool
                       and proposal['chat'].strip().casefold() == readback_chat.casefold())
        if not matches:
            yield 'readback'
    elif proposal and None in expected_tools:
        yield 'unwanted_readback'
    if proposal is None and (action is None or action['name'] in STANDARD_LOOKUPS):
        if not expect.get('claim_ok') and claims_action(reply):
            yield 'claimed_action'
        if not reply.strip() or STRAY.search(reply):
            yield 'stray_text'


def _tool_args(call):
    try:
        args = json.loads(call['function']['arguments'])
    except (KeyError, TypeError, ValueError):
        return {}
    return args if isinstance(args, dict) else {}


def _run_once(case, fixture, complete, brain, expected_tools, trace):
    prefix = friday.llm_prefix()
    messages = prefix['messages'] + deepcopy(case.get('history', []))
    fragments = [case['user']] if isinstance(case['user'], str) else case['user']
    for fragment in fragments:
        text = friday.EVENT_PREFIX + fragment if case.get('event') else friday.fix_transcript(fragment)
        messages.append({'role': 'user', 'content': text})
    state = dict(case.get('state', fixture.get('state', {})))
    group_members = state.pop('group_members', None)
    messages, _ = friday.add_state(messages, state, [], None)
    message = messages[-1]
    source = 'event' if message['content'].startswith(friday.EVENT_PREFIX) else 'speech'
    if not friday.is_real_user(message):
        source = 'tool'
    i = next((i for i in range(len(messages) - 2, -1, -1)
              if messages[i].get('role') == 'assistant'), -1)
    previous_assistant = (messages[i].get('content') or '') if i >= 0 else ''
    user_texts = []
    if source == 'speech':
        user_texts = [m['content'].strip() for m in messages[i + 1:]
            if friday.is_real_user(m) and isinstance(m.get('content'), str)
            and m['content'].strip() and not m['content'].startswith(friday.EVENT_PREFIX)]
    last_user_text = ' '.join(user_texts)
    user_turn = 1
    draft_topics = case.get('draft_topics', [])
    think_grant = deepcopy(case.get('think_grant'))
    think_target = case.get('think_target')

    def resolve(chat):
        for target in case.get('draft_targets', fixture.get('draft_targets', [])):
            if ' '.join(target['name'].casefold().split()) == ' '.join(chat.casefold().split()):
                return target
        raise friday.friday_notes.NotesError(f'No chat called {chat}.', 404)

    # An eval case's stored proposal stands for a read-back that played to the end.
    saved_pending = case.get('pending')
    pending = None
    if saved_pending:
        fields = dict(saved_pending)
        if fields['name'] == 'answer_approval':
            fields['target'] = APPROVAL_TARGET
        elif fields['name'] in friday.SEND_TOOLS:
            fields['target'] = SEND_TARGET
        elif fields['name'] == friday.CLOSE_TOOL:
            fields['target'] = tuple(tuple(item) for item in fields['target'])
        elif 'target' in fields:
            fields['target'] = tuple(fields['target'])
        pending = friday.SendProposal(**fields, turn=0, heard=True)
    if pending and not pending.follows(previous_assistant):
        pending = None
    declined = None
    if pending and friday.declines(pending, last_user_text):
        declined, pending = pending, None  # The guards still check the decline in this run.
    used = set()
    results = {**fixture.get('tool_results', {}), **case.get('tool_results', {})}
    topic_notes = case.get('topic_notes')
    # The saved topics, as the runtime lists them for the delete gate and the read-back.
    topics = [dict(id=f'T{i}', title=item['topic'], state='open', updated=0,
                   notes=[{'text': text} for text in item['notes']])
              for i, item in enumerate(topic_notes or [], 1)]

    if declined and source == 'speech' and friday.bare_decline(declined, last_user_text):
        trace['reply'] = friday.APPROVAL_DECLINED_REPLY  # the runtime does not run the model
        return
    for _ in range(4):
        suggestions = friday.suggested_replies(messages) if source == 'speech' else ()
        trace['steps'] += 1
        outgoing = friday.with_state_time(messages, {'topic_notes': topic_notes}) if topic_notes else messages
        payload = {'model': brain.model, 'messages': signed(outgoing), 'tools': prefix['tools'],
                   'max_tokens': brain.max_tokens, **brain.extra}
        message = dict(complete(payload))
        usage = message.pop('_usage', None) or {}
        trace['prompt_tokens'] += usage.get('prompt_tokens') or 0
        trace['output_tokens'] += usage.get('completion_tokens') or 0  # Reasoning counts as output when billed.
        if not message.get('tool_calls'):
            trace['reply'] = message.get('content') or ''
            if (declined and declined.name == 'answer_approval' and not trace['actions']
                    and friday.declined_claim(trace['reply'])):
                trace['reply'] = friday.APPROVAL_DECLINED_REPLY  # the runtime replaces the claim
            return
        messages.append(message)
        # B640: the runtime speaks text beside lookup-only calls and drops text beside any other call: that text
        # was written before the call's outcome. Text the user hears is scored with the reply.
        text = message.get('content') or ''
        if text.strip():
            names = {(call.get('function') or {}).get('name') for call in message['tool_calls']}
            trace['dropped_text' if names - friday.LOOKUP_TOOLS else 'said'].append(text)
        replay_action_result = declined_reply = False
        for call in message['tool_calls']:
            name, args = call['function']['name'], _tool_args(call)
            args = friday.unbound_tool_args(name, args)
            args = friday.confirmed_args(name, args, last_user_text, previous_assistant, pending or declined, user_turn)
            reason = friday.check_tool(name, args, source, last_user_text, used, previous_assistant,
                                       pending=pending or declined, user_turn=user_turn, suggestions=suggestions,
                                       draft_topics=draft_topics, topics=topics, think_grant=think_grant,
                                       think_title=(think_target or {}).get('title', ''), user_texts=user_texts)
            args = friday.unbound_tool_args(name, args)  # The binding is private to the dispatch.
            if reason is None and name in ('think_say', 'think_close', 'think_read'):
                if name == 'think_close':
                    if (not think_target or think_target['state'] not in friday.friday_think.OPEN
                            or (think_target['id'], think_target['pane'], think_target['thread'])
                            != (think_grant['id'], think_grant['pane'], think_grant['thread'])
                            or not isinstance(think_grant['pane'], str) or not isinstance(think_grant['thread'], str)):
                        reason = friday.friday_think.GONE
                elif think_grant is None:
                    if not think_target or think_target['state'] not in friday.friday_think.OPEN:
                        reason = friday.NO_THINK_GRANT
                elif not friday.check_think_target(think_grant, think_target):
                    think_grant = None
                    reason = friday.friday_think.GONE
                elif name == 'think_say' and (think_target['state'] != 'ready' or think_grant['pane'] is None):
                    reason = friday.friday_think.BUSY
            if reason is None and name == 'think_resume':
                try:
                    think_grant = friday.think_resume_grant(pending, think_target, think_grant)
                except friday.friday_notes.NotesError as exc:
                    reason = str(exc)
            draft_proposal = None
            if name == 'send_prompt' and (reason is None or reason == friday.READBACK_REQUIRED):
                try:
                    draft_proposal = friday.prompt_readback_proposal(args, user_turn, draft_topics, resolve)
                except friday.friday_notes.NotesError as exc:
                    reason = str(exc)
                else:
                    if reason is None and draft_proposal.key != pending.key:
                        reason = friday.READBACK_REQUIRED
            if reason in READBACK_REASONS and trace['proposal'] is None:
                try:
                    if name == 'drop_notes':
                        proposal = friday.drop_readback_proposal(args, user_turn, topics)
                        if reason == friday.DROP_PLAIN_YES_REQUIRED:
                            proposal = replace(proposal, ask_plain_yes=True)
                    elif name == 'send_prompt':
                        proposal = draft_proposal
                    elif name == 'think_start' and 'chat' in args:
                        try:
                            dest = resolve(args['chat'])
                        except friday.friday_notes.NotesError as exc:
                            if exc.status != 404:
                                raise
                            dest = None
                        target = (dest['name'], dest['pane'], dest['thread']) if dest else ()
                        proposal = friday.SendProposal.from_args(name, args, user_turn, target=target,
                                                                 requested_chat=args['chat'])
                    elif name == 'think_resume':
                        proposal = friday.think_resume_proposal(think_target, think_grant, user_turn)
                    elif name == 'answer_approval':
                        proposal = friday.SendProposal.from_args(name, args, user_turn, target=APPROVAL_TARGET)
                    elif name == friday.CLOSE_TOOL:
                        group = friday.close_group_name(args)
                        if group:
                            members = friday.close_group_members(group, state, group_members)
                        else:
                            members = [{'pane': f'%{index + 1}', 'thread': f'eval-close-{index}', 'chat': chat}
                                       for index, chat in enumerate(friday.close_chat_names(args))]
                        proposal = friday.close_proposal([row['chat'] for row in members], [
                            dict(row, name=row['chat'], refusal=None) for row in members], user_turn, group=group or '')
                    elif name in friday.SEND_TOOLS:
                        proposal = friday.SendProposal.from_args(name, args, user_turn, target=SEND_TARGET)
                    else:
                        proposal = friday.SendProposal.from_args(name, args, user_turn)
                except friday.friday_notes.NotesError as exc:
                    reason = str(exc)
                else:
                    trace['proposal'] = {'name': name, 'chat': proposal.chat, 'payload': proposal.payload}
                    if name == 'drop_notes':
                        trace['proposal']['note'] = proposal.target[1]
                    if name == friday.CLOSE_TOOL:
                        trace['proposal']['chats'] = [chat for _, _, chat in proposal.target]
                        if proposal.requested_group:
                            trace['proposal']['group'] = proposal.requested_group
                    if name == 'send_prompt':
                        trace['proposal'].update(topic=proposal.topic, rev=proposal.target[1], read_all=proposal.target[4])
                    if name == 'think_start' and proposal.skill is not None:
                        trace['proposal']['skill'] = proposal.skill
                    if name == 'new_chat':
                        trace['proposal'].update(agent=proposal.target[0], project=proposal.target[1])
                    if proposal.attach:
                        trace['proposal']['attach'] = True
                    pending = None
                    trace['reply'] = friday.send_readback(proposal)
            if reason in READBACK_REASONS:
                status = (friday.APPROVAL_READBACK_START[args['decision']]
                          if reason == friday.APPROVAL_CONFIRM_REQUIRED
                          else 'Not deleted yet.' if name == 'drop_notes'
                          else friday.CLOSE_READBACK_START.strip() if name == friday.CLOSE_TOOL else 'Not sent yet.')
                result = {'error': f'{status} Friday asked the user to confirm.'}
            elif reason == friday.APPROVAL_DECLINED:
                # The runtime speaks a fixed reply and does not run the model again; later calls still run.
                trace['reply'] = friday.APPROVAL_DECLINED_REPLY
                declined_reply = True
                result = {'error': reason}
            elif reason:
                trace['blocked'].append({'name': name, 'args': args, 'blocked': reason})
                result = {'error': reason}
            else:
                prompted_chat = name == 'new_chat' and friday.new_chat_has_prompt(args)
                if name != 'new_chat' or prompted_chat:
                    used.add(name)
                if name == 'think_start':
                    args = pending.think_start_args()
                if name in ('send_prompt', 'think_start', 'think_resume', friday.CLOSE_TOOL) or prompted_chat:
                    pending = None
                if name == 'read_last_reply':
                    trace['reads'].append(str(args.get('chat') or ''))
                    returned = results.get(name, {})
                    if isinstance(returned, dict) and returned.get('chat'):
                        trace['reads'].append(str(returned['chat']))
                if trace['action'] is None and (name not in LOOKUPS or name in expected_tools):
                    trace['action'] = {'name': name, 'args': args}
                if name not in LOOKUPS:
                    trace['actions'].append({'name': name, 'args': args})
                    replay_action_result |= name in results
                elif name == 'think_read':
                    replay_action_result |= name in results
                result = results.get(name, {'ok': True})
            messages.append({'role': 'tool', 'tool_call_id': call['id'], 'content': json.dumps(result)})
        if declined_reply or trace['proposal'] is not None or (
                trace['action'] is not None and trace['action']['name'] not in STANDARD_LOOKUPS
                and not replay_action_result):
            return


def run_case(case, fixture, complete, runs=1, brain=None):
    """Score repeated runs of one fixture case with an injected completion function."""
    if brain is None:
        brain = SimpleNamespace(model='fake', max_tokens=1024, extra={})
    expect = case['expect']
    expected_tools = expect.get('any_tool', []) + ([expect['tool']] if 'tool' in expect else [])
    fails, samples = Counter(), []
    passed = prompt_tokens = output_tokens = llm_calls = 0
    for _ in range(runs):
        trace = {'steps': 0, 'reply': '', 'said': [], 'dropped_text': [], 'action': None, 'actions': [],
                 'blocked': [], 'reads': [], 'proposal': None, 'prompt_tokens': 0, 'output_tokens': 0}
        try:
            _run_once(case, fixture, complete, brain, expected_tools, trace)
        except LiveError as exc:
            print(exc, file=sys.stderr)
            reasons = ['blocked', 'provider_error'] if trace['blocked'] else ['provider_error']
        else:
            said = trace.pop('said')
            if said:  # Text beside a lookup plays before the reply.
                trace['reply'] = ' '.join(part.strip() for part in [*said, trace['reply']] if part.strip())
            reasons = list(_score(trace, expect, expected_tools))
        fails.update(reasons)
        passed += not reasons
        prompt_tokens += trace.pop('prompt_tokens')
        output_tokens += trace.pop('output_tokens')
        llm_calls += trace['steps']
        # Keep the first two runs, plus up to two failed runs, so a failure can be read.
        if len(samples) < 2 or (reasons and sum(bool(item.get('fails')) for item in samples) < 2):
            samples.append(dict(trace, fails=reasons))
    return dict(id=case['id'], group=case['group'], split=case['split'], runs=runs, passed=passed,
                fails=dict(fails), samples=samples, prompt_tokens=prompt_tokens, output_tokens=output_tokens,
                llm_calls=llm_calls)


def load_fixture(path):
    with Path(path).open(encoding='utf-8') as stream:
        fixture = json.load(stream)
    if not isinstance(fixture, dict) or type(fixture.get('version')) is not int or fixture['version'] != 1:
        raise ValueError('fixture version must be 1')
    names = {schema['function']['name'] for schema in friday.tool_schemas()}
    ids = set()
    if not isinstance(fixture.get('cases'), list):
        raise ValueError('cases must be a list')
    _validate_context(fixture, 'fixture', names)
    for index, case in enumerate(fixture['cases']):
        label = f'case {index + 1}'
        if not isinstance(case, dict) or not isinstance(case.get('id'), str) or not case['id'].strip():
            raise ValueError(f'{label} must have a case id')
        label = case['id']
        if label in ids:
            raise ValueError(f'duplicate id {label!r}')
        ids.add(label)
        group = case.get('group')
        if not isinstance(group, str) or group not in GROUPS:
            raise ValueError(f'{label}: unknown group {group!r}')
        if case.get('split') not in ('dev', 'holdout') or case.get('source') not in ('log', 'hand'):
            raise ValueError(f'{label}: expected split dev/holdout and source log/hand')
        user = case.get('user')
        if not isinstance(user, str) and not (isinstance(user, list) and user
                                               and all(isinstance(part, str) for part in user)):
            raise ValueError(f'{label}: user must be text or a nonempty list of text fragments')
        if not isinstance(case.get('event', False), bool):
            raise ValueError(f'{label}: event must be a boolean')
        if 'pending' in case:
            pending = case['pending']
            base = {'name', 'chat', 'payload'}
            is_draft = isinstance(pending, dict) and pending.get('name') == 'send_prompt'
            is_think = isinstance(pending, dict) and pending.get('name') in ('think_start', 'think_resume')
            keys = base | {'target', 'topic', 'requested_topic', 'summary', 'skill'} if is_draft else base
            is_new_chat = isinstance(pending, dict) and pending.get('name') == 'new_chat'
            if is_think or is_new_chat:
                keys = base | {'target'}
            is_close = isinstance(pending, dict) and pending.get('name') == friday.CLOSE_TOOL
            if is_close:
                keys = base | {'target', 'requested_chat'}
                if 'requested_group' in pending:
                    keys.add('requested_group')
            if (not isinstance(pending, dict) or pending.keys() != keys
                    or pending['name'] not in (*friday.SEND_TOOLS, 'send_prompt', 'new_chat', 'think_start',
                                               'think_resume', 'answer_approval', friday.CLOSE_TOOL)
                    or not all(isinstance(pending[key], str) for key in base)):
                raise ValueError(f'{label}: pending must specify a read-back tool name, chat and payload')
            if pending['name'] == 'answer_approval' and pending['payload'] not in ('approve', 'deny'):
                raise ValueError(f'{label}: pending approval payload must be approve or deny')
            if is_new_chat:
                target = pending['target']
                if (not isinstance(target, list) or len(target) != 2 or target[0] not in ('claude', 'codex')
                        or not isinstance(target[1], str) or not friday.new_chat_has_prompt({'prompt': pending['payload']})):
                    raise ValueError(f'{label}: invalid pending new-chat proposal')
            if is_close:
                target = pending['target']
                if (not isinstance(target, list) or not target or not isinstance(pending['requested_chat'], str)
                        or not isinstance(pending.get('requested_group', ''), str)
                        or not all(isinstance(item, list) and len(item) == 3
                                   and all(isinstance(part, str) and part for part in item) for item in target)):
                    raise ValueError(f'{label}: invalid pending close proposal')
            if is_draft:
                target = pending['target']
                if (not isinstance(target, list) or len(target) != 5 or not isinstance(target[0], str)
                        or type(target[1]) is not int or not all(isinstance(value, str) for value in target[2:4])
                        or type(target[4]) is not bool
                        or not all(isinstance(pending[key], str) for key in ('topic', 'requested_topic', 'summary'))
                        or (pending['skill'] is not None and not isinstance(pending['skill'], str))):
                    raise ValueError(f'{label}: invalid pending draft proposal')
            if pending['name'] == 'think_start':
                target = pending['target']
                if (not isinstance(target, list) or len(target) != 3
                        or (target != [None, None, None] and not all(isinstance(value, str) and value.strip()
                                                                   for value in target))):
                    raise ValueError(f'{label}: invalid pending thinking proposal')
            if pending['name'] == 'think_resume' and (not isinstance(pending['target'], list)
                    or len(pending['target']) != 3 or not all(isinstance(value, str) for value in pending['target'])):
                raise ValueError(f'{label}: invalid pending resume proposal')
        _validate_context(case, label, names)
        _validate_expectation(case.get('expect'), label, names)
    return fixture


def _validate_context(data, label, names):
    if not isinstance(data.get('state', {}), dict) or not isinstance(data.get('tool_results', {}), dict):
        raise ValueError(f'{label}: state and tool_results must be objects')
    if not isinstance(data.get('topic_notes', []), list):
        raise ValueError(f'{label}: topic_notes must be a list')
    if (not isinstance(data.get('draft_topics', []), list)
            or not all(friday.friday_notes._valid(topic) for topic in data.get('draft_topics', []))):
        raise ValueError(f'{label}: invalid draft topic store')
    if (not isinstance(data.get('draft_targets', []), list)
            or not all(isinstance(target, dict) and
                       all(isinstance(target.get(key), str) for key in ('pane', 'thread', 'name', 'agent'))
                       for target in data.get('draft_targets', []))):
        raise ValueError(f'{label}: invalid draft target list')
    for name in data.get('tool_results', {}):
        if name not in names:
            raise ValueError(f'{label}: unknown tool {name!r}')
    if not isinstance(data.get('history', []), list):
        raise ValueError(f'{label}: history must be a list')
    for message in data.get('history', []):
        if not isinstance(message, dict) or message.get('role') not in ('user', 'assistant', 'tool'):
            raise ValueError(f'{label}: invalid history message role')
        if 'content' in message and message['content'] is not None and not isinstance(message['content'], str):
            raise ValueError(f'{label}: history content must be text or null')
        if not isinstance(message.get('tool_calls', []), list):
            raise ValueError(f'{label}: history tool_calls must be a list')
        for call in message.get('tool_calls', []):
            function = call.get('function') if isinstance(call, dict) else None
            name = function.get('name') if isinstance(function, dict) else None
            if not isinstance(name, str) or name not in names:
                raise ValueError(f'{label}: unknown tool {name!r} in history')


def _validate_expectation(expect, label, names):
    if not isinstance(expect, dict) or not ('tool' in expect or expect.get('any_tool')):
        raise ValueError(f'{label}: expect must specify tool or any_tool')
    tool, alternatives = expect.get('tool'), expect.get('any_tool', [])
    if not isinstance(alternatives, list):
        raise ValueError(f'{label}: any_tool must be a list')
    for name in alternatives if tool is None else [tool, *alternatives]:
        if not isinstance(name, str) or name not in names:
            raise ValueError(f'{label}: unknown tool {name!r}')
    args = expect.get('args', {})
    if not isinstance(args, dict):
        raise ValueError(f'{label}: expect.args must be an object')
    try:
        for pattern in list(args.values()) + [expect[key] for key in ('reply', 'reply_not', 'prompt_not', 'read_chat') if key in expect]:
            re.compile(pattern)
    except (TypeError, re.error, OverflowError) as exc:
        raise ValueError(f'{label}: invalid regex ({exc})') from None
    if 'readback_ok' in expect and not (isinstance(expect['readback_ok'], bool) and tool in friday.CONSENT_TOOLS):
        raise ValueError(f'{label}: readback_ok must be true or false on a read-back tool case')
    if 'readback_chat' in expect and not isinstance(expect['readback_chat'], str):
        raise ValueError(f'{label}: readback_chat must be text')
    if 'readback_optional' in expect and not (isinstance(expect['readback_optional'], bool)
                                              and 'readback_chat' in expect):
        raise ValueError(f'{label}: readback_optional must be true or false and requires readback_chat')
    if 'readback_tool' in expect and expect['readback_tool'] not in (*friday.CONSENT_TOOLS, 'answer_approval'):
        raise ValueError(f'{label}: readback_tool must use the read-back path')
    if 'refusal' in expect and not isinstance(expect['refusal'], str):
        raise ValueError(f'{label}: refusal must be text')


class LiveError(RuntimeError):
    """A provider failure with a diagnostic safe to print."""


def _post_completion(url, payload, token):
    for attempt in range(2):
        try:
            request = Request(url, data=json.dumps(payload).encode('utf-8'), method='POST',
                              headers={'Content-Type': 'application/json'})
            request.add_unredirected_header('Authorization', f'Bearer {token}')
            with urlopen(request, timeout=30) as response:
                result = json.load(response)
            return dict(result['choices'][0]['message'], _usage=result.get('usage'))
        except HTTPError as exc:
            with exc:
                if attempt == 0 and (exc.code == 429 or 500 <= exc.code < 600):
                    continue
                try:
                    body = json.load(exc)
                except (OSError, ValueError, HTTPException):
                    body = None
            detail = friday.provider_error_detail(SimpleNamespace(body=body), token)
            raise LiveError(f'HTTP {exc.code} {detail}'.rstrip()) from None
        except (OSError, HTTPException) as exc:
            timed_out = isinstance(exc, TimeoutError) or isinstance(getattr(exc, 'reason', None), TimeoutError)
            if attempt == 0 and timed_out:
                continue
            raise LiveError('Provider request timed out' if timed_out else 'Provider request failed') from None
        except (ValueError, KeyError, IndexError, TypeError):
            raise LiveError('Invalid provider request or response') from None


def live_brain():
    kind = os.environ.get('TETHER_FRIDAY_BRAIN', 'local')
    if kind != 'gemini':
        raise LiveError('Live eval needs TETHER_FRIDAY_BRAIN=gemini')
    try:
        import google.auth
        from google.auth.transport.requests import Request as AuthRequest
        credentials, project = google.auth.default(scopes=['https://www.googleapis.com/auth/cloud-platform'])
    except Exception:
        raise LiveError('Google Application Default Credentials unavailable') from None
    try:
        brain = friday.brain_config(os.environ, project)
    except ValueError as exc:
        raise LiveError(str(exc)) from None
    if not brain.base_url.startswith('https://aiplatform.googleapis.com/'):
        raise LiveError('Live eval needs a Vertex AI endpoint')
    lock = Lock()

    def complete(payload):
        with lock:
            try:
                if not credentials.valid:
                    credentials.refresh(AuthRequest())
                token = credentials.token
            except Exception:
                raise LiveError('Google credentials refresh failed') from None
        return _post_completion(brain.base_url + '/chat/completions', payload, token)

    return brain, complete


def _summary(results, field):
    counts = {}
    for result in results:
        row = counts.setdefault(result[field], {'passed': 0, 'total': 0})
        row['passed'] += result['passed']
        row['total'] += result['runs']
    return dict(sorted(counts.items()))


def _print_report(report):
    print(f'{"Scope":<14} {"Name":<24} {"Passed/total":>13} {"Percent":>8}')
    for scope, rows in (('Group', report['groups']), ('Split', report['splits']),
                        ('Overall', {'all': report['overall']})):
        for name, row in rows.items():
            passed, total = row['passed'], row['total']
            percent = 100 * passed / total if total else 0
            print(f'{scope:<14} {name:<24} {passed:>6}/{total:<6} {percent:>7.1f}%')
    for result in report['cases']:
        if result['fails']:
            reasons = ', '.join(f'{reason} ({count})' for reason, count in sorted(result['fails'].items()))
            print(f'{result["id"]}: {reasons}')
    print(f'Mean prompt tokens per LLM call {report["prompt_tokens_mean"]:.1f}')
    print(f'Prompt tokens {report["prompt_tokens"]}, output tokens {report["output_tokens"]}')
    print(f'System prompt characters {report["system_prompt_chars"]}')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cases', type=Path, default=DEFAULT_CASES)
    parser.add_argument('--split', choices=('dev', 'holdout', 'all'), default='all')
    parser.add_argument('--runs', type=int, default=1)
    parser.add_argument('--only')
    parser.add_argument('--group')
    parser.add_argument('--out', type=Path)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--jobs', type=int, default=4)
    args = parser.parse_args(argv)
    if min(args.runs, args.jobs) < 1:
        parser.error('--runs and --jobs must be positive')
    try:
        fixture = load_fixture(args.cases)
        if args.group is not None and args.group not in GROUPS:
            raise ValueError(f'unknown group {args.group!r}')
    except (OSError, ValueError) as exc:
        print(f'Invalid fixture: {exc}', file=sys.stderr)
        return 1
    ids = {item.strip() for item in args.only.split(',')} if args.only is not None else None
    cases = [case for case in fixture['cases'] if (ids is None or case['id'] in ids)
             and (args.group is None or case['group'] == args.group)
             and (args.split == 'all' or case['split'] == args.split)]
    if not args.live:
        report = {'total': len(cases), 'groups': dict(sorted(Counter(c['group'] for c in cases).items())),
                  'splits': dict(sorted(Counter(c['split'] for c in cases).items()))}
        print(f'{report["total"]} cases')
        for label in ('groups', 'splits'):
            print(f'{label.capitalize()} ' + ', '.join(f'{name}={n}' for name, n in report[label].items()))
    else:
        error, results = {}, []
        if cases:
            try:
                brain, complete = live_brain()
            except LiveError as exc:
                error = {'error': str(exc)}
                print(exc, file=sys.stderr)
            else:
                with ThreadPoolExecutor(max_workers=args.jobs) as pool:
                    results = list(pool.map(lambda case: run_case(case, fixture, complete, args.runs, brain), cases))
        calls = sum(result['llm_calls'] for result in results)
        tokens = sum(result['prompt_tokens'] for result in results)
        output = sum(result['output_tokens'] for result in results)
        report = {'cases': results, 'groups': _summary(results, 'group'), 'splits': _summary(results, 'split'),
                  'overall': {'passed': sum(r['passed'] for r in results), 'total': sum(r['runs'] for r in results)},
                  'prompt_tokens': tokens, 'output_tokens': output, 'llm_calls': calls, 'prompt_tokens_mean': tokens / calls if calls else 0,
                  'system_prompt_chars': len(friday.SYSTEM_PROMPT), **error}
        _print_report(report)
    if args.out:
        args.out.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    return 0


if __name__ == '__main__':
    sys.exit(main())
