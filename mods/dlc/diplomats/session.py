"""A country's normal turn ends before its visitors get their independent slots."""
from functools import cached_property
import json
from time import monotonic

from clients import memory
from clients.provider import EndpointError
from engine.api import BoundPlayer, api_entry
from engine.player import API_VERSION, wire
from engine.runtime import Tool
from engine.session import SaveFormatError
from mods.native.session import NativeSession
from .client import DiplomatClient, DiplomatTurn
from .config import require_nations
from .library import DiplomatLibrary, library_path
from .ranking import calculate
from .office import AUDIENCE_LIMIT, CAPABILITY, positive_gold, text_field

ROLE_NAMES = {'monarch': '君主', 'minister': '首辅'}


def audience_reply(world, actor, text: str, done: bool = False):
    pass


def court_reply(world, actor, text: str, done: bool = False, award: int = 0):
    pass


DIPLOMAT_REPLY = Tool('audience_reply', audience_reply, description='当面发言。text 最多 1200 字；done 为真表示本轮回复后结束接见。')
COURT_REPLY = Tool('audience_reply', court_reply, description='当面发言。text 最多 1200 字；可用 award 从国库批准支付整数金币。done 为真表示结束接见。')


def reply(client, system, context, transcript, *, round_number, court, closing=False, on_continuation_error=None):
    tool = COURT_REPLY if court else DIPLOMAT_REPLY
    after_this = 0 if closing else AUDIENCE_LIMIT - round_number
    other_left = 0 if closing else after_this + (0 if court else 1)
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
    request = {'facts': context, 'meeting': status, 'public_transcript': transcript}
    msg, stats = client._chat_turn(
        [{'role': 'system', 'content': system},
         {'role': 'user', 'content': json.dumps(request, ensure_ascii=False)}],
        [tool.schema()], on_continuation_error=on_continuation_error)
    client._usage(stats)
    calls = msg.get('tool_calls') or []
    if not calls:
        return {'text': text_field(msg.get('content'), limit=1200), 'done': False, 'award': 0}
    if len(calls) != 1 or calls[0].get('function', {}).get('name') != 'audience_reply':
        raise ValueError('每轮接见只能实际发言一次')
    args = json.loads(calls[0]['function'].get('arguments') or '{}')
    bound = tool.prepare(None, None, args)
    bound.apply_defaults()
    text = text_field(bound.arguments['text'], limit=1200)
    award = bound.arguments.get('award', 0)
    if award:
        positive_gold(award)
    return {'text': text, 'done': bound.arguments['done'], 'award': award}


def decide_invitation(actor, diplomat, accept: bool):
    pass


INVITATION_REPLY = Tool('decide_invitation', decide_invitation,
                        description='同意或拒绝召见。拒绝保留本回合的普通活动机会。')


class DiplomatPlayer(BoundPlayer):
    def __init__(self, session, player):
        super().__init__(session, player.actor, player.generation)
        self.session = session
        self.summoning_as_monarch = False

    @api_entry
    def submit(self, action, arguments=None):
        receipt = super().submit(action, arguments)
        if action == 'court' and receipt['ok'] and isinstance(arguments, dict):
            return self.session.after_court(self, arguments, receipt)
        return receipt

    @api_entry
    def call_api(self, capability=None, method=None, arguments=None, action_label=None, **extra):
        if capability == CAPABILITY and method == 'court' and (arguments is None or isinstance(arguments, dict)):
            receipt = self.submit('court', {**(arguments or {}), **extra})
            return {**receipt, 'action': action_label or (arguments or {}).get('action', 'court')}
        return super().call_api(capability, method, arguments, action_label, **extra)

    def court_as_monarch(self, arguments):
        self.summoning_as_monarch = True
        try:
            return self.submit('court', arguments)
        finally:
            self.summoning_as_monarch = False


class DiplomatSession(NativeSession):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.diplomat_configs = {row['id']: row for row in self.cfg['diplomats']}
        self.diplomat_clients = {}
        self._watch_diplomats = False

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
        self.diplomat_call('initialize', self.diplomat_configs.values())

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
            raise SaveFormatError('接见角色与存档不一致')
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
        ranking = calculate(self, state['people'])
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

    def _chief_marshal(self, actor):
        client = self.clients.get(actor)
        return bool(hasattr(client, 'monarch') and not client.monarch_in_control(self.clock()))

    def _rejection(self, player, action, message, code, data=None):
        return {'api': API_VERSION, 'actor': player.actor, 'action': action, 'period': self.clock(),
                'ok': False, 'status': 'rejected', 'message': message, 'code': code, 'data': data}

    def _pending_end(self, player, action):
        if not self._chief_marshal(player.actor) or not player.action_state()['can_act']:
            return None
        pending = self.diplomat_call('pending_minister', player.actor)
        if pending:
            return self._rejection(player, action, '请先同意或拒绝尚未处理的请见首辅待办。',
                                   'unanswered_audience', pending)
        return None

    def submit(self, player, action, arguments, next_submit):
        if action == 'end_turn':
            denied = self._pending_end(player, action)
            if denied:
                return denied
        if action == 'court' and isinstance(arguments, dict) and player.action_state()['can_act']:
            client = self.clients.get(player.actor)
            verb = arguments.get('action')
            if 'diplomat' in arguments:
                try:
                    arguments['diplomat'] = self.diplomat_call('resolve_diplomat', arguments['diplomat'])
                except ValueError as exc:
                    return self._rejection(player, action, str(exc), 'invalid_diplomat')
            minister = self._chief_marshal(player.actor)
            if verb == 'invite':
                role = 'minister' if minister and not getattr(player, 'summoning_as_monarch', False) else 'monarch'
                if arguments.get('role') not in ('', None, role):
                    return self._rejection(player, action, '主动召见须使用本人身份。', 'audience_role')
                arguments['role'] = role
            if verb in ('accept', 'decline') and hasattr(client, 'monarch') and not minister:
                return self._rejection(player, action, '双执政国家的请见申请由首辅答复。', 'audience_role')
            if verb == 'accept' and minister:
                pending = next((r['audience'] for r in self.diplomat_call('status', player.actor)['visitors']
                                if r['id'] == arguments.get('diplomat')), None)
                if pending and pending['role'] == 'monarch':
                    budget = client._budget(self.clock())
                    if not budget['remaining']:
                        text = client._budget_text(budget) + ' 可保留待办或拒绝本次请见。'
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
        emit = self._emit if watching else None
        visitor = f'{client.cfg["name"]}（纵横家）'
        court = f'{self.roster[host]["name"]}{ROLE_NAMES[role]}'

        def report(stage, *, speaking=None, **fields):
            if watching:
                self.report_model(host, 'audience', {
                    'stage': stage, 'period': turn.period, 'visitor': visitor,
                    'court': court, 'limit': AUDIENCE_LIMIT,
                    'speaker': visitor if speaking == 'diplomat' else court, **fields,
                })

        if verb == 'invite':
            report('consent', speaking='diplomat')
            try:
                consent = self._invite_consent(turn, data)
            finally:
                report('close')
            if not consent:
                self.diplomat_call('take_audience', ident, host, consent=False)
                return {**receipt, 'data': {**data, 'meeting': 'declined'},
                        'message': '纵横家拒绝召见，保留本回合活动。'}

        def meet():
            meeting = self.diplomat_call('take_audience', ident, host)
            if meeting is None:
                return None
            try:
                return self._audience(turn, meeting, report=report, emit=emit)
            finally:
                self.diplomat_call('remember', ident, client.to_save())

        if verb == 'accept' and role == 'monarch' and self._chief_marshal(host):
            national = self.clients[host]
            transcript = None

            def prepare_policy():
                nonlocal transcript
                transcript = meet()
                return ('\n\n你刚接见了纵横家，请结合谈话完成当轮国策。\n'
                        + json.dumps(transcript, ensure_ascii=False)) if transcript is not None else ''

            result = national.consult(player, data['text'], meeting=prepare_policy)
            if transcript is None:
                self.diplomat_call('reopen_audience', ident, host)
                return {**receipt, 'ok': False, 'status': 'rejected', 'code': result['code'], 'message': result['message']}
            if result.get('ok'):
                national.record_coordination(player, {'reason': '接见纵横家', 'diplomat': ident}, result)
            return {**receipt, 'data': {**data, 'meeting': 'completed', 'policy': result},
                    'message': result['message']}
        transcript = meet()
        if transcript is None:
            return {**receipt, 'message': '本场接见未开始。'}
        return {**receipt, 'data': {**data, 'meeting': 'completed'}, '_private_dialogue': {'transcript': transcript}}

    def _invite_consent(self, turn, meeting):
        lines = {'host': turn.observe()['facts']['host_name'], 'role': ROLE_NAMES[meeting['role']],
                 'invitation': meeting['text'], 'wallet': turn.observe()['facts']['gold']}
        try:
            msg, stats = turn.client._chat_turn(
                [{'role': 'system', 'content': '你是纵横家。请用 decide_invitation 表示是否接受本轮召见。'},
                 {'role': 'user', 'content': json.dumps(lines, ensure_ascii=False)}],
                [INVITATION_REPLY.schema()],
                on_continuation_error=lambda exc: turn.report_fault('召见答复续写', exc,
                    stage=f'{lines["host"]}{lines["role"]} · {turn.client.cfg["model"]}'))
            turn.client._usage(stats)
            calls = msg.get('tool_calls') or []
            if len(calls) != 1 or calls[0].get('function', {}).get('name') != 'decide_invitation':
                raise ValueError('召见答复必须调用 decide_invitation 一次')
            arguments = json.loads(calls[0]['function'].get('arguments') or '{}')
            if not isinstance(arguments, dict) or set(arguments) != {'accept'} or not isinstance(arguments['accept'], bool):
                raise ValueError('召见答复的 accept 必须为布尔值')
            return arguments['accept']
        except (EndpointError, TimeoutError, ValueError, TypeError) as exc:
            turn.report_fault('答复召见', exc, stage=f'{lines["host"]}{lines["role"]} · {turn.client.cfg["model"]}')
            return False

    def _play_actor(self, actor, *, emit, **callbacks):
        started = monotonic()
        receipts = super()._play_actor(actor, emit=emit, **callbacks)
        court_seconds = monotonic() - started
        if actor not in self.actors():
            return receipts
        state = self.player(actor).action_state()
        if not state['active'] or state['can_act']:
            return receipts
        private = any(client.kind == 'human' for client in self.clients.values())
        for ident in self.diplomat_call('visitors', actor):
            if self.diplomat_call('begin', ident, actor):
                self._diplomat_slot(ident, actor, emit=None if private else emit,
                                    watch=self._watch_diplomats and not private, court_seconds=court_seconds)
        return receipts

    def _diplomat_slot(self, ident, host, *, emit, watch, court_seconds):
        client = self.diplomat_clients[ident]
        started = monotonic()

        def report(event, **fields):
            return self.report_model(host, 'diplomat', {'actor': ident, 'event': event, 'fields': fields})

        turn = DiplomatTurn(self, client, ident, host, report=report if watch else None)
        options = {}
        if watch:
            report('start', host=host, court_seconds=court_seconds)
            options = {
                'on_result': lambda action, arguments, receipt: report(
                    'receipt', action=action, arguments=arguments, receipt=receipt),
                'on_call': lambda step, receipts: report('batch', step=step, receipts=receipts),
            }
        elif emit:
            emit(f'【纵横家】{client.cfg["name"]} · {self.roster[host]["name"]} · 活动 · {client.cfg["model"]}')
            options['on_result'] = lambda _, __, receipt: self._diplomat_receipt(emit, client, receipt)

        try:
            client.play(turn, **options)
        except (EndpointError, TimeoutError) as exc:
            turn.report_fault('纵横家活动', exc, stage=f'驻{self.roster[host]["name"]} · {client.cfg["model"]}')
            text = f'【纵横家】{client.cfg["name"]} 的模型请求失败，本期结束。'
            if watch:
                report('text', text=text)
            elif emit:
                emit(text)
        finally:
            turn.ended = True
            self.diplomat_call('remember', ident, client.to_save())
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

    def _audience(self, turn, meeting, *, report, emit):
        role = meeting['role']
        national = self.clients[turn.host]
        court = national.monarch if role == 'monarch' and hasattr(national, 'monarch') else national
        title = ROLE_NAMES[role]
        player = self.player(turn.host)
        government = player.query('government')
        personal = turn.observe()['facts']
        context = {'period': turn.period, 'host': personal['host_name'], 'diplomat': personal['name'],
                   'reason': meeting['text'], 'policy': government['plan'],
                   'intelligence': turn.call('current_intelligence', turn.actor)}
        visitor_context = {**context, 'wallet': personal['gold'], 'routes': personal['routes'],
                           'recent_history': personal['recent_history']}
        visitor_system = (f'你是纵横家，正接受{title}接见。当前只进行密谈，每方最多八次发言。'
                          '可结合该国国策和当期谍报，当面提出改革方案，讲清证据、代价和实施条件。')
        court_system = (f'你是 {personal["host_name"]} 的{title}。当前国事行动暂缓。'
                        '现在接见一名纵横家，核对本国国策与证据。你可询问、拒绝，或用 award 以国库支付有价值的建议。'
                        '单次接见每方最多八次发言，每轮只有一条答复。')
        transcript = []
        interrupted = False

        def diagnostic(exc, *, action):
            self.record_fault(action, exc, actor=turn.host,
                              stage=f'{personal["name"]}与{personal["host_name"]}{title} · '
                                    f'第 {round_number}/{AUDIENCE_LIMIT} 轮 · {speaker} · {model}')

        def continuation_error(exc):
            diagnostic(exc, action='密谈续写')

        try:
            for round_number in range(1, AUDIENCE_LIMIT + 1):
                speaker = f'{personal["name"]}（纵横家）'
                model = turn.client.cfg['model']
                report('waiting', speaking='diplomat', round=round_number)
                visiting = reply(turn.client, visitor_system, visitor_context, transcript,
                                 round_number=round_number, court=False, on_continuation_error=continuation_error)
                transcript.append({'speaker': 'diplomat', 'text': visiting['text']})
                report('spoken', speaking='diplomat', round=round_number, text=visiting['text'])
                speaker = f'{personal["host_name"]}{title}'
                model = court.cfg['model']
                report('waiting', speaking=role, round=round_number)
                answer = reply(court, court_system, context, transcript,
                               round_number=round_number, court=True, closing=visiting['done'],
                               on_continuation_error=continuation_error)
                statement = {'speaker': role, 'text': answer['text']}
                if answer['award']:
                    try:
                        payment = self.diplomat_call('pay', turn.host, turn.actor, answer['award'], text='接见酬金')
                    except ValueError as exc:
                        statement['payment'] = {'ok': False, 'message': str(exc)}
                    else:
                        statement['payment'] = {'ok': True, 'amount': payment['amount']}
                        visitor_context['wallet'] += payment['amount']
                transcript.append(statement)
                report('spoken', speaking=role, round=round_number, text=answer['text'])
                if visiting['done'] or answer['done']:
                    break
        except (EndpointError, TimeoutError, ValueError, TypeError) as exc:
            interrupted = True
            diagnostic(exc, action='密谈')
        finally:
            report('close')
        self.diplomat_call('finish_audience', turn.actor, role, wire(transcript), interrupted=interrupted)
        if emit:
            result = '接见中断' if interrupted else '接见结束'
            emit(f'【纵横家】{personal["name"]} · {title}{result} · 双方共发言 {len(transcript)} 次')
        memory.record(turn.client.state.history, turn.period,
                      json.dumps({'audience': context['host'], 'transcript': transcript}, ensure_ascii=False))
        memory.record(court.state.history, turn.period,
                      json.dumps({'audience': turn.actor, 'transcript': transcript}, ensure_ascii=False))
        return transcript
