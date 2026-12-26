"""Run one gated Teams call and bind its actions to live Tether asks."""
from collections import Counter, deque
from datetime import datetime
from http.client import HTTPConnection, HTTPException
import json
import os
import re
import threading
import time

from briskbot_calls import BotError, TONE_KEYS
from call_audio import FIXED, MAX_RECORDING, MAX_SPEECH_TEXT, MAX_WAV, read_pcm
import push
import tether_zone
from urgent_call import DND_MAX, CallRefused

POLL_INTERVAL = 0.5
CALL_SECONDS = 15 * 60
GATE_SECONDS = 150
GATE_REPEAT = 15
# A ring-out reaches voicemail after 34 s or more. A tapped Decline reaches it sooner, with subcode 5002.
DECLINE_SECONDS = 25
DECLINED = 5002
# A request that starts just before a deadline still needs time for the network.
MIN_TIMEOUT = 5
PIN_SECONDS = 20
APPROVAL_SECONDS = 30
# Delayed keypad tones can pass approval until BriskBot supplies receive timestamps.
PHONE_APPROVALS = False
STOP_TONES = ['#', '0', '1', '2', '3', '5', '9']
RECORD = dict(maxSeconds=60, initialSilence=5, maxSilence=2, stopTones=STOP_TONES, playBeep=True)
KEY_ACTION = {'0': 'stop', '1': 'next', '2': 'snooze', '3': 'repeat', '5': 'approve', '9': 'deny'}
YES = re.compile(r"\s*(yes|yeah|yep|send( it)?|correct|ok(ay)?)\s*[.!]?\s*", re.I)
SENTENCE = re.compile(r'(?<=[.!?])\s+')
TEST_ASK = dict(id='test', pane='', thread=None, call='This is a test call from Tether.')


class WorkerError(Exception):
    pass


class CallEnded(Exception):
    pass


class WorkerClient:
    """The core process only sees the loopback protocol."""
    def _request(self, route, payload=None, *, timeout=10, wav=False):
        data = payload
        kind = 'audio/wav' if isinstance(payload, bytes) else 'application/json'
        if kind == 'application/json' and payload is not None:
            data = json.dumps(payload).encode()
        limit = MAX_WAV - 1 if wav else 128 * 1024
        http = None
        try:
            http = HTTPConnection('127.0.0.1', int(os.environ.get('TETHER_CALL_WORKER_PORT', '7688')), timeout=timeout)
            http.request('GET' if data is None else 'POST', route, data, {'Content-Type': kind})
            response = http.getresponse()
            if response.status != 200:
                raise WorkerError()
            body = response.read(limit + 1)
            if len(body) > limit:
                raise WorkerError()
            if wav:
                if not read_pcm(body, limit):
                    raise WorkerError()
                return body
            return json.loads(body)
        except (ValueError, OSError, HTTPException, RecursionError) as exc:
            raise WorkerError() from exc
        finally:
            if http is not None:
                http.close()

    def health(self):
        return self._request('/health') == {'ok': True}

    def fixed(self, name):
        return self._request(f'/fixed/{name}.wav', wav=True)

    def speak(self, text, *, timeout=30):
        return self._request('/speak', {'text': text}, wav=True, timeout=timeout)

    def transcribe(self, audio, *, timeout=20):
        result = self._request('/transcribe', audio, timeout=timeout)
        if not isinstance(result, dict) or not isinstance(result.get('text'), str):
            raise WorkerError()
        return result['text']

    def decide(self, body, *, timeout=10):
        result = self._request('/decide', body, timeout=timeout)
        if not isinstance(result, dict) or not isinstance(result.get('action'), str):
            raise WorkerError()
        return result


def speech_parts(text):
    """Split long speech at sentences, then at word boundaries for oversized sentences."""
    if len(text) <= MAX_SPEECH_TEXT:
        yield text
        return
    for sentence in SENTENCE.split(text):
        while len(sentence) > MAX_SPEECH_TEXT:
            cut = sentence.rfind(' ', 1, MAX_SPEECH_TEXT + 1)
            cut = cut if cut > 0 else MAX_SPEECH_TEXT
            yield sentence[:cut]
            sentence = sentence[cut:].lstrip()
        if sentence:
            yield sentence


def context_sentence(reply):
    for line in reply.splitlines():
        line = line.strip()
        marker = line.lstrip('-•> ').replace('*', '').replace('`', '')
        if line and not re.match(r'(?:Urgent|Needs you):', marker, re.I):
            return SENTENCE.split(line, maxsplit=1)[0][:200]
    return ''


def sentence(text):
    return text if text.endswith(('.', '?', '!')) else text + '.'


def ask_line(ask):
    return ask['call'] if 'call' in ask else ask['next']


class Driver:
    def __init__(self, bot, worker, planner, attention, pins, *, clock=time.time, pane_state, send_reply,
                 approve, summary, log, monotonic=time.monotonic, poll=None, pause=time.sleep):
        self.bot, self.worker, self.planner, self.attention, self.pins = bot, worker, planner, attention, pins
        self.clock, self.monotonic, self.pause = clock, monotonic, pause
        self.poll = poll or (lambda call_id, after, timeout: bot.request('events', call_id, after=after, timeout=timeout))
        self.pane_state, self.send_reply, self.approve, self.summary, self.log = pane_state, send_reply, approve, summary, log
        self.lock = threading.Lock()
        self.active = None

    def place(self, agenda):
        return self._place(agenda, test=False)

    def test_call(self):
        return self._place([TEST_ASK], test=True)

    def _place(self, agenda, *, test):
        with self.lock:
            if self.active is not None or (test and self.planner.status()['live']):
                raise CallRefused('A call is already live')
            try:
                if not self.worker.health():
                    raise WorkerError()
                fixed = {key: self.worker.fixed(key) for key in FIXED}
                if not all(fixed.values()):
                    raise WorkerError()
            except Exception:
                raise CallRefused('speech worker unavailable') from None
            if not self.planner.may_ring(self.clock(), ignore_mode=test):
                raise CallRefused('paused')
            if not test:
                reserved = {ask['id'] for ask in agenda}
                if not any(ask['id'] in reserved and not (ask['opened'] or ask['snoozed'] or ask['later'])
                           for ask in self.attention.call_candidates(self.clock())):
                    raise CallRefused('asks gone')
            try:
                call_id = self.bot.create()
            except BotError as exc:
                reason = f'BriskBot HTTP {exc.status}' if exc.status else 'BriskBot call failed'
                raise CallRefused(reason) from None
            session = Session(self, call_id, agenda, fixed, test)
            self.active = session
            try:
                threading.Thread(target=self._run, args=(session,), daemon=True, name='urgent-call').start()
            except RuntimeError:
                self.active = None
                session.hangup()
                raise CallRefused('Call session could not start') from None
            return call_id

    def _run(self, session):
        try:
            session.run()
        finally:
            with self.lock:
                self.active = None

    def recover(self):
        live = self.planner.status()['live']
        if live and not self.planner.is_pending(live):
            try:
                self.bot.request('hangup', live)
            except (BotError, CallRefused) as exc:
                self.log('bot_error', call_id=live, status=getattr(exc, 'status', None))
        self.planner.lose_live()


class Session:
    def __init__(self, driver, call_id, agenda, fixed, test):
        self.driver, self.call_id, self.fixed, self.test = driver, call_id, fixed, test
        self.urgent = {ask['id']: ask for ask in agenda}
        self.agenda_ids = set(self.urgent)
        self.seen = set()
        self.other = deque()
        self.offered = False
        self.started = driver.monotonic()
        self.deadline = self.started + 60
        self.established = None
        self.terminated = False
        self.subcode = None
        self.answered = False
        self.told = []
        self.seq = 0
        self.events = deque()
        self.last_tone = None
        self.poll_at = self.started
        self.last_prompt = ''
        self.close_names = {}
        self.counts = Counter()
        self.snoozes = Counter()
        self.dnd_until = None
        self.voicemail = None

    def log(self, event, **fields):
        self.driver.log(event, call_id=self.call_id, **fields)

    def _event(self, until):
        deadline = min(until, self.deadline)
        while not self.terminated and self.driver.monotonic() < deadline:
            if self.events:
                event = self.events.popleft()
                if event.get('state') == 'terminated':
                    self.terminated = True
                    result = event.get('resultInfo') or {}
                    self.subcode = result.get('subcode', self.subcode)
                if event.get('state') == 'established' and self.established is None:
                    self.established = self.driver.monotonic()
                    self.deadline = self.established + CALL_SECONDS
                tone = event.get('toneInfo') or {}
                index = tone.get('sequenceId')
                if type(index) is int:
                    if self.last_tone is not None and index <= self.last_tone:
                        self.log('stale_tone')
                    else:
                        self.last_tone = index
                        return event, TONE_KEYS.get(tone.get('tone'))
                return event, None
            now = self.driver.monotonic()
            if now < self.poll_at:
                self.driver.pause(min(self.poll_at, deadline) - now)
                continue
            batch = self.driver.poll(self.call_id, self.seq, min(10, max(MIN_TIMEOUT, deadline - now)))
            events, seq = batch.get('events'), batch.get('seq')
            if not isinstance(events, list) or type(seq) is not int or seq < self.seq:
                raise BotError()
            for event in events:
                if not isinstance(event, dict) or type(event.get('seq')) is not int:
                    raise BotError()
                if self.seq < event['seq'] <= seq:
                    self.events.append(event)
            self.seq = seq
            if batch.get('state') in ('established', 'terminated') and not any(
                    event.get('state') == batch['state'] for event in self.events):
                self.events.append({'state': batch['state']})
            self.poll_at = now + POLL_INTERVAL
        return None, None

    def _check(self):
        if self.terminated or self.driver.monotonic() >= self.deadline:
            raise CallEnded()
        # A later event in the same callback batch can close the call before any side effect.
        ended = next((event for event in self.events if event.get('state') == 'terminated'), None)
        if ended is not None:
            self.terminated = True
            self.subcode = (ended.get('resultInfo') or {}).get('subcode')
            raise CallEnded()

    def _timeout(self, limit):
        self._check()
        return min(limit, max(MIN_TIMEOUT, self.deadline - self.driver.monotonic()))

    def _request(self, action, payload=None):
        return self.driver.bot.request(action, self.call_id, payload=payload, timeout=self._timeout(10))

    def _start_op(self, action, payload):
        operation = (self._request(action, payload) or {}).get('op')
        if not operation:
            raise BotError()
        return operation

    def _finish_op(self, op, until, on_key=None):
        while True:
            event, key = self._event(until)
            if key and on_key:
                on_key(key)
            if event is None or self.terminated:
                self._check()
                raise BotError()
            if event.get('clientContext') == op:
                if event.get('opStatus') == 'completed':
                    return event
                if event.get('opStatus') == 'failed':
                    raise BotError((event.get('resultInfo') or {}).get('code'))

    def _play(self, wav, on_key=None):
        self._finish_op(self._start_op('play', wav), self.driver.monotonic() + 70, on_key)

    def _fixed(self, name):
        self._play(self.fixed[name])

    def _utter(self, text):
        for part in speech_parts(text):
            self._play(self.driver.worker.speak(part, timeout=self._timeout(30)))

    def _prompt(self, text):
        self.last_prompt = text
        self._utter(text)

    def _key(self, allowed, until, *, after=None):
        while True:
            event, key = self._event(until)
            if self.terminated:
                raise CallEnded()
            if event is None:
                return None
            if key is not None and key in allowed and (after is None or event['toneInfo']['sequenceId'] > after):
                return key

    def _render_voicemail(self):
        """Render ahead, beside the ring: speech takes seconds and voicemail ends the call after about 34 s."""
        try:
            ask, text = TEST_ASK, 'This was a Tether test call.'
            if not self.test:
                for ask in list(self.urgent.values()):
                    state = self._state(ask)
                    if state is not None and self._current(ask):
                        text = f'From {state["name"]}: {sentence(ask_line(ask))}'
                        break
                else:
                    return
            self.voicemail = ask, self.driver.worker.speak(next(speech_parts(text)), timeout=30)
        except Exception as exc:
            self.log('voicemail_error', error=type(exc).__name__)

    def _voicemail_message(self):
        """Return the rendered question once, if it still waits."""
        if self.voicemail is None:
            return None
        (ask, wav), self.voicemail = self.voicemail, None
        try:
            if not self.test and (self._state(ask) is None or not self._current(ask)):
                return None
        except Exception as exc:
            self.log('voicemail_error', error=type(exc).__name__)
            return None
        self.log('voicemail', ask=ask['id'])
        return wav

    def _gate(self):
        while self.established is None:
            event, _ = self._event(self.deadline)
            if event is None or self.terminated:
                raise CallEnded()
        self._request('tones')
        expires = self.established + GATE_SECONDS
        chosen = None
        played = False

        def choose(key):
            nonlocal chosen
            self.answered = True
            if chosen is None and key != '*':
                chosen = key

        call_deadline, self.deadline = self.deadline, expires
        try:
            while self.driver.monotonic() < expires:
                repeat = self.driver.monotonic() + GATE_REPEAT
                # Voicemail records only after its greeting, so the first play is always the gate.
                message = self._voicemail_message() if played else None
                self._play(message or self.fixed['gate'], choose)
                played = True
                while chosen is None and (key := self._key(TONE_KEYS.values(), min(repeat, expires))):
                    choose(key)
                if chosen is not None:
                    return chosen not in ('#', '0')
            return False
        finally:
            self.deadline = call_deadline

    def _listen(self):
        pressed = []

        def capture(key):
            if not pressed and key in STOP_TONES:
                pressed.append(key)

        op = self._start_op('record', RECORD)
        event = self._finish_op(op, self.driver.monotonic() + 130, capture)
        self._check()
        subcode = (event.get('resultInfo') or {}).get('subcode')
        fields = dict(stopped='silence', subcode=subcode)
        if subcode == 8514:
            # A late tone callback must still match the record that the keypad stopped.
            key = pressed[0] if pressed else self._key(STOP_TONES, self.driver.monotonic() + 1)
            fields.update(stopped='key', key=key)
            if key != '#':
                self.log('recorded', **fields)
                return key, ''
        moment = self._start_op('play', self.fixed['moment'])
        text = ''
        started = self.driver.monotonic()
        try:
            if event.get('recordingLocation') or event.get('recordingAccessToken'):
                if subcode != 8514:
                    fields['stopped'] = 'speech'
                audio = self.driver.bot.recording(event, timeout=self._timeout(10))
                try:
                    if len(audio) > MAX_RECORDING:
                        raise WorkerError()
                    text = self.driver.worker.transcribe(audio, timeout=self._timeout(20))
                finally:
                    del audio
            self.log('recorded', latency_ms=round((self.driver.monotonic() - started) * 1000),
                     heard=bool(text.strip()), **fields)
        finally:
            # Finish the wait cue even if STT fails. Graph plays the failure cue next.
            self._finish_op(moment, started + 30)
        return None, text

    def _refresh(self):
        if self.test:
            return
        live = self.driver.planner.live_agenda()
        self.agenda_ids.update(live)
        if any(ask_id not in self.urgent and ask_id not in self.seen for ask_id in live):
            candidates = {ask['id']: ask for ask in self.driver.attention.call_candidates(self.driver.clock())}
            self.urgent.update((ask_id, candidates[ask_id]) for ask_id in live
                               if ask_id in candidates and ask_id not in self.urgent and ask_id not in self.seen)

    def _waiting(self):
        self._refresh()
        return [ask for ask in self.driver.attention.waiting()
                if ask['id'] not in self.agenda_ids and ask['id'] not in self.seen]

    def _state(self, ask):
        return self.driver.pane_state(ask['pane'], ask['thread'])

    def _closed(self, ask):
        name = self.close_names.get(ask['id'], ask['pane'])
        self._utter(f'{name} closed.')

    def _current(self, ask):
        current = self.driver.attention.ask(ask['pane'], ask['thread'])
        return (current and current['id'] == ask['id'] and not current.get('later')
                and (current.get('snoozed_until') or 0) <= self.driver.clock())

    def _opening(self, ask):
        state = {'name': 'Tether', 'last_reply': ''} if self.test else self._state(ask)
        if state is None:
            self._closed(ask)
            return None
        if not self.test and not self._current(ask):
            return None
        tab = state['name']
        self.close_names[ask['id']] = tab
        line = ask_line(ask)
        reply = state.get('last_reply') or ''
        context = '' if self.test else context_sentence(reply)
        opening = f'From {tab}: {sentence(line)}'
        if self.test:
            opening += ' Say a few words, then press hash, and I will repeat them.'
        else:
            if context:
                opening += f' {sentence(context)}'
            opening += " Say your answer, then press hash. Or say 'more' for details."
            more = len(self.urgent) + len(self.other)
            if more:
                opening += f' And {more} more after this.'
        self._prompt(opening)
        self.told.append(ask['id'])
        return dict(tab=tab, urgent=line, context=context, last_reply=reply[:20000])

    def _decide(self, transcript, topic, phase='turn'):
        self._check()
        body = dict(topic, transcript=transcript, phase=phase, other_asks=len(self._waiting()))
        return self.driver.worker.decide(body, timeout=self._timeout(10))

    def _answer(self, ask, text):
        self._utter(f"Send: '{text}'? Say yes, then press hash. Or press 1.")
        key, transcript = self._listen()
        if key == '0':
            return 'stop'
        if key != '1' and (key is not None or not YES.fullmatch(transcript)):
            self._utter('Not sent.')
            return None
        self._check()
        result = self.driver.send_reply(ask['pane'], ask['thread'], ask['id'], text)
        if result.get('uncertain'):
            self.counts['unconfirmed'] += 1
            self._utter('Maybe sent. Tether pressed Enter but could not confirm it. Check the tab before you answer again.')
            return None
        if result.get('result') in ('sent', 'sent_busy'):
            self.counts['answered'] += 1
            self._utter('Sent.')
            return 'answered'
        self._utter(f'Not sent: {sentence(result.get("reason") or "the tab did not take it")}')
        return None

    def _approval(self, ask):
        state = self._state(ask)
        if state is None:
            self._closed(ask)
            return 'skipped'
        approval = state.get('approval')
        approval_id = push.quick_approval(approval)
        details = push.approval_summary(approval.get('text')) if approval_id else ''
        if not details:
            self._utter('This one needs the tab.')
            return None
        self._utter(details)
        if PHONE_APPROVALS:
            self._fixed('approve')
            keys = '590#'
        else:
            self._utter('To approve, use Tether. Press 9 to deny, or press 0 to end.')
            keys = '90#'
        approval_mark = self.last_tone
        key = self._key(keys, self.driver.monotonic() + APPROVAL_SECONDS, after=approval_mark)
        if key in (None, '0', '#'):
            return None if key is None else 'stop'
        action = 'reject'
        if key == '5':
            if not self.driver.pins.usable(self.call_id):
                self._utter('Call approvals are off.')
                return None
            self._fixed('pin')
            pin_mark = self.last_tone
            pin = []
            deadline = self.driver.monotonic() + PIN_SECONDS
            for _ in range(4):
                digit = self._key('0123456789#', deadline, after=pin_mark)
                if digit in (None, '#'):
                    return None
                pin.append(digit)
            self._check()
            result = self.driver.pins.check(''.join(pin), self.call_id)
            if result != 'ok':
                self._utter({'wrong': 'Wrong PIN.', 'call_locked': 'Approvals are off for this call.',
                             'locked': 'Call approvals are locked. Reset the PIN in Tether.'}.get(
                                 result, 'Call approvals are off.'))
                return None
            action = 'approve'
        self._check()
        if not self._current(ask):
            return 'skipped'
        try:
            self.driver.approve(ask['pane'], ask['thread'], approval_id, action)
        except RuntimeError:
            self._utter('The prompt changed. Nothing was approved.')
            return None
        outcome = 'approved' if action == 'approve' else 'denied'
        self.counts[outcome] += 1
        self._utter(outcome.capitalize() + '.')
        return outcome

    def _snooze(self, ask, result):
        seconds = result.get('minutes', 120) * 60
        updated = self.driver.attention.act(ask['pane'], ask['thread'], 'snooze', ask_id=ask['id'], seconds=seconds)
        if not updated:
            self._utter('The ask changed. It was not snoozed.')
            return 'skipped'
        self.snoozes[seconds] += 1
        self._utter(f'Snoozed until {tether_zone.now(updated["snoozed_until"]):%H:%M}.')
        return 'snoozed'

    def _dnd(self, result):
        try:
            until = (datetime.fromisoformat(result['until']).timestamp() if 'until' in result
                     else self.driver.clock() + result['minutes'] * 60)
            if not self.driver.clock() < until <= self.driver.clock() + DND_MAX:
                raise ValueError()
            self.driver.planner.set_dnd(until)
        except (ValueError, KeyError, OverflowError):
            self._fixed('misheard')
            return None
        self.dnd_until = until
        self._utter(f'No calls until {tether_zone.now(until):%H:%M}.')
        return 'stop'

    def _ask(self, ask, topic):
        if self.test:
            key, text = self._listen()
            if text:
                self._utter(f'I heard: {sentence(text)}')
            elif key is not None:
                spoken_key = {'#': 'hash', '*': 'star'}.get(key, key)
                self._utter(f'You pressed {spoken_key}. The test is done.')
            else:
                self._utter('I did not hear anything. The test is done.')
            return 'stop'
        while True:
            key, transcript = self._listen()
            if key:
                result = {'action': KEY_ACTION[key]}
            elif transcript.strip():
                result = self._decide(transcript, topic)
            else:
                result = {'action': 'unsure'}
            action = result['action']
            self.log('action', tab=topic['tab'], ask=ask['id'], action=action)
            self._check()
            if action == 'stop':
                return 'stop'
            if self._state(ask) is None:
                self._closed(ask)
                return 'skipped'
            if not self._current(ask):
                return 'skipped'
            outcome = None
            if action == 'answer':
                outcome = self._answer(ask, result['text'])
            elif action in ('approve', 'deny'):
                outcome = self._approval(ask)
            elif action == 'snooze':
                outcome = self._snooze(ask, result)
            elif action == 'dnd':
                outcome = self._dnd(result)
            elif action == 'next':
                return 'skipped'
            elif action == 'repeat':
                self._utter(self.last_prompt)
                continue
            elif action == 'more':
                self._utter(result['say'] if topic['last_reply'].strip() else 'I have no more details.')
            else:
                self._fixed('misheard')
                continue
            if outcome:
                return outcome
            self._prompt(f'Back to {topic["tab"]}: {sentence(topic["urgent"])}'
                         ' Say your answer, then press hash.')

    def _offer_other(self, waiting):
        prompt = (f'{len(waiting)} other {"ask waits" if len(waiting) == 1 else "asks wait"}. '
                  'Press 1 to hear them, or press 0 to end.')
        self._prompt(prompt)
        topic = dict(tab='', urgent='', context='', last_reply='')
        while True:
            key, transcript = self._listen()
            if key:
                action = KEY_ACTION[key]
            elif transcript.strip():
                action = self._decide(transcript, topic, 'other_asks')['action']
            else:
                action = 'unsure'
            if action == 'next':
                self.other.extend(waiting)
                return True
            if action == 'stop':
                return False
            if action == 'repeat':
                self._utter(prompt)
            else:
                self._fixed('misheard')

    def _agenda(self):
        while True:
            self._check()
            self._refresh()
            if self.urgent:
                ask = self.urgent.pop(next(iter(self.urgent)))
            elif self.other:
                ask = self.other.popleft()
            elif not self.test and not self.offered and (waiting := self._waiting()):
                if self.urgent:
                    continue
                self.offered = True
                if not self._offer_other(waiting):
                    return
                continue
            else:
                return
            if ask['id'] in self.seen:
                continue
            self.seen.add(ask['id'])
            outcome = 'skipped'
            unconfirmed_before = self.counts['unconfirmed']
            try:
                topic = self._opening(ask)
                if topic is not None:
                    outcome = self._ask(ask, topic)
            finally:
                logged_outcome = 'skipped' if outcome == 'stop' else outcome
                if logged_outcome in (None, 'skipped') and self.counts['unconfirmed'] > unconfirmed_before:
                    # The caller can leave an unconfirmed ask without resolving it.
                    logged_outcome = 'unconfirmed'
                self.log('ask_end', tab=self.close_names.get(ask['id'], ask['pane']), ask=ask['id'],
                         outcome=logged_outcome)
            if outcome == 'stop':
                return

    def _summary(self):
        answers = self.counts['answered']
        items = [f'Sent {answers} {"answer" if answers == 1 else "answers"}'] if answers else []
        unconfirmed = self.counts['unconfirmed']
        if unconfirmed:
            items.append(f'{unconfirmed} maybe sent, check {"the tab" if unconfirmed == 1 else "the tabs"}')
        items.extend(f'{action} {self.counts[action]}' for action in ('approved', 'denied') if self.counts[action])
        for seconds, count in sorted(self.snoozes.items()):
            duration, unit = (seconds // 3600, 'hour') if seconds % 3600 == 0 else (seconds // 60, 'minute')
            items.append(f'{count} snoozed for {duration} {unit}{"s" if duration != 1 else ""}')
        if self.dnd_until is not None:
            items.append(f'no calls until {tether_zone.now(self.dnd_until):%H:%M}')
        return (', '.join(items).capitalize() + '.') if items else 'No changes.'

    def hangup(self):
        if not self.terminated:
            try:
                self.driver.bot.request('hangup', self.call_id)
            except (BotError, CallRefused) as exc:
                self.log('bot_error', status=getattr(exc, 'status', None))

    def run(self):
        self.log('started')
        try:
            threading.Thread(target=self._render_voicemail, daemon=True, name='urgent-call-voicemail').start()
            if self._gate():
                self._agenda()
            if self.answered:
                self._utter(self._summary())
                self._fixed('bye')
        except CallEnded:
            pass
        except (BotError, CallRefused) as exc:
            self.log('bot_error', status=getattr(exc, 'status', None))
        except WorkerError:
            self.log('worker_error')
            try:
                self._fixed('failure')
            except CallEnded:
                pass
            except (BotError, CallRefused) as exc:
                self.log('bot_error', status=getattr(exc, 'status', None))
        except Exception as exc:
            self.log('session_error', error=type(exc).__name__)
        finally:
            try:
                self.hangup()
            finally:
                ended = self.driver.monotonic()
                connected = ended if self.established is None else self.established
                ring = connected - self.started
                declined = self.subcode == DECLINED and ring < DECLINE_SECONDS
                outcome = 'answered' if self.answered else 'declined' if declined else 'unanswered'
                self.log('ended', outcome=outcome, subcode=self.subcode, ring=round(ring), up=round(ended - connected))
                if not self.test:
                    try:
                        if not self.driver.planner.finish(self.call_id, outcome, told=self.told):
                            self.log('finish_refused')
                    except Exception as exc:
                        self.log('finish_error', error=type(exc).__name__)
                if self.answered:
                    try:
                        self.driver.summary(self._summary())
                    except Exception as exc:
                        self.log('summary_error', error=type(exc).__name__)
