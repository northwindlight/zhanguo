"""The diplomat has its own provider, replay and narrowly scoped game handle."""
from pathlib import Path
import re
from threading import RLock

from clients import memory
from clients.context import est_tokens
from clients.llm import LLMClient
from engine.player import API_VERSION
from engine.runtime import Tool
from engine.session import SaveFormatError
from .office import AUDIENCE_ROLE_DESCRIPTION, audience_role, COURT_CLOSED, COURT_OPENS, OBSERVER, LETTER_CHARS_PER_GOLD, REPORT_FEE, court_open, letter_fee, peer_meeting_terms
from .presentation import personal_panel
from .strategy import PROMPT as STRATEGY_PROMPT
from .tips import diplomat_tip

GUIDE_ORIGINAL = Path(__file__).with_name('guide.md').read_bytes().decode('utf-8')
STRATEGY = Path(__file__).with_name('strategy.md').read_bytes().decode('utf-8')
GUIDE = GUIDE_ORIGINAL + '\n\n' + STRATEGY
GUIDE_MESSAGES = (
    '这是给你阅读的一次性《战国纵横家指南》原文和新增《谋略篇》。'
    '费用、权限、时序和胜利条件以本局工具、回执与游戏说明书附录为准。\n\n' + GUIDE,
    '你已经读过《战国纵横家指南》原文。这是新增的《谋略篇》，随本次活动送达一次。\n\n' + STRATEGY,
    '',
)
GUIDE_TOKENS = tuple(est_tokens(message) if message else 0 for message in GUIDE_MESSAGES)
GUIDE_REVISION = len(GUIDE_MESSAGES) - 1
LEGACY_PLAN_PANEL = re.compile(r"^(?:【国策规划】|\[Plan\])\s*$", re.MULTILINE)


def query(turn, actor, panel: str = 'state', arguments: dict | None = None):
    return turn.query(panel, arguments)


def write_letter(turn, actor, target: str, text: str):
    return turn.call('write_letter', actor, target, text)


def request_funds(turn, actor, amount: int, text: str):
    return turn.call('request_funds', actor, amount, text)


def require_audience_role(turn, actor, arguments):
    arguments['role'] = audience_role(arguments.get('role'))
    return arguments


def request_audience(turn, actor, text: str, role: str):
    return turn.call('request_audience', actor, role, text)


def request_meeting(turn, actor, target: str, text: str):
    return turn.call('propose_meeting', actor, target, text)


def donate(turn, actor, amount: int, text: str = ''):
    return turn.call('donate', actor, amount, text)


def buy_report(player, actor, target: str, turn: int | None = None):
    return player.call('buy_report', actor, target, turn)


def travel(turn, actor, target: str, mode: str):
    result = turn.call('travel', actor, target, mode)
    turn.ended = True
    return result


def write_book(turn, actor, title: str, text: str, category: str = '见闻'):
    return turn.session.publish_book(actor, title, category, text)


def revise_strategy(turn, actor, text: str):
    answers = {'text': text}
    return turn.call('write_strategy', actor, answers)


def end_turn(turn, actor, summary: str = ''):
    turn.ended = True
    return {'text': summary.strip() or '结束本期活动。'}


QUERY_DESCRIPTION = 'state 查个人面板，host 刷新驻在国首辅面板（国策须在朝廷接见时查看），panels 列查询项，travel_quote 传 arguments.target 查看车马费 fee、徒步回合 walk_turns、徒步抵达回合 arrival 和能否支付车马 can_pay；出行时 mode 必填 paid（车马，付费当回合抵达）或 walk（徒步，免费按回合抵达），二选一，letter_quote 传 arguments.text，contacts 查可通信的国家和纵横家，meetings 查同处一国的同行和已约好的密谈，inbox 查收到的完整书信与赠金，并把来信标为已读，notices 查个人通知，history 查个人活动，memory 查近期个人记忆或传 arguments.query 搜关键词，arguments.limit 默认 3（1–8），reports 查私人已购经济报表，arguments.target 指定国家，arguments.turn 指定报表结束回合，guide 查《纵横家指南》，manual 查本局游戏说明书。tile、building_economics 须持当前驻在国有效特许：tile 的 arguments 传 place（地名或坐标串）或 x、y，按驻在国同款视野查看单格详情与资源容量；building_economics 的 arguments 可传 kind、level、other_slots（省略 kind 看全部），按驻在国同款口径查建筑净收益与回本 ROI。'


AUDIENCE_PARAMETERS = {
    'type': 'object',
    'properties': {
        'text': {'type': 'string'},
        'role': {'type': 'string', 'enum': ['monarch', 'minister'], 'description': AUDIENCE_ROLE_DESCRIPTION},
    },
    'required': ['text', 'role'],
    'additionalProperties': False,
}


TOOLS = {tool.name: tool for tool in (
    Tool('query', query, description=QUERY_DESCRIPTION),
    Tool('write_letter', write_letter, description=f'给存续国家或其他纵横家写私人署名信，用 contacts 取得收信人 ID。每 {LETTER_CHARS_PER_GOLD} 字 1 金，不足也按一段计费。本回合寄出，下一回合开始时送达。第 {COURT_OPENS} 回合起才可致信君主。'),
    Tool('request_funds', request_funds, description='向当前驻在国执政者正式请求 amount 金，text 简述经费的用途、所需工作和预期收益。只有对方实际批准支付才到账。'),
    Tool('request_audience', request_audience, adapter=require_audience_role, parameters=AUDIENCE_PARAMETERS,
         description=f'第 {COURT_OPENS} 回合起可向驻在国朝廷申请接见。必须用 role 明确指定接见对象，text 简述议题。提交后等待朝廷答复，最早在下回合的国事阶段处理。获准后当面谈，占用会谈当回合的个人活动。'),
    Tool('request_meeting', request_meeting, description='邀请同处一国的纵横家，target 填同行姓名或 ID，text 简述议题。'
         '对方立即选择接受或拒绝。接受后在下回合开始时直接密谈，占用双方下回合个人活动。'
         '本回合仍可正常活动。任何一方提前离开约定地点，密谈取消，双方都会收到说明。'),
    Tool('donate', donate, description='从个人钱袋向驻在国国库献金。可填 text 说明用途。'),
    Tool('buy_report', buy_report,
         description=f'从个人钱袋支付 {REPORT_FEE} 金，立即取得存续国家已发布的经济报表。target 填国家名或 contacts 中的 ID，turn 可指定报表结束回合，省略取最新一期。可免费重读；报表有采样日期，只覆盖经济、征兵和军需等历史统计，判断现役兵力和外交需另找证据。'),
    Tool('travel', travel, description='选定存续异国，必须二选一：mode="paid" 支付该路线车马费，当回合抵达并结束本期活动；mode="walk" 免费徒步，每回合走 2 格，途中自动跳过个人回合，抵达后可处理积存的来信。先用 query(panel=travel_quote) 看报价。'),
    Tool('end_turn', end_turn, description='结束本期活动。summary 记录下期要跟进的承诺、收入与离境准备。'),
)}

LIBRARY_TOOLS = {
    **TOOLS,
    'query': Tool('query', query, description=QUERY_DESCRIPTION
                  + ' library 查图书目录，可传 arguments.keyword、category、cursor；book 传 arguments.id 读书，可用 offset 续读，limit 可指定本次读取字数。'),
    'write_book': Tool('write_book', write_book, description='将自己撰写的书稿署名收入纵横家图书馆。title 为书名，text 为完整书稿，category 可填历史、见闻、谋略或其他自定分类。刊藏后供本局和以后各局的纵横家阅读。'),
}


STRATEGY_TOOL = Tool('revise_strategy', revise_strategy, description=(
    '用 text 提交或修订私人的《纵横战略书》。' + STRATEGY_PROMPT))


class DiplomatClient(LLMClient):
    kind = 'diplomat'
    strict_model_requests = True
    version = '3'
    persist_opening_notes = True

    def __init__(self, cfg, state=None, *, ui, library_enabled=False):
        self._request_lock = RLock()
        self.library_enabled = library_enabled
        self.guide_revision = 0
        external_record = None
        if isinstance(state, dict) and state.get('version') in ('1', '2', self.version):
            version = state['version']
            saved = state.get('state')
            if not isinstance(saved, dict):
                raise SaveFormatError('Invalid diplomat model state')
            saved = dict(saved)
            external_record = saved.pop('external_conversation', None)
            if version == '2':
                seen = saved.pop('guide_seen', None)
                if type(seen) is not bool:
                    raise SaveFormatError('Invalid diplomat guide state')
                self.guide_revision = int(seen)
            elif version == self.version:
                revision = saved.pop('guide_revision', None)
                if type(revision) is not int or not 0 <= revision <= GUIDE_REVISION:
                    raise SaveFormatError('Invalid diplomat guide revision')
                self.guide_revision = revision
            state = {**state, 'version': self.version, 'state': saved}
        self.external_agent = None
        if cfg.get('client') == 'external_agent':
            from .external import ExternalDiplomatAgent
            self.external_agent = ExternalDiplomatAgent(cfg, record=external_record)
            cfg = {**cfg, 'provider': cfg['agent']+'-cli'}
        super().__init__(cfg, record=state, ui=ui, role='diplomat')
        if self.external_agent is None:
            # Court dialogue is kept as dialogue, never as a regular activity's board.
            self.state.replay = [turn for turn in self.state.replay if not any(
                isinstance(content := message.get('content'), str) and LEGACY_PLAN_PANEL.search(content)
                for message in turn['messages']
            )]

    def to_save(self):
        saved = super().to_save()
        saved['state']['guide_revision'] = self.guide_revision
        if self.external_agent is not None:
            saved['state']['external_conversation'] = self.external_agent.to_save()
        return saved

    def agent_request(self, period, instruction, context, tools, submit):
        with self._request_lock:
            reply, stats = self.external_agent.request(period, instruction, context, tools, submit)
            self._usage(stats)
        return reply, stats

    def play(self, player, *, max_steps=None, emit=None, head=None, on_call=None, on_result=None, on_stream=None):
        if self.external_agent is None:
            return super().play(player, max_steps=max_steps, emit=emit, head=head, on_call=on_call,
                                on_result=on_result, on_stream=on_stream)
        obs = player.observe()
        if not obs['can_act']:
            return []
        from clients.external_agent import TurnInputError

        limit = self.cfg['max_steps'] if max_steps is None else max_steps
        actions = self._schemas(player)
        allowed = {tool['function']['name'] for tool in actions}
        receipts = []

        def record(action, arguments, receipt):
            receipts.append(receipt)
            if on_result:
                on_result(action, arguments, receipt)
            if on_call:
                on_call(len(receipts)-1, receipts)
            if receipt['ok']:
                memory.record(self.state.history, player.period, self.ui.receipt(receipt, arguments))
            return receipt

        def submit(action, arguments):
            if player.ended:
                raise TurnInputError('本期个人活动已经结束')
            if not isinstance(action, str) or action not in allowed or not isinstance(arguments, dict):
                raise TurnInputError('动作未向本次个人活动开放，或参数格式不正确')
            if len(receipts) >= limit and action != 'end_turn':
                review_due = player.strategy_review_due()
                if action != 'revise_strategy' or not review_due:
                    message = ('本期动作额度已用完，请先用 revise_strategy 补修到期战略书，再调用 end_turn'
                               if review_due else '本期动作额度已用完，请调用 end_turn')
                    raise TurnInputError(message)
            return record(action, arguments, self._submit(player, action, arguments))

        self.ui.receipts._names = obs['facts']['names']
        context = {'period': player.period, 'personal_panel': personal_panel(self.ui.receipts, obs['facts'])}
        if not self.library_enabled and (guide := GUIDE_MESSAGES[self.guide_revision]):
            context['guide'] = guide
        instruction = (self._system(player) + self.cfg.get('private_persona','') +
                       f'你负责完整的个人回合。用战国 MCP 的 actions 查动作，submit 提交并立即读回执。'
                       f'本回合动作额度 {limit}，额度用完后仍可补修到期战略书并用 end_turn 结束；出行会直接结束活动。')
        _, stats = self.agent_request(player.period, instruction, context, actions, submit)
        self.guide_revision = GUIDE_REVISION
        player.report_model('usage', **self.request_usage(stats, period=player.period, phase='external_activity', step=1))
        if not player.ended:
            fallback = '纵横家返回时未调用 end_turn 或出行，自动结束本期活动；已执行行动以回执为准，其余计划下回合继续。'
            arguments = {'summary': fallback}
            receipt = record('end_turn', arguments, player.submit('end_turn', arguments, auto_end=True))
            if not receipt['ok']:
                player.ended = True
        return receipts

    def _usage(self, stats):
        with self._request_lock:
            super()._usage(stats)

    def _thought_context(self, **kwargs):
        if self.external_agent is not None:
            return ''
        with self._request_lock:
            return super()._thought_context(**kwargs)

    def _chat_turn(self, messages, tools, **kwargs):
        if self.external_agent is not None:
            raise RuntimeError('外部纵横家必须通过 MCP 接线')
        # A peer invitation can arrive while the recipient has a personal slot.
        with self._request_lock:
            return self._diplomat_request(messages, tools, **kwargs)

    def _diplomat_request(self, messages, tools, **kwargs):
        if persona := self.cfg.get('private_persona'):
            system = messages[0]
            messages = [{**system, 'content': system['content'] + '\n\n' + persona}, *messages[1:]]
        if self.library_enabled:
            return super()._chat_turn(messages, tools, **kwargs)
        opening = GUIDE_MESSAGES[self.guide_revision]
        if opening:
            messages = [messages[0], {'role': 'user', 'content': opening}, *messages[1:]]
            if private := kwargs.get('private_context'):
                index, notes = private
                kwargs['private_context'] = (index + (index >= 1), notes)
        result = super()._chat_turn(messages, tools, **kwargs)
        self.guide_revision = GUIDE_REVISION
        return result

    def _system(self, player):
        text = (f'你是纵横家{self.cfg["name"]}，独立游历列国。根据个人回合和工具回执行动。密谈时向君主或首辅当面提出国策和改革建议。'
                '进言和写信先给明确主张，讲列国关系、形势转折和能促成的结果，只提会改变判断的关键事实。'
                '游说以赢下战事、促成联盟或扭转一国经济为目标。普通活动安排在所有国家完成国事之后。'
                '可用 query(panel=manual) 查本局规则。')
        if getattr(player, 'delegated_government', False):
            text += '双执政国家的首辅可直接执行外交、军政与经济事务。改变国策须请君主，君主亦可亲自行动。向首辅明确提出可立即执行的步骤、时限及需呈请君主的事项。'
        if getattr(player, 'franchise', False):
            text += ('你也可单纯追求财富，或以投资、税收与朝廷协商。用 query(panel=industry) 查账。'
                     '采集实售七三分，工厂由属地账户买料、当地供电，半数交国库，半数出售。离境继续经营，只能在当地管理、补资和领取。'
                     '获当前驻在国有效特许后，可用 query(panel=tile, arguments={"x":横坐标,"y":纵坐标}) 或 arguments.place 查地块资源、容量、施工与建筑，也可用 query(panel=building_economics) 查建筑净收益与回本 ROI（arguments 可传 kind、level、other_slots，同驻在国口径）；待批、被拒或已撤销时不能查。')
        if player.strategy_enabled:
            text += ('可用 query(panel=strategy) 查私人纵横战略书。首个个人回合及每五回合到期，先用 revise_strategy 修订，'
                     '再出行或结束回合。' + STRATEGY_PROMPT)
        if self.library_enabled:
            return text + ('空闲时可以用 query(panel=library) 选书阅读，包括游戏作者北风的《纵横家指南》《谋略篇》和《说客篇》各章。'
                           '用 query(panel=book) 按书号读正文。也可用 write_book 把历史、见闻或谋略留给后来的纵横家。'
                           '潜心读书，温故而知新。择书时想想本回合需要解决什么问题。'
                           '引用馆藏时注明出处，局势与行动以本局事实和回执为准。')
        return text + '可用 query(panel=guide) 重读私人指南。'

    def _context(self, player, obs, batch, tools, *, extra_input_tokens=0):
        personal = obs['facts']
        period = obs['period']
        arrived = any(row['period'] == period and row['action'] in ('walk_arrival', 'refuge')
                      for row in personal['recent_history'])
        if personal['host'] is not None and (period == 0 or arrived):
            obs = {**obs, 'host_panel': player.query('host')}
        opening_tokens = est_tokens(self.cfg.get('private_persona', ''))
        if not self.library_enabled:
            opening_tokens += GUIDE_TOKENS[self.guide_revision]
        return super()._context(player, obs, batch, tools, extra_input_tokens=opening_tokens+extra_input_tokens)

    def _tail(self, obs, batch, tool_tokens):
        self.ui.receipts._names = obs['facts']['names']
        panel = personal_panel(self.ui.receipts, obs['facts'])
        if obs.get('host_panel'):
            panel += '\n\n' + obs['host_panel']
        tip = diplomat_tip(f'{obs["actor"]}:{obs["period"]}', self.ui.text.language)
        return panel + '\n\n' + self.ui.text('brief.tip', tip=tip), None

    def _schemas(self, player):
        return [tool.schema() for tool in player.tools.values()]

    def _visible_memory(self):
        # Older activity archives mixed receipts into one unstructured entry per period.
        return [row for row in self.state.history if not LEGACY_PLAN_PANEL.search(row['text'])]

    def search_memory(self, query, limit=3):
        return memory.search(self._visible_memory(), query, limit=limit, render=self._memory_render)

    def recent_memory(self, limit=3):
        return memory.recent(self._visible_memory(), limit=limit, render=self._memory_render)

    def _arguments(self, arguments):
        return arguments

    def _continue_prompt(self):
        return '查阅本期形势，按工具回执行动。如果已无合适行动，请结束回合。'


class DiplomatTurn:
    api_version = API_VERSION

    def __init__(self, session, client, actor, host, *, report=None, observer=None):
        self.session = session
        self.client = client
        self.actor = actor
        self.host = host
        self._report = report
        self.observer = observer
        self.period = session.clock()
        self.ended = False
        self.library_enabled = self.call('has_library')
        self.strategy_enabled = self._office('strategy_status') is not None
        tools = LIBRARY_TOOLS if self.library_enabled else TOOLS
        self.delegated_government = session.runtime.dlc_enabled('model_orchestration')
        self.franchise = session.runtime.dlc_enabled('franchise')
        if self.franchise:
            from ..franchise.tools import extend
            tools = extend(tools)
        self.tools = tools if host is not None else {}
        if host is not None and self.strategy_enabled:
            self.tools = {**self.tools, STRATEGY_TOOL.name: STRATEGY_TOOL}
        self.routes = self.call('routes', host) if host is not None else {}

    def report_model(self, event, **fields):
        return self._report(event, **fields) if self._report else False

    def report_fault(self, action, exc, *, stage=None):
        self.session.record_fault(action, exc, actor=self.actor, stage=stage)

    def call(self, method, *args):
        return self.session.diplomat_call(method, *args)

    def _office(self, method, *args):
        since = self.client.cfg.get('persona_since')
        if since is not None and method == 'open_inbox':
            return self.session.diplomat_call(method, self.actor, since=since)
        result = self.session.diplomat_call(method, self.actor, *args)
        if since is None:
            return result
        if method == 'read':
            for key in ('history', 'inbox', 'notices'):
                result[key] = [row for row in result[key] if row['period'] >= since]
            result['evidence']['income'] = [row for row in result['evidence']['income'] if row['period'] >= since]
        elif method == 'strategy_status' and result is not None and since <= self.period:
            if (book := result['book']) is not None and book['period'] < since:
                return {'book': None, 'review_due': True, 'next_review': self.period}
        return result

    def observe(self):
        p = self._office('read')
        facts = {key: p[key] for key in ('name', 'host', 'gold', 'funds', 'audience')}
        facts['period'] = self.period
        facts['library_enabled'] = self.library_enabled
        if self.franchise: facts['industry_active'] = True
        facts['host_name'] = self.session.roster[p['host']]['name'] if p['host'] is not None else '徒步途中'
        facts['names'] = {**{ident: row['name'] for ident, row in self.session.roster.items()},
                          **{ident: row['name'] for ident, row in self.session.diplomat_configs.items()}}
        if not court_open(self.period):
            facts['court_restriction'] = COURT_CLOSED
        facts['peer_meetings'] = self._office('meeting_status')
        if appointment := facts['peer_meetings']['appointment']:
            facts['meeting_terms'] = peer_meeting_terms(appointment['period'])
        if self.strategy_enabled:
            facts['strategy'] = self._office('strategy_status')
        if p['journey']:
            facts['journey'] = p['journey']
        facts['recent_history'] = [
            {**{key: value for key, value in row.items() if key not in ('turns', 'text')},
             **({'text': row['text'][:250]} if 'text' in row else {}),
             **({'turns': len(row['turns']), 'last': row['turns'][-1]['text'][:250] if row['turns'] else ''} if 'turns' in row else {})}
            for row in p['history'][-4:]
        ]
        facts['recent_notices'] = p['notices'][-6:]
        unread = [message for message in p['inbox'] if message.get('unread')]
        latest_unread = unread[-1] if unread else None
        recent = p['inbox'][-4:]
        if latest_unread is not None and all(message is not latest_unread for message in recent):
            recent.insert(0, latest_unread)
        facts['unread_count'] = len(unread)
        facts['recent_inbox'] = [{**message, 'text': message['text'] if message is latest_unread else message['text'][:250]}
                                 for message in recent]
        facts['last_observer_gift'] = next(
            (row for row in reversed(p['evidence']['income']) if row['source'] == OBSERVER and row['kind'] == 'gift'),
            None,
        )
        if not self.ended and self.host is not None:
            facts['roles'] = self.call('status', self.host)['roles']
            facts['routes'] = {key: {'name': self.session.roster[key]['name'], **terms}
                               for key, terms in self.routes.items()}
        return {'actor': self.actor, 'period': self.period, 'can_act': self.host is not None and not self.ended, 'facts': facts}

    def events(self, cursor=0):
        return {'cursor': cursor, 'items': []}

    def rules(self, topic=''):
        return []

    def _has_active_franchise(self):
        if not self.franchise or self.host is None:
            return False
        info = self._office('read')
        record = ((info.get('industry') or {}).get('franchises') or {}).get(self.host)
        return bool(record and record.get('status') == 'active')

    def query(self, panel, arguments=None):
        args = {} if arguments is None else arguments
        if not isinstance(args, dict):
            raise ValueError('arguments 须为对象')
        if panel in ('tile', 'building_economics') and self.franchise:
            if not self._has_active_franchise():
                raise ValueError(f'{panel} 需要当前驻在国的有效特许经营：获批准后才能查询')
            return self.session.raw_player(self.host).query(panel, args)
        if panel == 'state':
            return self.observe()['facts']
        if panel == 'guide':
            if self.franchise:
                return GUIDE + '\n\n' + (Path(__file__).parents[2] / 'native/docs/附录-特许经营.md').read_text(encoding='utf8')
            return GUIDE
        if panel == 'strategy' and self.strategy_enabled:
            if args:
                raise ValueError('strategy 查询无需参数。')
            return self._office('strategy_status')
        if panel == 'meetings':
            return self._office('meeting_status')
        if panel == 'contacts':
            return self._office('correspondents')
        if panel == 'inbox':
            return self._office('open_inbox')
        if panel in ('history', 'notices'):
            return self._office('read')[panel]
        if panel == 'manual':
            return self.session.runtime.object_call(self.session.world, 'native:manuals', 'read', 'manual')['body']
        if panel == 'memory':
            if args.keys()-{'query','limit'}:
                raise ValueError('memory 只接受 arguments.query 和 arguments.limit')
            limit = args.get('limit',3)
            if 'query' in args:
                return self.client.search_memory(args['query'],limit=limit)
            return self.client.recent_memory(limit=limit)
        if panel == 'travel_quote':
            if set(args) != {'target'}:
                raise ValueError('travel_quote 需要 arguments.target')
            return self._office('quote', args['target'])
        if panel == 'letter_quote':
            if set(args) != {'text'}:
                raise ValueError('letter_quote 需要 arguments.text')
            return {'fee': letter_fee(args['text']), 'gold': self._office('read')['gold']}
        if panel == 'reports':
            if args.keys() - {'target', 'turn'}:
                raise ValueError('reports 只接受 arguments.target 和 arguments.turn')
            return self._office('purchased_reports', args.get('target'), args.get('turn'))
        if panel == 'industry' and self.franchise:
            if args.keys() - {'building'}:
                raise ValueError('industry 只接受 arguments.building')
            return self._office('industry_status', args.get('building'))
        if panel == 'panels':
            panels = ['state', 'host', 'contacts', 'meetings', 'inbox', 'notices', 'history', 'memory', 'guide', 'manual', 'travel_quote', 'letter_quote', 'reports']
            if self.franchise:
                panels.append('industry')
                if self._has_active_franchise(): panels.extend(('tile', 'building_economics'))
            if self.host is None:
                panels.remove('host')
                panels.remove('travel_quote')
            if self.library_enabled:
                panels.extend(('library', 'book'))
            if self.strategy_enabled:
                panels.append('strategy')
            return panels
        if self.library_enabled and panel == 'library':
            return self.session.library.list_books(**args)
        if self.library_enabled and panel == 'book':
            page = self.session.library.read_book(**args)
            page.pop('edition')
            return page
        if panel == 'host':
            if args:
                raise ValueError('host 只查询当前驻在国，无需参数')
            return self.session.diplomat_host_panel(self.actor)
        raise ValueError('未知查询项，请查 panels。可查看驻在国首辅面板或个人记录。')

    def strategy_review_due(self):
        return self.strategy_enabled and self._office('strategy_status')['review_due']

    def submit(self, action, arguments, *, auto_end=False):
        # auto_end 只由引擎在外部纵横家未结束时收尾调用：豁免战略书待修订门槛，
        # 但照常生成 end_turn 回执，保证本回合能进入结算。
        base = {'api': API_VERSION, 'actor': self.actor, 'period': self.period, 'action': action}
        try:
            with self.session.lock:
                if self.ended or self.session.clock() != self.period:
                    raise ValueError('纵横家活动已经结束')
                if self.host is None:
                    raise ValueError('途中自动跳过个人回合，抵达后再行动。')
                if not isinstance(action, str) or action not in self.tools:
                    raise ValueError('此动作不属于纵横家')
                if action in ('end_turn', 'travel') and not (auto_end and action == 'end_turn') and self.strategy_review_due():
                    raise ValueError('纵横战略书待修订。请用 revise_strategy 提交正文，再出行或结束回合。')
                data = self.tools[action].call(self, self.actor, arguments)
            if action == 'request_meeting':
                data = self.session.peer_meeting_consent(self, data)
        except (ValueError, TypeError) as exc:
            return {**base, 'ok': False, 'status': 'rejected', 'code': 'invalid_arguments', 'message': str(exc), 'data': None}
        message = data['message'] if action == 'request_meeting' else ''
        return {**base, 'ok': True, 'status': 'effective', 'code': None, 'message': message, 'data': data}
