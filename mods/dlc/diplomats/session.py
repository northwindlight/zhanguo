"""A country's normal turn ends before its visitors get their independent slots."""
import json

from clients import memory
from clients.provider import EndpointError
from engine.player import wire
from engine.runtime import Tool
from engine.session import SaveFormatError
from mods.native.session import NativeSession
from .client import DiplomatClient, DiplomatTurn, GUIDE
from .office import AUDIENCE_LIMIT, CAPABILITY, positive_gold, text_field

ROLE_NAMES = {'monarch': '君主', 'minister': '首辅'}


def audience_reply(world, actor, text: str, done: bool = False):
    pass


def court_reply(world, actor, text: str, done: bool = False, award: int = 0):
    pass


DIPLOMAT_REPLY = Tool('audience_reply', audience_reply, description='当面发言。text 最多 1200 字；done 为真表示本轮回复后结束接见。')
COURT_REPLY = Tool('audience_reply', court_reply, description='当面发言。text 最多 1200 字；可用 award 从国库批准支付整数金币。done 为真表示结束接见。')


def reply(client, system, context, transcript, *, court):
    tool = COURT_REPLY if court else DIPLOMAT_REPLY
    request = {'facts': context, 'public_transcript': transcript}
    msg, stats = client._provider().chat_turn(
        [{'role': 'system', 'content': system},
         {'role': 'user', 'content': json.dumps(request, ensure_ascii=False)}],
        [tool.schema()], client._request_config())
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


class DiplomatSession(NativeSession):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.diplomat_configs = {row['id']: row for row in self.cfg['diplomats']}
        self.diplomat_clients = {}

    def _diplomat_models(self, records=None):
        return {ident: DiplomatClient(cfg, records.get(ident) if records is not None else None, ui=self.presentation)
                for ident, cfg in self.diplomat_configs.items()}

    def diplomat_call(self, method, *args, **kwargs):
        return self.runtime.object_call(self.world, CAPABILITY, method, *args, **kwargs)

    def start(self):
        self.diplomat_clients = self._diplomat_models()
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
        people = self.diplomat_call('to_save')['people']
        expected = {ident: row['name'] for ident, row in self.diplomat_configs.items()}
        if {ident: person['name'] for ident, person in people.items()} != expected:
            raise SaveFormatError('纵横家名单与存档不一致')
        roles = {}
        for actor, client in self.clients.items():
            roles[actor] = (['minister', 'monarch'] if hasattr(client, 'monarch') else ['monarch']) if client.kind == 'llm' else []
        if roles != self.diplomat_call('to_save')['roles']:
            raise SaveFormatError('接见角色与存档不一致')
        try:
            self.diplomat_clients = self._diplomat_models({ident: p['model_state'] for ident, p in people.items()})
        except (TypeError, ValueError, KeyError) as exc:
            raise SaveFormatError('纵横家模型状态无效') from exc

    def _parallel_action(self, on_batch, on_human):
        return not self.diplomat_configs and super()._parallel_action(on_batch, on_human)

    def _human_parallel(self, on_human, on_batch):
        return not self.diplomat_configs and super()._human_parallel(on_human, on_batch)

    def cycle(self, **callbacks):
        receipts = super().cycle(**callbacks)
        self.diplomat_call('advance_visitors')
        return receipts

    def _play_actor(self, actor, *, emit, **callbacks):
        receipts = super()._play_actor(actor, emit=emit, **callbacks)
        if actor not in self.actors():
            return receipts
        state = self.player(actor).action_state()
        if not state['active'] or state['can_act']:
            return receipts
        private = any(client.kind == 'human' for client in self.clients.values())
        for ident in self.diplomat_call('visitors', actor):
            if self.diplomat_call('begin', ident, actor):
                self._diplomat_slot(ident, actor, emit=None if private else emit)
        return receipts

    def _diplomat_slot(self, ident, host, *, emit):
        client = self.diplomat_clients[ident]
        turn = DiplomatTurn(self, client, ident, host)
        meeting = self.diplomat_call('take_audience', ident)
        if emit:
            what = '接见' if meeting else '活动'
            emit(f'【纵横家】{client.cfg["name"]} · {self.roster[host]["name"]} · {what} · {client.cfg["model"]}')
        try:
            if meeting:
                self._audience(turn, meeting, emit=emit)
            else:
                client.play(turn, on_result=(lambda _, __, receipt: self._diplomat_receipt(emit, client, receipt)) if emit else None)
        except EndpointError:
            if emit:
                emit(f'【纵横家】{client.cfg["name"]} 的模型请求失败，本期结束。')
        finally:
            turn.ended = True
            self.diplomat_call('remember', ident, client.to_save())

    @staticmethod
    def _diplomat_receipt(emit, client, receipt):
        action = receipt['action']
        if action != 'query':
            data = receipt['data'] or {}
            note = receipt['message'] or (f'花费 {data["fee"]} 金' if 'fee' in data else '已记录')
            emit(f'【纵横家】{client.cfg["name"]} · {action} · {note}')

    def _audience(self, turn, meeting, *, emit):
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
        visitor_system = GUIDE + f'\n你正接受{title}接见。当前只进行面谈。每方最多八次发言。'
        court_system = (f'你是 {personal["host_name"]} 的{title}。正常国事已结束。'
                        '现在接见一名纵横家，核对本国国策与证据。你可询问、拒绝，或用 award 以国库支付有价值的建议。'
                        '单次接见每方最多八次发言，每轮只有一条答复。')
        transcript = []
        interrupted = False
        try:
            for _ in range(AUDIENCE_LIMIT):
                visiting = reply(turn.client, visitor_system, visitor_context, transcript, court=False)
                transcript.append({'speaker': 'diplomat', 'text': visiting['text']})
                answer = reply(court, court_system, context, transcript, court=True)
                statement = {'speaker': role, 'text': answer['text']}
                if answer['award']:
                    try:
                        payment = self.diplomat_call('pay', turn.host, turn.actor, answer['award'], text=answer['text'])
                    except ValueError as exc:
                        statement['payment'] = {'ok': False, 'message': str(exc)}
                    else:
                        statement['payment'] = {'ok': True, 'amount': payment['amount']}
                        visitor_context['wallet'] += payment['amount']
                transcript.append(statement)
                if visiting['done'] or answer['done']:
                    break
        except (EndpointError, ValueError, TypeError):
            interrupted = True
        self.diplomat_call('finish_audience', turn.actor, role, wire(transcript), interrupted=interrupted)
        if emit:
            result = '接见中断' if interrupted else '接见结束'
            emit(f'【纵横家】{personal["name"]} · {title}{result} · 双方共发言 {len(transcript)} 次')
        memory.record(turn.client.state.history, turn.period,
                      json.dumps({'audience': context['host'], 'transcript': transcript}, ensure_ascii=False))
