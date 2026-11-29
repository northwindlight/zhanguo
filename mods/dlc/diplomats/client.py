"""The diplomat has its own provider, replay and narrowly scoped game handle."""
import json
from pathlib import Path

from clients.llm import LLMClient
from engine.player import API_VERSION
from engine.runtime import Tool
from .office import letter_fee

GUIDE = Path(__file__).with_name('guide.md').read_text(encoding='utf-8')


def query(turn, actor, panel: str = 'state', arguments: dict | None = None):
    return turn.query(panel, arguments)


def write_letter(turn, actor, target: str, text: str):
    return turn.call('write_letter', actor, target, text)


def request_funds(turn, actor, amount: int, text: str):
    return turn.call('request_funds', actor, amount, text)


def request_audience(turn, actor, text: str, role: str = ''):
    return turn.call('request_audience', actor, role, text)


def donate(turn, actor, amount: int, text: str = ''):
    return turn.call('donate', actor, amount, text)


def travel(turn, actor, target: str, mode: str = 'paid'):
    result = turn.call('travel', actor, target, mode)
    turn.ended = True
    return result


def propose_reform(turn, actor, text: str):
    return turn.call('propose_reform', actor, text)


def end_turn(turn, actor, summary: str = ''):
    turn.ended = True
    return {'text': summary.strip() or '结束本期活动。'}


TOOLS = {tool.name: tool for tool in (
    Tool('query', query, description='state 查个人余额，host 查驻在国当期谍报，panels 列查询项，travel_quote 传 arguments.target 报价并核对徒步回合，letter_quote 传 arguments.text，inbox 查各国来信与赠金，notices 查个人通知，history 查个人活动，guide 查《纵横家指南》，manual 查本局游戏说明书。'),
    Tool('write_letter', write_letter, description='给存续国家写私人署名信，费用为 5 金加每满十字 1 金，支付后即入收件国信箱。'),
    Tool('request_funds', request_funds, description='向当前驻在国执政者正式请求 amount 金，text 写明目的、证据和对该国的收益。只有对方实际批准支付才到账。'),
    Tool('request_audience', request_audience, description='向驻在国朝廷申请接见。会谈在朝廷批准时的国事回合内进行，并占用该期个人活动。role 可选 monarch（君主）或 minister（首辅），省略用默认角色。'),
    Tool('donate', donate, description='从个人钱袋向驻在国国库献金。可填 text 说明用途。'),
    Tool('travel', travel, description='前往存续异国，结束本期活动。mode=paid 支付车马费后即可抵达。钱不够时可用 mode=walk，免费、耗费距离折算的回合数，途中不行动。'),
    Tool('propose_reform', propose_reform, description='向驻在国君主或首辅免费送达改革建议，写明事实、执行顺序、代价和检验办法。'),
    Tool('end_turn', end_turn, description='结束本期活动。summary 记录下期要跟进的承诺、收入与离境准备。'),
)}


class DiplomatClient(LLMClient):
    kind = 'diplomat'
    version = '1'

    def __init__(self, cfg, state=None, *, ui):
        super().__init__(cfg, record=state, ui=ui, role='diplomat')

    def _system(self, player):
        return GUIDE + '\n你的名字是 ' + self.cfg['name'] + '。'

    def _tail(self, obs, batch, tool_tokens):
        return json.dumps(obs['facts'], ensure_ascii=False), None

    def _schemas(self, player):
        return [tool.schema() for tool in TOOLS.values()]

    def _arguments(self, arguments):
        return arguments

    def _continue_prompt(self):
        return '查阅本期形势，按工具回执行动。如果已无合适行动，请结束回合。'


class DiplomatTurn:
    api_version = API_VERSION

    def __init__(self, session, client, actor, host):
        self.session = session
        self.client = client
        self.actor = actor
        self.host = host
        self.period = session.clock()
        self.ended = False
        self.routes = self.call('routes', host)

    def call(self, method, *args):
        return self.session.diplomat_call(method, *args)

    def _office(self, method, *args):
        return self.session.diplomat_call(method, self.actor, *args)

    def observe(self):
        p = self._office('read')
        facts = {key: p[key] for key in ('name', 'host', 'gold', 'funds', 'audience')}
        facts['period'] = self.period
        facts['host_name'] = self.session.roster[p['host']]['name'] if p['host'] is not None else '徒步途中'
        if p['journey']:
            facts['journey'] = p['journey']
        facts['recent_history'] = [
            {**{key: value for key, value in row.items() if key not in ('turns', 'text')},
             **({'text': row['text'][:250]} if 'text' in row else {}),
             **({'turns': len(row['turns']), 'last': row['turns'][-1]['text'][:250] if row['turns'] else ''} if 'turns' in row else {})}
            for row in p['history'][-4:]
        ]
        facts['recent_notices'] = p['notices'][-6:]
        facts['recent_inbox'] = [{**message, 'text': message['text'][:250]} for message in p['inbox'][-4:]]
        if not self.ended:
            facts['roles'] = self.call('status', self.host)['roles']
            facts['routes'] = {key: {'name': self.session.roster[key]['name'], **terms}
                               for key, terms in self.routes.items()}
        return {'actor': self.actor, 'period': self.period, 'can_act': not self.ended, 'facts': facts}

    def events(self, cursor=0):
        return {'cursor': cursor, 'items': []}

    def rules(self, topic=''):
        return []

    def query(self, panel, arguments=None):
        args = {} if arguments is None else arguments
        if not isinstance(args, dict):
            raise ValueError('arguments 须为对象')
        if panel == 'state':
            return self.observe()['facts']
        if panel == 'guide':
            return GUIDE
        if panel in ('history', 'inbox', 'notices'):
            return self._office('read')[panel]
        if panel == 'manual':
            return self.session.runtime.object_call(self.session.world, 'native:manuals', 'read', 'manual')['body']
        if panel == 'memory':
            return self.client.search_memory(**args)
        if panel == 'travel_quote':
            if set(args) != {'target'}:
                raise ValueError('travel_quote 需要 arguments.target')
            return self._office('quote', args['target'])
        if panel == 'letter_quote':
            if set(args) != {'text'}:
                raise ValueError('letter_quote 需要 arguments.text')
            return {'fee': letter_fee(args['text']), 'gold': self._office('read')['gold']}
        if panel == 'panels':
            return ['state', 'host', 'inbox', 'notices', 'history', 'memory', 'guide', 'manual', 'travel_quote', 'letter_quote']
        if panel == 'host':
            if args:
                raise ValueError('host 只查询当前驻在国，无需参数')
            return self._office('current_intelligence')
        raise ValueError('未知查询项，请查 panels；只提供驻在国当期谍报和个人记录')

    def submit(self, action, arguments):
        base = {'api': API_VERSION, 'actor': self.actor, 'period': self.period, 'action': action}
        try:
            with self.session.lock:
                if self.ended or self.session.clock() != self.period:
                    raise ValueError('纵横家活动已经结束')
                if not isinstance(action, str) or action not in TOOLS:
                    raise ValueError('此动作不属于纵横家')
                data = TOOLS[action].call(self, self.actor, arguments)
        except (ValueError, TypeError) as exc:
            return {**base, 'ok': False, 'status': 'rejected', 'code': 'invalid_arguments', 'message': str(exc), 'data': None}
        return {**base, 'ok': True, 'status': 'effective', 'code': None, 'message': '', 'data': data}
