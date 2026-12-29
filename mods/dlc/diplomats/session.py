"""Court audiences during national turns and independent diplomat actions before settlement."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import cached_property
import json
from queue import SimpleQueue
import re
from time import monotonic, sleep

from clients.external_agent import TurnInputError
from clients import context as ctx, memory
from clients.tool_io import tool_arguments
from clients.model_view import ModelView
from clients.provider import EndpointError, REPLAY_KEY, retry_tag
from engine.api import BoundPlayer, api_entry
from engine.player import API_VERSION, wire
from engine.runtime import Tool
from engine.session import SaveFormatError
from mods.native.session import NativeSession
from presentation.briefing import stocks_of
from .client import DiplomatClient, DiplomatTurn
from .config import require_nations
from .library import DiplomatLibrary, library_path
from .ranking import calculate
from .office import (
    AUDIENCE_LIMIT, CAPABILITY, GOLD, court_open, normalize_court_role, peer_meeting_terms, positive_gold,
)
from .presentation import dialogue_text, personal_panel

ROLE_NAMES = {'monarch': '君主', 'minister': '首辅'}
AUDIENCE_RETRIES = 5
CALL_LIMIT = 20
AUDIENCE_TEXT_LIMIT = 6000
INVITATION_LIMIT = 5


class InvalidAudienceReply(ValueError):
    """Feedback the speaker can use for the next attempt."""


def speak(world, actor, text: str):
    pass


def award(world, actor, amount: int):
    pass


def end_audience(world, actor):
    pass


def obey(world, actor):
    pass


def review_audience(world, actor, panel: str, offset: int = 0):
    pass


SPEAK = Tool('speak', speak, description='向对方发言，text 填对方能听见的原话，1 至 6000 字。每轮至多一次，可同时结束会谈。')
AWARD = Tool('award', award, description='从本国国库批准支付给访客 amount 金。金额为正整数。')
END_AUDIENCE = Tool('end_audience', end_audience, description='结束本场密谈。')
AUDIENCE_REVIEW = Tool(
    'review_audience', review_audience,
    description='查阅当前密谈共享面板的一节（例如 army、map、power、logistics、report、diplomacy、market、bank）。'
                '朝廷接见时也可查 plan。panel 填面板提示的分节键，offset 按回执的 next_offset 翻页。'
                '每次发言前最多查询一次，单独调用，查询后再发言。')


def panel_updates(baseline, current):
    """Replace only changed paragraphs of the opening panels."""
    old = baseline.split('\n\n')
    new = current.split('\n\n')
    return [{'from':i,'to':j,'text':new[k:l]}
            for kind,i,j,k,l in SequenceMatcher(None, old, new, autojunk=False).get_opcodes()
            if kind!='equal']


def _live_minister(client):
    return client.cfg.get('provider') == 'codebuddy' and client.ui.role == 'minister'


def _meeting_history(client, system, tools, opening):
    """Select this speaker's archive and replay without advancing the normal action window."""
    if _live_minister(client):
        return [{'role': 'system', 'content': system}, *opening]
    active = getattr(client, '_meeting_actions', [])
    if active:
        # Don't replay an incomplete tool batch, or repeat the live action board and inbox.
        i = max(n for n, row in enumerate(active) if row['role'] == 'assistant')
        pending = active[i]
        prior = active[:i]
        if pending.get('content') or pending.get('reasoning_content'):
            prior.append({k: pending[k] for k in ('role', 'content', 'reasoning_content') if k in pending})
        for row in active[i+1:]:
            prior.append({'role': 'user', 'content': '本批已执行回执：' + row['content']})
        active = prior
    state = client.state
    reserve = ctx.messages_tokens(opening + active) + ctx.est_tokens(json.dumps(tools, ensure_ascii=False))
    reserve += ctx.est_tokens(client.cfg.get('private_persona') or '')
    prefix, _ = ctx.build(cfg=client.cfg, mem=state.replay, sums=state.summaries, blocks=state.blocks,
                          system_text=system, tail_text='', archive_messages=client.ui.text,
                          long_memory=state.long_memory, tool_tokens=reserve)
    return [*prefix, *active, *opening]


@dataclass
class AudienceReplay:
    baseline: str | None = None
    messages: list = field(default_factory=list)
    transcript_cursor: int = 0
    record_exchanges: bool = False
    calls: int = 0
    external_review_round: int = 0
    exchanges: list = field(default_factory=list)
    response: dict | None = None

    def finish_speech(self, payment, done, transcript):
        if self.response is None:
            return
        msg = self.response
        self.response = None
        calls = msg.get('tool_calls') or []
        ids = [call.get('id') for call in calls if isinstance(call, dict)]
        if (len(ids) != len(calls) or not all(isinstance(i, str) and i for i in ids)
                or len(set(ids)) != len(ids)):
            return  # Malformed optional tools cannot enter a paired replay.
        exchange = [{'role': 'assistant', **{k: deepcopy(msg[k]) for k in
                     ('content', 'reasoning_content', 'tool_calls', REPLAY_KEY) if k in msg}}]
        for call in calls:
            fn = call.get('function')
            name = fn.get('name') if isinstance(fn, dict) else None
            result = {'spoken': True} if name == 'speak' else payment if name == 'award' else {'done': done}
            exchange.append({'role': 'tool', 'tool_call_id': call['id'],
                             'content': json.dumps(result or {'ok': False}, ensure_ascii=False)})
        self.messages.extend(exchange)
        if self.record_exchanges:
            self.exchanges.extend(exchange)
        self.transcript_cursor = len(transcript)


PANEL_REPLAY_GUIDE = ('\n沿用你原有的目标、承诺和判断，按对方刚说的话自然回应。'
                      '此前的行动记录仅供你参考。常规行动暂停，只能使用本次所列工具。'
                      '面板是编号的开场快照。只应用最新一条会谈状态消息中的 panel_changes：'
                      '用 text 替换开场编号从 from 至 to（不含 to）的段落，其余段落沿用开场。'
                      '倒计时也以最新会谈状态为准。你的发言见 speak 调用，对方的发言和酬金见 public_transcript_entry。'
                      '库存、部队和现行国策以发言时已经生效的状态为准。实际产出和 GDP 以标明的结算期为准。'
                      '未送达的信不在个人面板里。旧战略和请见事由须与当回合局势复核。')


def _audience_review_exchange(msg, panels, period):
    calls = msg.get('tool_calls') or ()
    if not isinstance(calls, (tuple, list)) or not any(
            isinstance(call, dict) and isinstance(call.get('function'), dict)
            and call['function'].get('name') == AUDIENCE_REVIEW.name for call in calls):
        return []
    call = calls[0]
    if len(calls) != 1 or not isinstance(call.get('id'), str) or not call['id']:
        raise InvalidAudienceReply('查阅密谈资料请单独调用一次 review_audience，再发言或打赏')
    try:
        data = _review_board(panels, tool_arguments(call['function'].get('arguments')), period)
    except (TypeError, ValueError) as exc:
        data = {'error': str(exc)}
    data['message'] = '本次发言的查询机会已用完。请用 speak 发言。'
    return _tool_exchange(msg, call['id'], data)


def _tool_exchange(msg, call_id, data):
    assistant = {key: deepcopy(msg[key]) for key in ('content', 'reasoning_content', 'tool_calls', REPLAY_KEY)
                 if key in msg}
    return [{'role': 'assistant', **assistant},
            {'role': 'tool', 'tool_call_id': call_id, 'content': json.dumps(data, ensure_ascii=False)}]


def _review_board(panels, arguments, period):
    bound = AUDIENCE_REVIEW.prepare(None, None, arguments)
    panel, offset = bound.arguments['panel'], bound.arguments.get('offset', 0)
    if not isinstance(panel, str) or panel not in panels:
        raise ValueError('该节不在会谈共享面板里。可查：' + '、'.join(panels))
    if type(offset) is not int or not 0 <= offset <= len(panels[panel]):
        raise ValueError('offset 须为有效的非负字符偏移')
    content = panels[panel]
    end = offset + 6000
    return {'period': period, 'panel': panel, 'text': content[offset:end],
            'next_offset': end if end < len(content) else None}


def _agent_audience(client, system, context, status, transcript, panels, review_panels, replay, retry):
    finished = False
    if replay.external_review_round == status['round']:
        review_panels = None
    speech = None
    period = context['period']
    tools = [SPEAK.schema(), END_AUDIENCE.schema()]
    if review_panels is not None:
        tools.append(AUDIENCE_REVIEW.schema())

    def submit(action, arguments):
        nonlocal finished, speech
        if finished:
            raise TurnInputError('会谈已结束')
        try:
            if action == SPEAK.name and speech is None:
                bound = SPEAK.prepare(None, None, arguments)
                words = bound.arguments['text']
                if not isinstance(words, str) or not 1 <= len(words.strip()) <= AUDIENCE_TEXT_LIMIT:
                    raise TurnInputError('发言须为 1 至 6000 字')
                speech = words.strip()
                return {'spoken': True}
            if action == END_AUDIENCE.name:
                END_AUDIENCE.prepare(None, None, arguments)
                finished = True
                return {'done': True}
            if (action == AUDIENCE_REVIEW.name and review_panels is not None and speech is None
                    and replay.external_review_round != status['round']):
                replay.external_review_round = status['round']
                return _review_board(review_panels, arguments, period)
        except (TypeError, ValueError) as exc:
            raise TurnInputError(str(exc)) from exc
        raise TurnInputError('该工具未开放，或本次发言的查询机会已用完')

    speaker = context.get('speaker', 'diplomat')
    cursor = replay.transcript_cursor
    payload = {'facts': context, 'meeting': status, 'panels': panels,
               'latest_speech': [row for row in transcript[cursor:] if row['speaker'] != speaker]}
    if retry:
        payload['retry'] = retry
    text, stats = client.agent_request(
        period, system + '通过 MCP submit 调用 speak 才能发言，普通回复不会转达。发言后立即返回。',
        payload, tools, submit)
    calls = [{'function': {'name': END_AUDIENCE.name, 'arguments': '{}'}}] if finished else []
    if speech:
        calls.insert(0, {'function': {'name': 'speak', 'arguments': json.dumps({'text': speech})}})
    return {'content': text, 'tool_calls': calls}, stats


def reply(client, system, context, transcript, *, panels, round_number, court, report_retry,
          on_thought=None, closing=False, replay=None, on_usage=None, second=False, review_panels=None,
          on_award=None, on_request=None):
    allowed = (SPEAK, AWARD, END_AUDIENCE) if court else (SPEAK, END_AUDIENCE)
    after_this = 0 if closing else AUDIENCE_LIMIT - round_number
    other_left = 0 if closing else after_this + (0 if court or second else 1)
    status = {
        'round': round_number,
        'round_limit': AUDIENCE_LIMIT,
        'your_remaining_including_this': after_this + 1,
        'your_remaining_after_this': after_this,
        'other_remaining': other_left,
        'message': (f'会谈第 {round_number}/{AUDIENCE_LIMIT} 轮。你还可发言 {after_this + 1} 次（含本次），'
                    f'本次后还可发言 {after_this} 次。对方还可发言 {other_left} 次。'),
    }
    if closing:
        status['message'] += '对方已请求结束，本次是最后一次答复。'
    def packed(data):
        return json.dumps(data, ensure_ascii=False, separators=(',', ':'))

    external = client.cfg.get('client') == 'external_agent'
    state = replay if replay is not None else AudienceReplay()
    additions = [{'role': 'user', 'content': packed({'public_transcript_entry': row})}
                 for row in transcript[state.transcript_cursor:]]
    if not external and replay is not None and not state.messages and not _live_minister(client):
        notes = client._thought_context()
        if notes:
            additions.append({'role': 'user', 'content': notes})
    tools = [tool.schema() for tool in allowed]
    if review_panels is not None:
        tools.append(AUDIENCE_REVIEW.schema())
    speaker = context.get('role') if court else context.get('speaker', 'diplomat')
    interlocutor = context.get('other', context.get('diplomat' if court else 'host', ''))
    phase = f'密谈 · {interlocutor} · 第 {round_number} 轮'
    history = None
    checked = applying_award = concise = False
    retry = None
    attempt = requests = 0

    def notice(number):
        return {**status, 'call': number, 'call_limit': CALL_LIMIT,
                'calls_left': CALL_LIMIT - number,
                'message': (f'本场个人调用第 {number}/{CALL_LIMIT} 次，本次后剩 {CALL_LIMIT-number} 次。'
                            + status['message'] + '仅 speak 向对方发言，普通正文和思考不会送出。')}

    while state.calls < CALL_LIMIT:
        msg = None
        request = {'meeting': notice(state.calls + 1)}
        if retry:
            request['retry'] = retry
        overrides = {'api_retries': 1, 'anthropic_tail_max': 0}
        if concise and client.cfg.get('thinking') != 'disabled' and not client.cfg.get('lock_reasoning_effort'):
            overrides['reasoning_effort'] = 'low'
        try:
            shows = panels()
            if not external:
                current = '\n\n'.join(shows)
                if state.baseline is None:
                    state.baseline = current
                request['panel_changes'] = panel_updates(state.baseline, current)
                if history is None:
                    if replay is None:
                        history = [{'role': 'system', 'content': system},
                                   *({'role': 'user', 'content': panel} for panel in shows)]
                        request.update(facts=context, public_transcript=transcript)
                    elif state.messages:
                        history = [*state.messages, *additions]
                    else:
                        numbered = '\n\n'.join(f'[{n}] {text}' for n, text in enumerate(current.split('\n\n')))
                        opening = [{'role': 'user', 'content': numbered},
                                   {'role': 'user', 'content': packed({'facts': context})}, *additions]
                        history = _meeting_history(client, system + PANEL_REPLAY_GUIDE, tools, opening)
                    if state.record_exchanges:
                        state.exchanges.extend(additions)
                messages = [*history, {'role': 'user', 'content': packed(request)}]
            state.calls += 1
            if on_request:
                on_request(state.calls, CALL_LIMIT)
            requests += 1
            if external:
                msg, stats = _agent_audience(client, system, context, request['meeting'], transcript,
                                             shows, review_panels, state, retry)
                state.transcript_cursor = len(transcript)
            else:
                msg, stats = client._chat_turn(
                    messages, tools, period=context.get('period'), phase=phase, private_context=(0, ''),
                    on_thought=on_thought, request_overrides=overrides)
                client._usage(stats)
            if on_usage:
                on_usage(stats, requests)
            retry = None
            calls = msg.get('tool_calls') or []
            exchange = []
            if not calls:
                if external:
                    continue
                if not (str(msg.get('content') or '').strip() or msg.get('reasoning_content')):
                    raise InvalidAudienceReply('模型未返回发言正文（正文、推理和工具调用均为空）')
                if stats.get('stop_reason') in ('length', 'max_tokens'):
                    concise = True
                    raise InvalidAudienceReply('模型输出达到长度上限，未提交有效工具调用')
                exchange = [{'role': 'assistant', **{k: deepcopy(msg[k]) for k in
                             ('content', 'reasoning_content', REPLAY_KEY) if k in msg}}]
            elif not external and review_panels is not None and not checked:
                exchange = _audience_review_exchange(msg, review_panels, context.get('period'))
                if exchange:
                    checked = True
                    tools = [tool.schema() for tool in allowed]
            if not exchange:
                result = _parse_reply(msg, allowed, speaker=speaker, transcript=transcript)
                if not on_award or not result['award'] or result['text'] or result['done']:
                    if not external:
                        state.messages = messages
                        state.response = msg
                    state.transcript_cursor = len(transcript)
                    if state.calls == CALL_LIMIT:
                        result['done'] = True
                    return result
                call_id = calls[0].get('id')
                if not isinstance(call_id, str) or not call_id:
                    raise InvalidAudienceReply('打赏工具缺少调用编号')
                applying_award = True
                payment = on_award(result['award'])
                exchange = _tool_exchange(msg, call_id, payment)
                applying_award = False
                allowed = (SPEAK, END_AUDIENCE)
                tools = [tool.schema() for tool in allowed]
                if review_panels is not None and not checked:
                    tools.append(AUDIENCE_REVIEW.schema())
            history = [*messages, *exchange]
            if state.record_exchanges:
                state.exchanges.extend(exchange)
        except Exception as exc:
            if msg is None:
                exc.add_note('未取得完整模型响应，正文、推理和工具调用未知')
            else:
                content = msg.get('content')
                reasoning = msg.get('reasoning_content')
                calls = msg.get('tool_calls')
                exc.add_note(
                    f"模型响应：结束原因={stats.get('stop_reason') or '未报告'}，"
                    f"正文字符数={len(content) if isinstance(content, str) else 0}，"
                    f"推理字符数={len(reasoning) if isinstance(reasoning, str) else 0}，"
                    f"工具调用数={len(calls) if isinstance(calls, list) else 0}"
                )
            if (not court or _live_minister(client)) and isinstance(exc, (EndpointError, TimeoutError)):
                # A guest may be speaking inside a monarch consultation.
                exc.abort_turn = True
                raise
            if applying_award or attempt == AUDIENCE_RETRIES:
                raise
            report_retry(exc, attempt + 1)
            if isinstance(exc, InvalidAudienceReply):
                reason = str(exc)
            elif isinstance(exc, TimeoutError):
                reason = '模型接口响应超时'
            else:
                reason = f'模型请求失败（{retry_tag(exc)}）'
            attempt += 1
            retry = f'{reason}。请在同一轮用 speak 提交发言，或用 end_audience 结束。'
            if concise:
                retry += ' 优先把最关键的一点用不超过 400 字说完。'
            if isinstance(exc, (EndpointError, OSError)):
                sleep(float(client.cfg.get('api_retry_wait', 2.0)) * attempt)
    return {'text': '', 'done': True, 'award': 0}


def _audience_actions(calls, allowed):
    tools = {tool.name: tool for tool in allowed}
    seen = set()
    payment = 0
    words = None
    if not isinstance(calls, (list, tuple)):
        raise InvalidAudienceReply('密谈工具调用格式不正确')
    for call in calls:
        fn = call.get('function') if isinstance(call, dict) else None
        if not isinstance(fn, dict):
            raise InvalidAudienceReply('密谈工具调用格式不正确')
        name = fn.get('name')
        if not isinstance(name, str) or name not in tools or name in seen:
            raise InvalidAudienceReply('请只调用本次开放的工具，每种最多一次')
        try:
            args = tool_arguments(fn.get('arguments'))
            bound = tools[name].prepare(None, None, args)
            if name == 'speak':
                words = bound.arguments['text']
                if not isinstance(words, str) or not words.strip():
                    raise ValueError('发言不能为空')
            if name == 'award':
                payment = positive_gold(bound.arguments['amount'])
        except (TypeError, ValueError) as exc:
            raise InvalidAudienceReply(f'{name} 参数无效：{exc}') from exc
        seen.add(name)
    return 'end_audience' in seen, payment, words


def _speech_body(raw, speaker, transcript):
    text = raw.strip() if isinstance(raw, str) else ''
    fenced = re.fullmatch(r'```(?:json)?[ \t]*\n(.*?)\n?```', text, re.IGNORECASE | re.DOTALL)
    candidate = fenced[1].strip() if fenced else text
    if not candidate.startswith(('{', '[')):
        return text
    try:
        payload = json.loads(candidate)
    except ValueError:
        if candidate.startswith('{') and re.match(r'\{\s*"(?:facts|public_transcript|meeting)"\s*:', candidate):
            raise InvalidAudienceReply('回复混入了未闭合的会谈记录，请用 speak 发言')
        return text
    if isinstance(payload, dict) and {'facts', 'public_transcript', 'meeting'} <= payload.keys():
        turns = payload['public_transcript']
        if isinstance(turns, list) and turns and isinstance(last := turns[-1], dict) and speaker:
            body = last.get('text')
            if last.get('speaker') == speaker and isinstance(body, str) and body.strip():
                words = body.strip()
                if not any(row['speaker'] == speaker and row['text'].strip() == words for row in transcript):
                    return words
    raise InvalidAudienceReply('回复混入了结构化会谈记录，未找到你本轮的新发言')


def _parse_reply(msg, allowed, *, speaker, transcript):
    done, payment, words = _audience_actions(msg.get('tool_calls') or (), allowed)
    text = _speech_body(words, speaker, transcript)
    if len(text) > AUDIENCE_TEXT_LIMIT:
        raise InvalidAudienceReply(f'发言有 {len(text)} 字，超过 {AUDIENCE_TEXT_LIMIT} 字上限')
    return {'text': text, 'done': done, 'award': payment}


def decide_invitation(actor, diplomat, accept: bool):
    pass


def review_invitation(actor, diplomat, panel: str):
    pass


INVITATION_REPLY = Tool('decide_invitation', decide_invitation,
                        description='主动选择接受或拒绝并结束召见答复。接受进行密谈，拒绝保留本回合个人行动。')
INVITATION_REVIEW = Tool('review_invitation', review_invitation,
                         description='考虑是否赴会。panel=host 查当地首辅面板，inbox 查自己近期来信，history 查近期个人记录。')


class DiplomatPlayer(BoundPlayer):
    def __init__(self, session, player):
        super().__init__(session, player.actor, player.generation)
        self.session = session
        self.summoning_as_monarch = False

    @api_entry
    def submit(self, action, arguments=None):
        if action == 'court' and isinstance(arguments, dict) and arguments.get('action') in ('accept', 'invite'):
            return self._submit(action, arguments, finish=lambda receipt: self.session.after_court(self, arguments, receipt))
        return super().submit(action, arguments)

    @api_entry
    def call_api(self, capability=None, method=None, arguments=None, action_label=None, **extra):
        if capability == CAPABILITY and method == 'court' and (arguments is None or isinstance(arguments, dict)):
            receipt = self.submit('court', {**(arguments or {}), **extra})
            return {**receipt, 'action': action_label or (arguments or {}).get('action', 'court')}
        return super().call_api(capability, method, arguments, action_label, **extra)

    def court_as_monarch(self, arguments):
        self.summoning_as_monarch = True
        try:
            if arguments.get('action') == 'invite':
                try:
                    ident = self.session.diplomat_call('resolve_diplomat', arguments.get('diplomat'))
                except ValueError:
                    ident = None
                pending = self.session.requested_audience(self.actor, ident)
                if pending and pending['role'] == 'monarch':
                    arguments = {**arguments, 'action': 'accept'}
            return self.submit('court', arguments)
        finally:
            self.summoning_as_monarch = False


class DiplomatSession(NativeSession):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.diplomat_configs = {row['id']: row for row in self.cfg['diplomats']}
        self.diplomat_clients = {}
        self._watch_diplomats = False
        self._peer_replies = set()

    @cached_property
    def library(self):
        return DiplomatLibrary(library_path(self.cfg.get('diplomat_library')))

    def publish_book(self, actor, title, category, text):
        return self.library.publish(game=self._audit_stream, period=self.clock(), actor=actor,
                                    author=self.diplomat_configs[actor]['name'], title=title, category=category, text=text)

    def _diplomat_models(self, records=None, *, library_enabled):
        records = records or {}
        return {ident: DiplomatClient(cfg, records.get(ident), ui=self.presentation, library_enabled=library_enabled)
                for ident, cfg in self.diplomat_configs.items()}

    def diplomat_call(self, method, *args, **kwargs):
        with self.lock:
            return self.runtime.object_call(self.world, CAPABILITY, method, *args, **kwargs)

    def start(self):
        require_nations(self.cfg)
        self.diplomat_clients = self._diplomat_models(library_enabled=True)
        super().start()
        self.diplomat_call('initialize', self.diplomat_configs.values(),
                           strategy_book=self.cfg['diplomat_strategy_book'])

    def register(self, item, position):
        actor = super().register(item, position)
        roles = []
        if item['client'] == 'llm':
            roles = ['minister', 'monarch'] if 'monarch' in item else ['monarch']
        self.diplomat_call('register_court', actor, roles)
        return actor

    def restore(self, data):
        super().restore(data)
        office = self.diplomat_call('to_save')
        people = office['people']
        expected = {ident: row['name'] for ident, row in self.diplomat_configs.items()}
        if {ident: person['name'] for ident, person in people.items()} != expected:
            raise SaveFormatError('纵横家名单与存档不一致')
        roles = {}
        for actor, client in self.clients.items():
            roles[actor] = (['minister', 'monarch'] if hasattr(client, 'monarch') else ['monarch']) if client.kind == 'llm' else []
        if roles != office['roles']:
            stored=office['roles']
            if (set(stored)!=set(roles) or any(
                    stored.get(actor)!=expected and not (
                        stored.get(actor)==['minister','monarch'] and expected==['monarch'])
                    for actor,expected in roles.items())):
                raise SaveFormatError('接见角色与存档不一致')
            # 取消某国双执政后，旧档的接见角色随配置收成单君主。
            for actor,expected in roles.items():
                if stored.get(actor)!=expected:
                    self.diplomat_call('register_court',actor,expected)
        try:
            self.diplomat_clients = self._diplomat_models(
                {ident: p['model_state'] for ident, p in people.items()},
                library_enabled=office.get('library_enabled', False))
        except (TypeError, ValueError, KeyError) as exc:
            raise SaveFormatError('纵横家模型状态无效') from exc

    def _human_parallel(self, on_human, on_batch):
        return not self.diplomat_configs and super()._human_parallel(on_human, on_batch)

    def cycle(self, *, watch_diplomats=False, **callbacks):
        period = self.clock()
        starting_actors = set(self.actors())
        self._watch_diplomats = watch_diplomats and callbacks.get('on_model') is not None
        try:
            receipts = super().cycle(**callbacks)
        finally:
            self._watch_diplomats = False
        captors = {}
        for event in self.world.intelligence.records()['events']:
            if event.kind != 'occupation':
                continue
            details = event.details or {}
            if details.get('town_halls'):
                captors.pop(details['owner'], None)
            # Retained occupations also let an in-flight save catch up after updating.
            if details.get('last_capital') and (event.period == period or details['previous_owner'] not in starting_actors):
                captors[details['previous_owner']] = details['owner']
        self.diplomat_call('advance_visitors', captors)
        self.finalize_diplomats(emit=callbacks.get('emit'))
        return receipts

    def finalize_diplomats(self, *, emit=None):
        if not self.finished() and self.clock() < self.cfg.get('max_turns', 300):
            return False
        state = self.diplomat_call('to_save')
        if state['ranking'] is not None:
            return False
        watching = not any(client.kind == 'human' for client in self.clients.values())
        ranking = calculate(self, state['people'], emit=emit if watching else None)
        self.diplomat_call('publish_ranking', ranking)
        if emit and ranking:
            entries = [f'{row["position"]}. {row["name"]} {row["score"]:g} 分'
                       if row['position'] is not None else f'{row["name"]} 未排名（{row["reason"]}）'
                       for row in ranking]
            emit('【纵横家】终局排名 · ' + ' · '.join(entries))
        return True

    def player(self, actor):
        return DiplomatPlayer(self, super().player(actor))

    def resolve_recipient(self, reference):
        return self.diplomat_call('resolve_contact', reference)

    def send(self, actor, text):
        actor = self.resolve_recipient(actor)
        if actor in self.diplomat_clients:
            return self.diplomat_call('send_from_observer', actor, text)
        return super().send(actor, text)

    def subsidize(self, actor, resources, cavalry=0):
        actor = self.resolve_recipient(actor)
        if actor in self.diplomat_clients:
            if type(cavalry) is not int or cavalry or not isinstance(resources, dict) or set(resources) != {GOLD}:
                raise ValueError('给纵横家的观战补助只能是金币')
            return self.diplomat_call('grant_from_observer', actor, resources[GOLD])
        return super().subsidize(actor, resources, cavalry)

    def _chief_marshal(self, actor):
        client = self.clients.get(actor)
        return bool(hasattr(client, 'monarch') and not client.monarch_in_control(self.clock()))

    def _rejection(self, player, action, message, code, data=None):
        return {'api': API_VERSION, 'actor': player.actor, 'action': action, 'period': self.clock(),
                'ok': False, 'status': 'rejected', 'message': message, 'code': code, 'data': data}

    def _pending_end(self, player, action):
        if not player.action_state()['can_act']:
            return None
        pending = self.diplomat_call('pending_audiences', player.actor)
        if pending:
            return self._rejection(player, action, '请先用 court(action=accept/decline) 逐一答复请见君主或首辅的申请。',
                                   'unanswered_audience', pending)
        return None

    def requested_audience(self, host, ident):
        if ident is None or not court_open(self.clock()):
            return None
        guests = self.diplomat_call('status', host)['visitors']
        for guest in guests:
            if guest['id'] == ident and (audience := guest['audience']):
                if audience['kind'] == 'request' and not audience['accepted']:
                    return audience
        return None

    def submit(self, player, action, arguments, next_submit):
        if action == 'end_turn':
            denied = self._pending_end(player, action)
            if denied:
                return denied
        if action == 'court' and isinstance(arguments, dict) and player.action_state()['can_act']:
            client = self.clients.get(player.actor)
            verb = arguments.get('action')
            if verb in ('invite','accept','decline') and 'role' in arguments:
                if arguments['role'] is None:
                    arguments.pop('role')
                else:
                    arguments['role'] = normalize_court_role(arguments['role'])
            if 'diplomat' in arguments:
                try:
                    arguments['diplomat'] = self.diplomat_call('resolve_diplomat', arguments['diplomat'])
                except ValueError as exc:
                    return self._rejection(player, action, str(exc), 'invalid_diplomat')
            minister = self._chief_marshal(player.actor)
            as_monarch = getattr(player, 'summoning_as_monarch', False)
            if verb == 'invite':
                role = 'minister' if minister and not as_monarch else 'monarch'
                if arguments.get('role') not in ('', None, role):
                    return self._rejection(player, action, '主动召见须使用本人身份。', 'audience_role')
                arguments['role'] = role
            if verb in ('accept', 'decline'):
                pending = self.requested_audience(player.actor, arguments.get('diplomat'))
                if as_monarch and pending and pending['role'] != 'monarch':
                    return self._rejection(player, action, '纵横家申请见首辅，请交给首辅答复。', 'audience_role')
                if (hasattr(client, 'monarch') and not (minister or as_monarch)
                        and pending and pending['role'] == 'minister' and verb == 'accept'):
                    return self._rejection(player, action, '君主临时执政时不能代首辅接见，请拒绝并请对方改见君主。', 'audience_role')
                if pending:
                    if arguments.get('role') not in ('', None, pending['role']):
                        role = ROLE_NAMES[pending['role']]
                        return self._rejection(player, action, f'对方申请见{role}。请省略 role 或使用申请中的身份。',
                                               'audience_role')
                    if verb=='accept' and minister and not as_monarch and pending['role']=='monarch':
                        budget = client._budget(self.clock())
                        if not budget['remaining']:
                            text = client._budget_text(budget) + ' 请在结束回合前拒绝本次请见。'
                            return self._rejection(player, action, text, 'help_limit', budget)
        return super().submit(player, action, arguments, next_submit)

    def api_write_rejection(self, player, capability, method, action_label):
        if (capability, method) == ('native:government', 'end_turn'):
            denied = self._pending_end(player, action_label)
            if denied:
                return denied
        return super().api_write_rejection(player, capability, method, action_label)

    def after_court(self, player, arguments, receipt):
        verb = arguments.get('action')
        if verb not in ('accept', 'invite'):
            return receipt
        data = receipt['data']
        ident, role = data['diplomat'], data['role']
        host = player.actor
        client = self.diplomat_clients[ident]
        turn = DiplomatTurn(self, client, ident, host)
        watching = not any(c.kind == 'human' for c in self.clients.values())
        visitor = f'{client.cfg["name"]}（纵横家）'
        court = f'{self.roster[host]["name"]}{ROLE_NAMES[role]}'

        def report(stage, *, speaking=None, **fields):
            if watching and stage=='usage':
                self.report_model(turn.actor if speaking=='diplomat' else host,'usage',fields)
            elif watching:
                self.report_model(host, 'audience', {
                    'stage': stage, 'period': turn.period, 'visitor': visitor,
                    'court': court, 'limit': AUDIENCE_LIMIT,
                    'speaker': visitor if speaking == 'diplomat' else court, **fields,
                })

        if verb == 'invite':
            try:
                consent = self._invite_consent(turn, data, report)
            finally:
                self.diplomat_call('remember', ident, client.to_save())
                report('close')
            if not consent:
                self.diplomat_call('take_audience', ident, host, consent=consent)
                outcome = 'auto_declined' if consent is None else 'declined'
                message = ('纵横家未明确答复，自动拒绝召见，保留本回合活动。' if consent is None
                           else '纵横家拒绝召见，保留本回合活动。')
                return {**receipt, 'data': {**data, 'meeting': outcome}, 'message': message}

        def meet():
            meeting = self.diplomat_call('take_audience', ident, host)
            if meeting is None:
                return None
            try:
                return self._audience(turn, meeting, report=report)
            finally:
                self.diplomat_call('remember', ident, client.to_save())

        if (verb == 'accept' and role == 'monarch' and self._chief_marshal(host)
                and not player.summoning_as_monarch):
            national = self.clients[host]
            outcome = None

            def prepare_policy():
                nonlocal outcome
                outcome = meet()
                if outcome is None:
                    return ''
                return '\n\n' + self.presentation.text('diplomat.dialogue.policy') + '\n' + outcome['dialogue']

            result = national.consult(player, data['text'], meeting=prepare_policy)
            if outcome is None:
                self.diplomat_call('reopen_audience', ident, host)
                return {**receipt, 'ok': False, 'status': 'rejected', 'code': result['code'], 'message': result['message']}
            if result.get('ok'):
                national.record_coordination(player, {'reason': '接见纵横家', 'diplomat': ident}, result)
            return {**receipt, 'data': {**data, 'meeting': outcome['status'], 'policy': result},
                    'message': result['message']}
        outcome = meet()
        if outcome is None:
            return {**receipt, 'data': {**data, 'meeting': 'unavailable'}, 'message': '本场接见未开始。'}
        return {**receipt, 'data': {**data, 'accepted': True, 'meeting': outcome['status']},
                '_private_dialogue': outcome['dialogue']}

    @staticmethod
    def _invitation_panel(turn, personal, panel):
        if panel == 'host':
            return turn.query('host')
        if panel in ('history', 'inbox'):
            return personal[f'recent_{panel}']
        raise ValueError('panel 可填 host、history 或 inbox')

    def _agent_invitation(self, turn, personal, system, invitation, schemas, report, *, phase, party, initiator):
        accepted = None
        number = 0

        def submit(action, arguments):
            nonlocal accepted, number
            if accepted is not None or number >= INVITATION_LIMIT:
                raise TurnInputError('邀约答复已结束')
            number += 1
            remaining = INVITATION_LIMIT - number
            if number > 1:
                report('consent', speaking='diplomat', round=number, limit=INVITATION_LIMIT, remaining=remaining)
            try:
                if action == INVITATION_REPLY.name:
                    if not isinstance(arguments, dict) or arguments.keys() != {'accept'} or type(arguments['accept']) is not bool:
                        raise ValueError('accept 必须为布尔值')
                    accepted = arguments['accept']
                    return {'accept': accepted}
                if action == INVITATION_REVIEW.name and isinstance(arguments, dict) and arguments.keys() == {'panel'}:
                    if remaining == 0:
                        raise ValueError('答复次数已用完')
                    return {'panel': self._invitation_panel(turn, personal, arguments['panel']), 'remaining': remaining}
                raise ValueError('当前只能查阅邀约或作出决定')
            except (TypeError, ValueError) as exc:
                raise TurnInputError(str(exc)) from exc

        report('consent', speaking='diplomat', round=1, limit=INVITATION_LIMIT, remaining=INVITATION_LIMIT-1)
        try:
            _, stats = turn.client.agent_request(
                turn.period, system + '用 MCP tools 的 submit 调用；最后一次机会必须用来决定。',
                {'invitation': invitation,
                 'personal_panel': personal_panel(turn.client.ui.receipts, personal, in_audience=True),
                 'limit': INVITATION_LIMIT}, schemas, submit)
        except (EndpointError, TimeoutError) as exc:
            turn.report_fault(phase, exc, stage=party)
            exc.abort_turn = True
            raise
        report('usage', speaking='diplomat', **turn.client.request_usage(
            stats, period=turn.period, phase='invitation' if initiator is None else 'peer_invitation',
            step=max(1, number)))
        return accepted

    def _invite_consent(self, turn, meeting, report, *, initiator=None):
        with self.lock:
            personal = turn.observe()['facts']
        host = personal['host_name']
        phase = '同行密谈邀约答复' if initiator is not None else '召见答复'
        if initiator is not None:
            inviter = self.diplomat_configs[initiator]['name']
            role = '纵横家'
            party = f'{inviter}（{role}）'
            invitation = {'inviter': inviter, 'location': self.roster[turn.host]['name'],
                          'invitation': meeting['text'], 'terms': peer_meeting_terms(meeting['period'])}
            system = f'你是纵横家，正在考虑是否接受同行的密谈邀请。{invitation["terms"]}'
        else:
            role = ROLE_NAMES[meeting['role']]
            party = f'{host}{role}'
            invitation = {'host': host, 'role': role, 'invitation': meeting['text'], 'wallet': personal['gold']}
            system = ('你是纵横家，正在考虑是否接受朝廷召见。接受占用本回合个人行动，拒绝保留。')
        system += ('你可以先思考、陈述想法或用 review_invitation 查资料。'
                   '准备好后，只调用一次 decide_invitation 选择接受或拒绝并结束答复。'
                   '到最后一轮仍无有效决定，将自动拒绝。')
        decision = (Tool(INVITATION_REPLY.name, decide_invitation, description=invitation['terms'])
                    if initiator is not None else INVITATION_REPLY)
        schemas = [INVITATION_REVIEW.schema(), decision.schema()]
        if turn.client.external_agent is not None:
            return self._agent_invitation(turn, personal, system, invitation, schemas, report,
                                          phase=phase, party=party, initiator=initiator)
        messages = [{'role': 'system', 'content': system},
                    {'role': 'user', 'content': personal_panel(turn.client.ui.receipts, personal, in_audience=True)},
                    {'role': 'user', 'content': json.dumps(invitation, ensure_ascii=False)}]
        notes = turn.client._thought_context(include_actions=True)
        if notes:
            messages.append({'role': 'user', 'content': notes})
        stage = f'{party} · {turn.client.cfg["model"]}'
        for number in range(1, INVITATION_LIMIT + 1):
            remaining = INVITATION_LIMIT - number
            report('consent', speaking='diplomat', round=number, limit=INVITATION_LIMIT, remaining=remaining)

            def log_thought(text, *, interrupted, discarded):
                report('thought', speaking='diplomat', round=number, limit=INVITATION_LIMIT,
                       phase=phase, text=text, interrupted=interrupted)

            countdown = (f'{phase}第 {number}/{INVITATION_LIMIT} 轮。本轮结束后还剩 {remaining} 轮。'
                         '最后一轮结束仍未有效选择接受或拒绝，系统将自动拒绝。')
            messages.append({'role': 'user', 'content': countdown})
            try:
                msg, stats = turn.client._chat_turn(
                    messages, schemas, period=turn.period, phase=f'{phase} · {party} · 第 {number} 轮',
                    private_context=(0, ''), on_thought=log_thought, on_continuation_error=lambda exc: turn.report_fault(phase + '续写', exc, stage=stage))
                turn.client._usage(stats)
                report('usage', speaking='diplomat',**turn.client.request_usage(
                    stats,period=turn.period,phase='invitation' if initiator is None else 'peer_invitation',step=number))
            except (EndpointError, TimeoutError) as exc:
                turn.report_fault('答复召见' if initiator is None else phase, exc, stage=f'{stage} · 第 {number} 轮')
                exc.abort_turn = True
                raise

            try:
                calls = msg.get('tool_calls') or []
                if stats.get('stop_reason') in ('length', 'max_tokens'):
                    raise ValueError('输出达到长度上限，当前轮没有形成有效决定')
                if not isinstance(calls, list) or any(not isinstance(call, dict)
                        or not isinstance(call.get('function'), dict) for call in calls):
                    raise ValueError(f'{phase}的工具调用格式不正确')
                if any((call.get('function') or {}).get('name') == INVITATION_REPLY.name for call in calls):
                    if len(calls) != 1:
                        raise ValueError('要结束答复，请单独调用 decide_invitation 一次')
                    args = tool_arguments(calls[0]['function'].get('arguments'))
                    if not isinstance(args, dict) or args.keys() != {'accept'} or type(args['accept']) is not bool:
                        raise ValueError(f'{phase}的 accept 必须为布尔值')
                    return args['accept']
                ids = [call.get('id') for call in calls]
                if any(not isinstance(ident, str) or not ident for ident in ids) or len(set(ids)) != len(ids):
                    raise ValueError('查询调用缺少有效编号，请重新查询')
            except (ValueError, TypeError) as exc:
                messages.append({'role': 'user', 'content': str(exc)})
                continue

            if calls or msg.get('content'):
                assistant = {key: deepcopy(msg[key]) for key in ('content', 'reasoning_content', 'tool_calls', REPLAY_KEY) if key in msg}
                messages.append({**assistant, 'role': 'assistant'})
            for call in calls:
                fn = call.get('function') or {}
                try:
                    args = tool_arguments(fn.get('arguments'))
                    if fn.get('name') != INVITATION_REVIEW.name or not isinstance(args, dict) or args.keys() != {'panel'}:
                        raise ValueError('只可调用 review_invitation 查询，需填写 panel')
                    panel = args['panel']
                    data = self._invitation_panel(turn, personal, panel)
                    content = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
                except (ValueError, TypeError) as exc:
                    content = str(exc)
                messages.append({'role': 'tool', 'tool_call_id': call['id'], 'content': content})
        return None

    def _peer_report(self, participants, host, observer):
        labels = {actor: f'{self.diplomat_configs[actor]["name"]}（纵横家）' for actor in participants}
        source, target = participants
        watching = observer is not None and not any(client.kind == 'human' for client in self.clients.values())

        def report(stage, *, speaking=None, **fields):
            if not watching:
                return
            if stage == 'usage':
                observer(speaking, 'usage', fields)
            else:
                observer(host, 'audience', {
                    'stage': stage, 'period': self.clock(), 'visitor': labels[target],
                    'court': labels[source], 'speaker': labels.get(speaking), 'limit': AUDIENCE_LIMIT,
                    'peer': True, **fields,
                })
        return report

    def peer_meeting_consent(self, turn, meeting):
        source, target = meeting['participants']
        host = meeting['host']
        report = self._peer_report(meeting['participants'], host, turn.observer)
        consent = None
        try:
            with self.lock:
                recipient = DiplomatTurn(self, self.diplomat_clients[target], target, host)
            consent = self._invite_consent(recipient, meeting, lambda stage, *, speaking=None, **fields:
                                           report(stage, speaking=target, **fields), initiator=source)
        except (EndpointError, TimeoutError):
            raise
        except Exception as exc:
            self.record_fault('同行密谈邀约答复', exc, actor=target, stage=f'邀请人 {source}')
        finally:
            report('close')
        with self.lock:
            result = self.diplomat_call('answer_meeting', meeting['participants'], consent)
            self._peer_replies.add(target)
        return result

    def before_actions(self):
        super().before_actions()
        for meeting in self.diplomat_call('take_peer_meetings'):
            self._peer_meeting(meeting)

    def _peer_meeting(self, meeting):
        host = meeting['host']
        host_name = self.roster[host]['name']
        period = self.clock()
        participants = meeting['participants']
        names = {ident: self.diplomat_configs[ident]['name'] for ident in participants}
        report = self._peer_report(participants, host, self.report_model if self._watch_diplomats else None)
        turns = [DiplomatTurn(self, self.diplomat_clients[ident], ident, host) for ident in participants]
        replays = {ident: AudienceReplay() for ident in participants}
        sections = {ident: {} for ident in participants}
        transcript = []
        interrupted = False
        last_reply = False

        def panels(turn):
            personal = turn.observe()['facts']
            return [self.diplomat_host_panel(turn.actor, sections=sections[turn.actor]),
                    personal_panel(turn.client.ui.receipts, personal, in_audience=True)]

        try:
            for round_number in range(1, AUDIENCE_LIMIT + 1):
                for index, turn in enumerate(turns):
                    speaker = turn.actor
                    other = participants[1 - index]
                    client = turn.client
                    system = (f'你是纵横家{names[speaker]}。现在是第 {period} 回合开始，'
                              f'按上回合的约定在{host_name}和同行{names[other]}直接进行双人密谈，'
                              '双方本回合的个人活动已用于这场密谈。每方最多五次发言、20 次调用。'
                              + client.ui.text('diplomat.dialogue.speech_only') + '可用 end_audience 结束密谈。')
                    context = {'period': period, 'host': host_name, 'speaker': speaker, 'other': names[other],
                               'reason': meeting['text'], 'participants': names}
                    def diagnostic(exc, action):
                        self.record_fault(action, exc, actor=speaker, stage=f'同行密谈 · {names[other]} · 第 {round_number} 轮')

                    def thought(text, *, interrupted, discarded):
                        report('thought', speaking=speaker, round=round_number, phase='密谈',
                               text=text, interrupted=interrupted)

                    answer = reply(
                        client, system, context, transcript, panels=lambda: panels(turn), round_number=round_number,
                        court=False, second=index == 1, closing=last_reply, replay=replays[speaker],
                        review_panels=sections[speaker],
                        on_request=lambda n, limit: report('waiting', speaking=speaker, round=round_number,
                                                    call=n, call_limit=limit),
                        report_retry=lambda exc, attempt: diagnostic(exc, f'同行密谈发言重试 {attempt}/{AUDIENCE_RETRIES}'),
                        on_thought=thought, on_usage=lambda stats, attempt: report(
                            'usage', speaking=speaker, **client.request_usage(stats, period=period,
                                phase='peer_meeting', step=round_number, attempt=attempt)))
                    if answer['text']:
                        transcript.append({'speaker': speaker, 'text': answer['text']})
                        report('spoken', speaking=speaker, round=round_number, text=answer['text'])
                    replays[speaker].finish_speech(None, answer['done'], transcript)
                    if last_reply or (answer['done'] and (index == 1 or not answer['text'])):
                        last_reply = True
                        break
                    last_reply = answer['done']
                if last_reply:
                    break
        except Exception as exc:
            interrupted = True
            diagnostic(exc, '同行密谈')
            if getattr(exc, 'abort_turn', False):
                raise
        finally:
            report('close')
        self.diplomat_call('finish_peer_meeting', meeting, transcript, interrupted=interrupted)
        dialogue = dialogue_text(self.presentation.text, transcript, names[participants[0]], host_name, speakers=names)
        for turn in turns:
            memory.record(turn.client.state.history, period, dialogue)
            self.diplomat_call('remember', turn.actor, turn.client.to_save())

    def before_settlement(self):
        self.diplomat_call('deliver_court_letters')
        private = any(client.kind == 'human' for client in self.clients.values())
        emit = None if private else self._emit
        report = self.report_model if self._watch_diplomats and not private else None
        slots = [(ident, host) for ident, host in self.diplomat_call('activities')
                 if self.diplomat_call('begin', ident, host)]
        if len(slots) == 1:
            self._diplomat_slot(*slots[0], emit=emit, report_model=report)
        elif slots:
            self._play_diplomats(slots, emit=emit, report_model=report)
        # Persist each client's state once personal actions and concurrent invitation replies have finished.
        acted = {ident for ident, _ in slots} | self._peer_replies
        for ident, client in self.diplomat_clients.items():
            if ident in acted:
                self.diplomat_call('remember', ident, client.to_save())
        self._peer_replies.clear()
        super().before_settlement()

    def _play_diplomats(self, slots, *, emit, report_model):
        # Each model thinks in its own thread. The existing session lock protects tools;
        # the caller drains display events by diplomat so the observer keeps one heading.
        def play(slot, events):
            def dispatch(handler):
                if handler is None:
                    return None

                def notify(*args, **kwargs):
                    events.put((handler, args, kwargs))
                    return True

                return notify

            try:
                self._diplomat_slot(*slot, emit=dispatch(emit), report_model=dispatch(report_model))
            finally:
                events.put(None)

        streams = [SimpleQueue() for _ in slots]
        with ThreadPoolExecutor(max_workers=min(len(slots), self._worker_limit())) as pool:
            futures = [pool.submit(play, slot, events) for slot, events in zip(slots, streams)]
            for events, future in zip(streams, futures):
                for call in iter(events.get, None):
                    handler, args, kwargs = call
                    handler(*args, **kwargs)
                future.result()

    def _diplomat_slot(self, ident, host, *, emit, report_model):
        client = self.diplomat_clients[ident]
        started = monotonic()
        location = self.roster[host]['name'] if host is not None else '徒步途中'
        watch = report_model is not None

        def report(event, **fields):
            return report_model(ident, 'diplomat', {'actor': ident, 'event': event, 'fields': fields})

        turn = DiplomatTurn(self, client, ident, host, report=report if watch else None, observer=report_model)
        options = {}
        if watch:
            report('start', host=host)
            options = {
                'on_result': lambda action, arguments, receipt: report(
                    'receipt', action=action, arguments=arguments, receipt=receipt),
                'on_call': lambda step, receipts: report('batch', step=step, receipts=receipts),
            }
        elif emit:
            emit(f'【纵横家】{client.cfg["name"]} · {location} · 活动 · {client.cfg["model"]}')
            options['on_result'] = lambda _, __, receipt: self._diplomat_receipt(emit, client, receipt)

        try:
            client.play(turn, **options)
        except (EndpointError, TimeoutError) as exc:
            turn.report_fault('纵横家活动', exc, stage=f'{location} · {client.cfg["model"]}')
            raise
        finally:
            turn.ended = True
            if watch:
                report('finish', seconds=monotonic() - started)

    @staticmethod
    def _diplomat_receipt(emit, client, receipt):
        action = receipt['action']
        if action != 'query':
            data = receipt['data'] or {}
            note = receipt['message'] or (f'花费 {data["fee"]} 金' if 'fee' in data else '已记录')
            if action == 'write_book' and receipt['ok']:
                note = ('已收入图书馆' if data['published'] else '馆内已有同一部书') + f'《{data["title"]}》'
            emit(f'【纵横家】{client.cfg["name"]} · {action} · {note}')

    def _host_view(self, host):
        client_config = getattr(self.clients[host], 'cfg', {})
        keys = ('language', 'model_state_tokens')
        config = {key: self.cfg[key] for key in keys if key in self.cfg}
        config.update({key: client_config[key] for key in keys if key in client_config})
        return ModelView(config, presentation=self.presentation, role='minister')

    def _host_panel(self, view, observation, host_name, *, court_audience=False, sections=None):
        facts = dict(observation['facts'])
        for key in ('intel', 'dispatches', 'news', 'diplomat_status', 'private_industry'):
            facts.pop(key, None)
        government = facts.pop('government', None)
        if court_audience and government:
            facts['government'] = {key: government[key] for key in ('period', 'plan') if key in government}
        if isinstance(facts.get('bank'), dict):
            facts['bank'] = {key: value for key, value in facts['bank'].items() if key != 'purchases'}
        observation = {**observation, 'facts': facts}
        def omitted_hint(key):
            if sections is None:
                return view.text('diplomat.panel.host_omitted')
            return view.text('diplomat.panel.audience_omitted', panel=key)

        board, _ = view.state(observation, [], panel_sections=sections, omitted_hint=omitted_hint)
        header = view.text('diplomat.panel.shared', host=host_name, period=observation['period'],
                           treasury=view.receipts.money(stocks_of(facts).get(GOLD, 0)))
        return header + '\n\n' + board

    def diplomat_host_panel(self, ident, *, sections=None):
        with self.lock:
            host = self.diplomat_call('read', ident)['host']
            if host is None:
                raise ValueError('徒步途中没有驻在国，抵达后可看首辅面板。')
            observation = self.player(host).observe()
            host_name = self.roster[host]['name']
        return self._host_panel(self._host_view(host), observation, host_name, sections=sections)

    def _audience_panels(self, view, player, turn, host_name, *, meeting=None, sections=None):
        with self.lock:
            observation = player.observe()
            personal = turn.observe()['facts'] if meeting is not None else None
        board = self._host_panel(view, observation, host_name, court_audience=True, sections=sections)
        if meeting is None:
            return [board]
        text = turn.client.ui.text
        opening = text(f'diplomat.opening.{meeting["kind"]}', period=turn.period, host=host_name,
                       role=text(f'content.{meeting["role"]}'))
        return [opening + '\n\n' + board, personal_panel(turn.client.ui.receipts, personal, in_audience=True)]

    def _notify_audience_end(self, turn, host, role, round_number, report, replay, transcript):
        client = turn.client
        text = client.ui.text
        message = text('diplomat.dialogue.dismissed', host=host, role=text(f'content.{role}'), period=turn.period)
        replay.calls += 1
        message = (f'会谈第 {round_number}/{AUDIENCE_LIMIT} 轮，个人调用第 {replay.calls}/{CALL_LIMIT} 次。'
                   + message)
        latest = transcript[replay.transcript_cursor:]
        tools = [Tool('obey', obey, description=text('diplomat.dialogue.obey')).schema()]

        def log_thought(thought, *, interrupted, discarded):
            report('thought', speaking='diplomat', round=round_number, phase='接见结束',
                   text=thought, interrupted=interrupted)

        try:
            # The court has already ended the meeting. This request only informs the visitor.
            if client.external_agent is not None:
                def submit(action, arguments):
                    if action != 'obey' or arguments != {}:
                        raise TurnInputError('退场通知只能确认 obey')
                    return {'done': True}
                _, stats = client.agent_request(turn.period, message, {'latest_speech': latest}, tools, submit)
            else:
                closing = [{'role': 'user', 'content': json.dumps({'public_transcript_entry': row}, ensure_ascii=False)}
                           for row in latest]
                closing.append({'role': 'user', 'content': message})
                _, stats = client._chat_turn([*replay.messages, *closing], tools,
                                             period=turn.period, phase='接见结束', private_context=(1, ''),
                                             on_thought=log_thought,
                                             request_overrides={'api_retries': 1, 'anthropic_tail_max': 0})
                client._usage(stats)
            report('usage', speaking='diplomat', **client.request_usage(
                stats, period=turn.period, phase='audience_close', step=round_number))
        except Exception as exc:
            turn.report_fault('密谈结束通知', exc, stage=f'{host}{ROLE_NAMES[role]}')
            if isinstance(exc, (EndpointError, TimeoutError)):
                exc.abort_turn = True
                raise

    def _audience(self, turn, meeting, *, report):
        role = meeting['role']
        national = self.clients[turn.host]
        dual_monarch = role == 'monarch' and hasattr(national, 'monarch')
        court = national.monarch if dual_monarch else national
        title = ROLE_NAMES[role]
        player = self.player(turn.host)
        host_name = self.roster[turn.host]['name']
        visitor = turn.client.cfg['name']
        context = {'period': turn.period, 'host': host_name, 'diplomat': visitor,
                   'reason': meeting['text'], 'role': role}
        view = self._host_view(turn.host)
        visitor_system = (f'你是纵横家{visitor}，正接受{title}接见。当前只进行密谈，每方最多五次发言、20 次调用。'
                          '每次发言前先看驻在国首辅面板，再看独立的个人面板。按国库、个人钱袋和各自账目分别核算。'
                          + turn.client.ui.text('diplomat.dialogue.speech_only') +
                          '用结束工具结束会谈。'
                          '根据你自己的打算决定如何交谈，可以追问、谈条件，也可以改变主意。')
        if hasattr(national, 'monarch'):
            visitor_system += '首辅在授权内处理政务，国策修订由君主决定。'
        court_system = (f'你是 {host_name} 的{title}。当前国事行动暂缓，每次发言前看当下首辅面板。'
                        f'现在接见纵横家{visitor}。核对本国国策与证据。'
                        + court.ui.text('diplomat.dialogue.speech_only') +
                        '你可询问、拒绝，或用 award 以国库支付有价值的建议。单独打赏后请根据回执在同一轮继续发言。'
                        '要结束时可用 end_audience。'
                        '单次接见每方最多五次发言、20 次调用，每轮只有一条答复。')
        identity = court.ui.text('llm.system' if court.ui.role == 'player' else 'llm.system.' + court.ui.role)
        court_system = '\n'.join(filter(None, (identity, court.cfg.get('system_prompt'),
                                              court.cfg.get('extra_summary'), court_system)))
        visitor_replay = AudienceReplay()
        minister = role == 'minister' and hasattr(court, 'record_audience')
        court_replay = AudienceReplay(record_exchanges=minister)
        visitor_sections = {}
        court_sections = {}
        transcript = []
        interrupted = False
        dismissed_round = None

        def diagnostic(exc, *, action):
            self.record_fault(action, exc, actor=turn.host,
                              stage=f'{visitor}与{host_name}{title} · '
                                    f'第 {round_number}/{AUDIENCE_LIMIT} 轮 · {speaker} · {model}')

        def report_retry(exc, number):
            diagnostic(exc, action=f'密谈发言重试 {number}/{AUDIENCE_RETRIES}')

        def report_thought(speaking):
            def log_thought(text, *, interrupted, discarded):
                report('thought', speaking=speaking, round=round_number, phase='密谈',
                       text=text, interrupted=interrupted)
            return log_thought

        def record_court_reply(text, amount):
            statement = {'speaker': role, 'text': text}
            payment_notice = None
            if amount:
                try:
                    payment = self.diplomat_call('pay', turn.host, turn.actor, amount,
                                                 text='接见酬金', audience=True)
                except ValueError as exc:
                    statement['payment'] = {'ok': False, 'message': str(exc)}
                    payment_notice = {'reason': str(exc)}
                else:
                    statement['payment'] = {'ok': True, 'amount': payment['amount']}
                    payment_notice = {'event': wire(payment['event'])}
            if text or amount:
                transcript.append(statement)
            if text:
                report('spoken', speaking=role, round=round_number, text=text)
            if payment_notice is not None:
                report('payment', speaking=role, round=round_number, **payment_notice)
            return statement.get('payment')

        try:
            for round_number in range(1, AUDIENCE_LIMIT + 1):
                speaker = f'{visitor}（纵横家）'
                model = turn.client.cfg['model']
                visiting = reply(turn.client, visitor_system, context, transcript,
                                 panels=lambda: self._audience_panels(view, player, turn, host_name, meeting=meeting,
                                                                      sections=visitor_sections),
                                 review_panels=visitor_sections,
                                 on_request=lambda n, limit: report('waiting', speaking='diplomat', round=round_number,
                                                             call=n, call_limit=limit),
                                 round_number=round_number, court=False, report_retry=report_retry,
                                 on_thought=report_thought('diplomat'), replay=visitor_replay,
                                 on_usage=lambda stats,attempt:report('usage',speaking='diplomat',
                                     **turn.client.request_usage(stats,period=turn.period,phase='audience',
                                                                 step=round_number,attempt=attempt)))
                if visiting['text']:
                    transcript.append({'speaker': 'diplomat', 'text': visiting['text']})
                    report('spoken', speaking='diplomat', round=round_number, text=visiting['text'])
                visitor_replay.finish_speech(None, visiting['done'], transcript)
                if not visiting['text'] and visiting['done']:
                    break
                speaker = f'{host_name}{title}'
                model = court.cfg['model']
                answer = reply(court, court_system, context, transcript,
                               panels=lambda: self._audience_panels(view, player, turn, host_name, sections=court_sections),
                               review_panels=court_sections,
                               on_request=lambda n, limit: report('waiting', speaking=role, round=round_number,
                                                           call=n, call_limit=limit),
                               round_number=round_number, court=True, closing=visiting['done'],
                               report_retry=report_retry, on_thought=report_thought(role),
                               replay=court_replay, on_award=lambda amount: record_court_reply('', amount),
                               on_usage=lambda stats,attempt:report('usage',speaking=role,
                                   **court.request_usage(stats,period=turn.period,phase='audience',
                                                        step=round_number,attempt=attempt)))
                payment = record_court_reply(answer['text'], answer['award'])
                court_replay.finish_speech(payment, answer['done'], transcript)
                if answer['done'] and not visiting['done']:
                    dismissed_round = round_number
                if visiting['done'] or answer['done']:
                    break
        except Exception as exc:
            interrupted = True
            diagnostic(exc, action='密谈')
            if getattr(exc, 'abort_turn', False):
                raise
        finally:
            report('close')
        if minister:
            court.record_audience(court_replay.exchanges)
        self.diplomat_call('finish_audience', turn.actor, role, wire(transcript), interrupted=interrupted)
        if dismissed_round is not None and visitor_replay.calls < CALL_LIMIT:
            self._notify_audience_end(turn, host_name, role, dismissed_round, report, visitor_replay, transcript)
        dialogue = dialogue_text(self.presentation.text, transcript, visitor, host_name)
        memory.record(turn.client.state.history, turn.period, dialogue)
        memory.record(court.state.history, turn.period, dialogue)
        return {'status': 'interrupted' if interrupted else 'completed', 'dialogue': dialogue}
