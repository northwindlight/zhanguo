"""One LLM seat, with passive summons and immediate royal control."""
from copy import deepcopy
from dataclasses import dataclass
import json
import math
import re

from clients import context as ctx
from clients.config import CONTEXT_FIELDS
from clients.llm import LLMClient, LLMState
from clients.provider import EndpointError
from engine.session import SaveFormatError


HELP_COOLDOWNS = (10, 12, 15)
HELP_LIMIT = len(HELP_COOLDOWNS)
MONARCH_STEPS = 20
CONTROL_TURNS = 5
LOG_PAGE = 40
REPLAY_PAGE_CHARS = 4000
HANDOVER_SUMMARY_CHARS = 240
POLICY_SECTIONS = ('direction','economy','diplomacy','military','intelligence','wake_conditions')
POLICY_HEADINGS = (
    ('direction','【总路线】'),('economy','【经济定调】'),('diplomacy','【外交定调】'),
    ('military','【军事定调】'),('intelligence','【情报定调】'),
    ('wake_conditions','【唤醒条件】'),('details','【具体计划】'),
)


def single_monarch_state(state):
    """取消双执政后，把旧君主回放里的结构化国策调用改写为单席 plan(text=...)。"""
    data=deepcopy(state)
    for record in data.get('replay',[]):
        for message in record.get('messages',[]):
            for call in message.get('tool_calls') or []:
                function=call.get('function') or {}
                if function.get('name')!='plan':continue
                try:arguments=json.loads(function.get('arguments') or '{}')
                except (TypeError,ValueError):continue
                if not isinstance(arguments,dict) or 'text' in arguments or 'direction' not in arguments:continue
                sections=[]
                for key,label in POLICY_HEADINGS:
                    if key not in arguments:continue
                    body=str(arguments[key]).strip()
                    if key=='economy' and arguments.get('gdp_growth_pct') is not None:
                        body=f'十回合累计 GDP 增长率目标：{arguments["gdp_growth_pct"]}%\n'+body
                    sections.append(label+'\n'+body)
                function['arguments']=json.dumps({'text':'\n\n'.join(sections)},ensure_ascii=False)
    return data

# These headings identify the action snapshots embedded in old player turns.
LEGACY_LOG_HEADINGS = tuple(re.compile(pattern) for pattern in (
    r'【本国行动日志】共 \d+ 条，以下附最近 (\d+) 条。用 action_log 分页查阅全部。',
    r'【任内行动和回执】共 \d+ 条，附最近 (\d+) 条。用 control_history 分页查阅全部。',
    r'National action log: (\d+) latest records shown out of \d+\. Use action_log to page through the complete log\.',
    r'Actions and receipts from the term: (\d+) latest shown out of \d+\. Use control_history to page through the entire term\.',
))
LEGACY_LOG_ROW = re.compile(r'\{"id":(\d+),"period":\d+,"action":')


@dataclass(frozen=True)
class ControlTerm:
    start: int
    reason: str

    @property
    def end(self):return self.start+CONTROL_TURNS-1

    def covers(self,period):return self.start<=period<=self.end

    def describe(self):return {'start':self.start,'end':self.end,'reason':self.reason}

    @classmethod
    def from_save(cls, data):
        if data is None:return None
        if (not isinstance(data,dict) or data.keys()!={'start','reason'}
                or type(data['start']) is not int or data['start']<0 or not valid_reason(data['reason'])):
            raise SaveFormatError('Invalid monarch control term')
        return cls(**data)


def valid_reason(reason):
    return isinstance(reason,str) and bool(reason.strip()) and len(reason)<=1200


def valid_requests(requests):
    return (isinstance(requests,list) and len(requests)==HELP_LIMIT
            and all(period is None or type(period) is int and period>=0 for period in requests))


def migrate_requests(requests):
    """v3 stored sorted usage periods; keep their order across the three cooldown slots."""
    if (not isinstance(requests,list) or len(requests)>HELP_LIMIT
            or any(type(period) is not int or period<0 for period in requests)
            or requests!=sorted(requests)):
        raise SaveFormatError('Invalid monarch assistance budget')
    return [*requests, *(None for _ in range(HELP_LIMIT-len(requests)))]


def schema(name, description, properties, required=()):
    return {'type':'function','function':{'name':name,'description':description,
        'parameters':{'type':'object','properties':properties,'required':list(required),'additionalProperties':False}}}


def local_receipt(player, period, action, message='', *, code=None, data=None):
    return {'api':player.api_version,'actor':player.actor,'period':period,'action':action,
            'ok':code is None,'status':'rejected' if code else 'effective',
            'code':code,'message':message,'data':data}


def log_schema(name, description):
    return schema(name,description,{'after':{'type':'integer','minimum':0},
                                    'limit':{'type':'integer','minimum':1,'maximum':LOG_PAGE}})


def log_page(ui, records, after=0, limit=LOG_PAGE):
    if type(after) is not int or after<0 or type(limit) is not int or not 1<=limit<=LOG_PAGE:
        raise ValueError(ui.text('orchestration.invalid_log'))
    items = records[after:after+limit]
    cursor = after+len(items)
    return {'records':items,'next_after':cursor,'has_more':cursor<len(records)}


def strip_legacy_log(text):
    lines = text.split('\n')
    kept = []
    through = 0
    index = 0
    while index < len(lines):
        line = lines[index]
        heading = next((match for pattern in LEGACY_LOG_HEADINGS if (match := pattern.fullmatch(line))), None)
        if heading:
            end = index + 1 + int(heading[1])
            rows = lines[index+1:end]
            records = [LEGACY_LOG_ROW.match(row) for row in rows]
            if end <= len(lines) and all(match and row.endswith('}') for match, row in zip(records, rows)):
                if records and all(int(match[1]) == number for number, match in enumerate(records, 1)):
                    through = max(through, len(records))
                index = end
                continue
        kept.append(line)
        index += 1
    return '\n'.join(kept), through


def clean_legacy_replay(state, *, national_log=False):
    for record in state.replay:
        changed = False
        for message in record['messages']:
            content = message.get('content')
            if message.get('role') != 'user' or not isinstance(content, str):continue
            cleaned, through = strip_legacy_log(content)
            if national_log and through:
                record.setdefault('action_cursor', through)
            if cleaned != content:
                message['content'] = cleaned
                changed = True
        if changed:record['_tokens'] = ctx.messages_tokens(record['messages'])


class MonarchClient(LLMClient):
    awake = False
    handoff = None
    persist_opening_notes = True
    trace_cache_prefix = True

    def __init__(self, cfg, state, ui, actions, publish, backend):
        cfg = {**cfg, 'ctx_old_reasoning':'full', 'ctx_trim_tool_chars':0, 'ctx_compact':'off'}
        super().__init__(cfg, state=state, ui=ui, backend=backend, role='monarch')
        self.action_log = actions
        self._legacy_replay = state is not None
        self.publish = publish
        self.term = None
        self._private_meeting = ''

    def decide(self, player, reason, *, emit, on_stream=None, private_meeting=''):
        self.reason = reason
        self.handoff = None
        observation = player.observe()
        self.period = observation['period']
        self.published = None
        self.mandate = None
        self._submitted_receipt = None
        def progress(step, receipts):
            report=getattr(player,'report_model',None)
            shown=report and report('batch',step=step,receipts=receipts)
            if not shown and emit:emit(self.ui.text('orchestration.progress',actor=player.actor,step=step+1,limit=MONARCH_STEPS))
        self.awake = True
        self._private_meeting = private_meeting
        try:
            self.play(player,max_steps=MONARCH_STEPS,on_call=progress,on_stream=on_stream,
                      on_result=lambda action,args,receipt:self._report_receipt(player,action,args,receipt))
        finally:
            self.awake = False
            self._private_meeting = ''
        return self.published, self.mandate

    def govern(self, player, term, *, max_steps=None, on_result=None, **callbacks):
        self.period = player.query('government')['period']
        self.published = None
        self._submitted_receipt = None
        self.term = term
        self.ui.role = 'governing_monarch'
        def result(action,args,receipt):
            if action in ('plan','action_log'):self._report_receipt(player,action,args,receipt)
            if on_result:on_result(action,args,receipt)
        try:
            return self.play(player,max_steps=MONARCH_STEPS if max_steps is None else max_steps,on_result=result,**callbacks)
        finally:
            self.term = None
            self.ui.role = 'monarch'

    def _report_receipt(self,player,action,args,receipt):
        # A bound submission already reaches the observer through Session.record.
        report=getattr(player,'report_model',None)
        if report and receipt is not self._submitted_receipt:
            report('receipt',action=action,arguments=args,receipt=receipt)

    def _completion_action(self):
        return 'end_turn' if self.term else 'hand_back'

    def _completion_summary(self, action, receipt):
        if not self.term and action == 'request_control' and receipt['ok']:
            return self.mandate.reason
        return super()._completion_summary(action, receipt)

    def _continue_prompt(self):
        return self.ui.text('orchestration.governing_continue' if self.term else 'orchestration.continue')

    def _cache_key(self,player):return player.actor+'/monarch'

    def _prepare(self, player):
        super()._prepare(player)
        if self._legacy_replay:
            clean_legacy_replay(self.state, national_log=True)
            self._legacy_replay = False

    def _system(self, player):
        return self.ui.system()

    def _compact(self, player, messages, plan, tools, emit):
        """Keep the complete saved replay even after a request window fills."""

    def _history_page(self, period, after=0):
        if type(period) is not int or period<0 or type(after) is not int or after<0:
            raise ValueError(self.ui.text('orchestration.invalid_log'))
        turns = [[{key:value for key,value in message.items() if key != ctx.REPLAY_KEY}
                  for message in record['messages']]
                 for record in self.state.replay if record['turn']==period]
        text = json.dumps(turns, ensure_ascii=False, separators=(',',':')) if turns else ''
        start = min(after, len(text))
        end = min(start+REPLAY_PAGE_CHARS, len(text))
        return {'period':period,'transcript':text[start:end],'next_after':end,'has_more':end<len(text)}

    def _schemas(self, player):
        tools = [t for t in player.actions() if t['function']['name'] not in
                 ('plan', 'explain_plan', 'memory_search') and (self.term or t['function']['name'] != 'end_turn')]
        if self.term:
            return tools + self._policy_tools()
        return tools + self._policy_tools() + [
            schema('hand_back', self.ui.text('orchestration.delegate_tool'),
                   {'summary': {'type': 'string', 'minLength': 1}}, ('summary',)),
            schema('request_control', self.ui.text('orchestration.request_tool'),
                   {'reason': {'type': 'string', 'minLength': 1, 'maxLength': 1200}}, ('reason',))]

    def _policy_tools(self):
        sections = {key:{'type':'string','minLength':1,'description':self.ui.text('orchestration.policy.'+key)}
                    for key in (*POLICY_SECTIONS,'details')}
        sections['gdp_growth_pct'] = {'type':'number','description':self.ui.text('orchestration.policy.gdp_growth_pct')}
        plan_description = 'orchestration.governing_plan' if self.term else 'orchestration.plan'
        return [schema('plan',self.ui.text(plan_description),sections,(*POLICY_SECTIONS,'gdp_growth_pct')),
                    log_schema('action_log',self.ui.text('orchestration.log_tool')),
                    schema('monarch_history',self.ui.text('orchestration.history_tool'),
                           {'period':{'type':'integer','minimum':0},
                            'after':{'type':'integer','minimum':0}},('period',))]
    def _tail(self, obs, batch, tool_tokens):
        strategic = self.term is None
        plan = (obs['facts'].get('government') or {}).get('plan') or {}
        text = plan.get('text')
        # The latest replay record is always in the selected window.
        in_replay = bool(strategic and text and self.state.replay and any(
            isinstance(message.get('content'), str) and text in message['content']
            for message in self.state.replay[-1]['messages']))
        tail, image = self.ui.state(obs, batch['items'], strategic=strategic, plan_in_replay=in_replay)
        update = self._control_context(obs.get('action_state', {}))
        if update:
            tail += '\n\n' + update
        if self.term:
            tail += '\n\n'+self.ui.text('orchestration.governing_brief',**self.term.describe())
        else:
            tail += '\n\n'+self.ui.text('orchestration.brief',reason=self.reason)
        return tail+self._private_meeting+self._opening_actions(), image

    def _opening_dialogue(self, messages):
        system, opening = super()._opening_dialogue(messages)
        private = self._private_meeting
        if private:
            opening = {**opening, 'content': opening['content'].replace(private, '', 1)}
        return [system, opening]

    def _opening_actions(self):
        previous = self.state.replay[-1] if self.state.replay else {}
        cursor = previous.get('action_cursor')
        total = len(self.action_log)
        if type(cursor) is not int or not 0 <= cursor <= total:
            # Older saves have no cursor. Replay the previous briefing's turn too,
            # since the old snapshot could omit actions taken earlier that turn.
            cursor = next((index for index, row in enumerate(self.action_log)
                           if row['period'] >= previous.get('turn', 0)), total)
        rows = self.action_log[cursor:total]
        if not rows:
            return ''
        return '\n\n' + '\n'.join([self.ui.text('orchestration.log_snapshot'),
                                *(self.ui.receipts.action_record(row) for row in rows)])

    def _replay_record(self, period, messages, notes):
        record = super()._replay_record(period, messages, notes)
        # The ruler's own actions during this consultation are already in its replay.
        record['action_cursor'] = len(self.action_log)
        return record

    def _policy_text(self, arguments):
        required = {*POLICY_SECTIONS,'gdp_growth_pct'}
        if required-arguments.keys() or arguments.keys()-required-{'details'}:
            raise ValueError(self.ui.text('orchestration.invalid_policy'))
        sections = (*POLICY_SECTIONS,'details') if 'details' in arguments else POLICY_SECTIONS
        target = arguments['gdp_growth_pct']
        if (any(not isinstance(arguments[key],str) or not arguments[key].strip() for key in sections)
                or type(target) not in (int,float) or not math.isfinite(target)):
            raise ValueError(self.ui.text('orchestration.invalid_policy'))
        lines = []
        for key in sections:
            body = arguments[key].strip()
            if key=='economy':body=self.ui.text('orchestration.gdp_target',target=target)+'\n'+body
            lines.append(self.ui.text('orchestration.policy_head.'+key)+'\n'+body)
        return '\n\n'.join(lines)

    def _submit(self, player, action, arguments):
        def reject(message):
            return local_receipt(player, self.period, action, message, code='unavailable_action')
        if not self.term and (self.handoff or self.mandate):
            return reject('控制权已切换，本批后续指令未执行。')
        if (action == 'court' and action in self._allowed_actions and isinstance(arguments, dict)
                and arguments.get('action') == 'invite' and hasattr(player, 'court_as_monarch')):
            self._submitted_receipt = player.court_as_monarch(self._arguments(arguments))
            return self._submitted_receipt
        if action == 'end_turn' and self.term and self.period == self.term.end and not self.published:
            return reject('亲政最后一回合须先制定并颁布新国策，才能用 end_turn 结束回合并自动交还首辅。')
        if not isinstance(action, str) or action not in self._allowed_actions or action not in (
                'plan', 'action_log', 'monarch_history', 'hand_back', 'request_control'):
            receipt = super()._submit(player, action, arguments)
            self._submitted_receipt = receipt if receipt.get('code') != 'tool_not_exposed' else None
            return receipt
        if action in ('plan', 'action_log', 'monarch_history'):
            return self._policy_action(player, action, arguments)
        if not player.action_state()['can_act']:
            return reject(self.ui.text('orchestration.inactive'))
        if action == 'hand_back':
            if (not isinstance(arguments, dict) or arguments.keys() != {'summary'}
                    or not isinstance(arguments['summary'], str) or not arguments['summary'].strip()):
                return reject('请用 summary 说明交接事项。')
            if not self.published:
                return reject('须先在本次议事中制定并颁布新国策，才能交还首辅。')
            self.handoff = arguments['summary'].strip()
            return local_receipt(player, self.period, action, '已交还首辅。', data={'text': self.handoff})
        if not isinstance(arguments, dict) or arguments.keys() != {'reason'} or not valid_reason(arguments['reason']):
            return reject(self.ui.text('orchestration.invalid_reason'))
        self.mandate = ControlTerm(self.period, arguments['reason'].strip())
        return local_receipt(player, self.period, action, '亲政立即生效。', data=self.mandate.describe())

    def _policy_action(self, player, action, arguments):
        if not player.action_state()['can_act']:
            return local_receipt(player,self.period,action,self.ui.text('orchestration.inactive'),code='unavailable_action')
        try:
            if not isinstance(arguments,dict):raise ValueError(self.ui.text('orchestration.invalid_arguments'))
            if action=='plan':
                if self.published is not None:raise ValueError(self.ui.text('orchestration.already_published'))
                receipt = self.publish(player,self.period,{'text':self._policy_text(arguments)})
                self._submitted_receipt = receipt
                if receipt['ok']:self.published = receipt
                return receipt
            if action=='action_log':
                data = log_page(self.ui,self.action_log,**arguments)
            elif action=='monarch_history':
                data = self._history_page(**arguments)
        except (ValueError,TypeError,OverflowError) as exc:
            return local_receipt(player,self.period,action,str(exc),code='invalid_arguments')
        return local_receipt(player,self.period,action,data=data)


class OrchestratedClient(LLMClient):
    version = 'orchestration/4'

    def __init__(self, cfg, *, record=None, ui, publish_plan, record_coordination, begin_consultation,
                 backend=None, monarch_backend=None):
        restored = record['state'] if record else None
        version = record['version'] if record else None
        if record:
            fields = {'minister','monarch','requests','action_log'}
            if version in ('orchestration/3',self.version):fields.add('control_term')
            if version not in ('orchestration/1','orchestration/3',self.version) or not isinstance(restored,dict) or restored.keys()!=fields:
                raise SaveFormatError('Invalid orchestration client state')
        state = LLMState.from_save(restored['minister']) if restored is not None else None
        super().__init__(cfg, state=state, ui=ui, backend=backend, role='minister')
        self._legacy_replay = restored is not None
        self.record_coordination = record_coordination
        self.begin_consultation = begin_consultation
        self.requests = (migrate_requests(restored['requests']) if version != self.version
                         else deepcopy(restored['requests'])) if restored is not None else [None]*HELP_LIMIT
        self.action_log = deepcopy(restored['action_log']) if restored is not None else []
        self.control_term = ControlTerm.from_save(restored.get('control_term')) if restored is not None else None
        if not valid_requests(self.requests):
            raise SaveFormatError('Invalid monarch assistance budget')
        if not isinstance(self.action_log,list) or any(
                not isinstance(row,dict) or row.get('id')!=index or type(row.get('period')) is not int
                or not isinstance(row.get('action'),str) or not isinstance(row.get('receipt'),dict)
                or row['receipt'].get('actor')!=cfg['id']
                for index,row in enumerate(self.action_log,1)):
            raise SaveFormatError('Invalid national action log')
        shared = (*CONTEXT_FIELDS,'language','vision','map_max_px','map_estimated_tokens',
                  'model_state_tokens','name','extra_prompt','extra_summary')
        monarch_cfg = {**{key:cfg[key] for key in shared if key in cfg}, **cfg['monarch']}
        monarch_state = LLMState.from_save(restored['monarch']) if restored is not None else None
        self.monarch = MonarchClient(monarch_cfg, monarch_state, ui, self.action_log, publish_plan, monarch_backend)
        self._emit = None
        self._stream = None
        self._switch = False
        self._handover = None

    def _opening_notes(self):
        # Private audiences already travel with their action in the normal replay.
        return ''

    def _context(self, *args, **kwargs):
        messages, plan = super()._context(*args, **kwargs)
        self._action_messages = messages
        self._audience_messages = []
        return messages, plan

    def audience_history(self):
        # Share the minister's own reasoning from the selected replay window.
        # Court mail, tool arguments and receipts stay outside the audience.
        messages = getattr(self, '_action_messages', None)
        if not messages:
            return []
        return [{'role': 'assistant', 'content': '', 'reasoning_content': row['reasoning_content']}
                for row in (*messages, *self._audience_messages)
                if row['role'] == 'assistant' and row.get('reasoning_content')
                and not ctx.is_archive_reasoning_placeholder(row['reasoning_content'])]

    def record_audience(self, messages):
        if getattr(self, '_action_messages', None) is not None:
            self._audience_messages.extend(messages)

    def _after_batch(self, player, messages, emit):
        # Keep all action tool replies paired before replaying the private exchange.
        if self._audience_messages:
            messages.extend(self._audience_messages)
            messages.append({'role': 'user', 'content': self._continue_prompt()})
            self._audience_messages.clear()
        return False

    def monarch_in_control(self, period):
        return self.monarch.awake or (self.control_term is not None and self.control_term.covers(period))

    def acting_monarch(self, period):
        # The minister still owns the ask_monarch receipt that closes its batch.
        return self.monarch_in_control(period) and not self._switch

    def play(self, player, *, emit=None, **kwargs):
        self._switch = False
        receipts = self._play_seat(player, emit=emit, **kwargs)
        if self._switch:
            # Close the minister's paired replay before opening the ruling phase.
            self._switch = False
            receipts.extend(self._play_seat(player, emit=emit, **kwargs))
        return receipts

    def _play_seat(self, player, *, emit=None, **kwargs):
        period = player.query('government')['period']
        if self.monarch_in_control(period):
            if emit:emit(self.ui.text('orchestration.governing',model=self.monarch.cfg['model'],**self.control_term.describe()))
            return self.monarch.govern(player,self.control_term,emit=emit,**kwargs)
        term = self.control_term
        self._handover = term if term and period>term.end else None
        if emit and self._handover and period==self._handover.end+1:
            emit(self.ui.text('orchestration.control_returned',**self._handover.describe()))
        self._emit = emit
        self._stream = kwargs.get('on_stream')
        try:return super().play(player, emit=emit, **kwargs)
        finally:
            self._emit = None
            self._stream = None
            self._handover = None
            self._action_messages = None
            self._audience_messages = []

    def _schemas(self, player):
        schemas = [tool for tool in super()._schemas(player) if tool['function']['name'] not in ('plan','explain_plan')]
        schemas += [schema('ask_monarch',self.ui.text('orchestration.help_tool'),
                           {'reason':{'type':'string','minLength':1,'maxLength':1200}},('reason',))]
        if self._handover:
            schemas.append(log_schema('control_history',self.ui.text('orchestration.handover_tool')))
        return schemas

    def _continue_prompt(self):return self.ui.text('orchestration.minister_continue')

    def _prepare(self, player):
        super()._prepare(player)
        if self._legacy_replay:
            clean_legacy_replay(self.state)
            self._legacy_replay = False

    def _yield_seat(self):
        return self._switch

    def _system(self, player):
        return super()._system(player)+'\n'+self.ui.text('orchestration.minister_control_guidance')

    def _budget(self, period):
        cooling = []
        for used,cooldown in zip(self.requests,HELP_COOLDOWNS):
            if used is not None and period-used<cooldown:
                cooling.append((used,used+cooldown))
        restores = sorted(ready for _,ready in cooling)
        return {'remaining':HELP_LIMIT-len(cooling),
                'used_periods':sorted(used for used,_ in cooling),
                'restore_periods':restores,
                'next_restore_period':restores[0] if restores else None}

    def _budget_text(self, budget):
        return self.ui.text('orchestration.budget',remaining=budget['remaining'],limit=HELP_LIMIT,
                            restores=', '.join(map(str,budget['restore_periods'])) or '—')

    def _tail(self, obs, batch, tool_tokens):
        tail,image = super()._tail(obs,batch,tool_tokens)
        tail += '\n\n'+self._budget_text(self._budget(obs['period']))
        if self._handover and obs['period']==self._handover.end+1:
            tail += '\n\n'+self.ui.text('orchestration.handover_brief',**self._handover.describe())
            summaries = {}
            for row in self._handover_actions():
                receipt = row['receipt']
                if row['action']!='end_turn' or not receipt.get('ok'):continue
                summary = (receipt.get('data') or {}).get('text')
                if not isinstance(summary, str) or not summary.strip():continue
                summary = ' '.join(summary.split())
                if len(summary)>HANDOVER_SUMMARY_CHARS:summary = summary[:HANDOVER_SUMMARY_CHARS]+'…'
                summaries[row['period']] = summary
            for period, summary in sorted(summaries.items()):
                tail += '\n'+self.ui.text('orchestration.handover_summary',period=period,summary=summary)
        return tail,image

    def _handover_actions(self):return [row for row in self.action_log if self._handover.covers(row['period'])]

    def _ask(self, player, period, arguments):
        if not isinstance(arguments,dict) or set(arguments)!={'reason'}:
            return local_receipt(player,period,'ask_monarch',self.ui.text('orchestration.invalid_help'),code='invalid_arguments')
        reason = arguments['reason']
        if not valid_reason(reason):
            return local_receipt(player,period,'ask_monarch',self.ui.text('orchestration.invalid_help'),code='invalid_arguments')
        return self.consult(player, reason)

    def _action_handoff(self, start):
        # Only share national receipts, never the monarch's reasoning or audience text.
        actions = [row for row in self.action_log[start:] if row['receipt']['ok']
                   and row['action'] not in ('plan', 'court')]
        lines = []
        if actions:
            lines.append(f'君主另已执行 {len(actions)} 项国事，最近的行动如下。')
            for row in actions[-6:]:
                lines.append(self.ui.receipts.action_record(row)[:240])
        return ('\n\n' + '\n'.join(lines) if lines else '') + self._gift_handoff(start)

    def _gift_handoff(self, start):
        lines = []
        for row in self.action_log[start:]:
            args, receipt = row['arguments'], row['receipt']
            if (row['action'] != 'court' or not receipt['ok']
                    or not isinstance(args, dict) or args.get('action') != 'gift'):
                continue
            data = {key: value for key, value in receipt['data'].items() if key != 'text'}
            lines.append(self.ui.receipt({**receipt, 'data': data}, args))
        return ('\n\n' + self.ui.text('orchestration.gift_handoff') + '\n' + '\n'.join(lines)) if lines else ''

    def consult(self, player, reason, *, meeting=None):
        period = player.query('government')['period']
        if not player.action_state()['can_act']:
            return local_receipt(player,period,'ask_monarch',self.ui.text('orchestration.inactive'),code='unavailable_action')
        slot = next((index for index,(used,cooldown) in enumerate(zip(self.requests,HELP_COOLDOWNS))
                     if used is None or period-used>=cooldown), None)
        if slot is None:
            budget = self._budget(period)
            return local_receipt(player,period,'ask_monarch',self._budget_text(budget),code='help_limit',data=budget)
        if not self.begin_consultation(player,period):
            return local_receipt(player,period,'ask_monarch',self.ui.text('orchestration.inactive'),code='unavailable_action')
        self.requests[slot] = period
        if self._emit:self._emit(self.ui.text('orchestration.called',model=self.monarch.cfg['model']))
        budget = self._budget(period)
        start = len(self.action_log)
        try:
            # An audience and an ordinary summons both open the same action phase.
            private_meeting = meeting() if meeting is not None else ''
            receipt, mandate = self.monarch.decide(player, reason, emit=self._emit,
                                                    on_stream=self._stream, private_meeting=private_meeting)
        except (EndpointError,TimeoutError) as exc:
            if getattr(exc, 'abort_turn', False):
                raise
            diagnostic=getattr(player,'report_fault',None)
            if diagnostic:diagnostic('君主议事',exc,stage=self.monarch.cfg['model'])
            message = self.ui.text('orchestration.endpoint',error=getattr(exc,'status_code',None) or type(exc).__name__)
            return local_receipt(player,period,'ask_monarch',message+' '+self._budget_text(budget)+self._action_handoff(start),
                                 code='monarch_endpoint',data=budget)
        finally:
            report=getattr(player,'report_model',None)
            if report:report('resume')
        return self._consultation_result(player, period, budget, start, receipt, mandate)

    def _consultation_result(self, player, period, budget, start, receipt, mandate):
        if mandate:
            self.control_term = mandate
            self._switch = True
            message = f'君主已亲政，第 {period} 至 {mandate.end} 回合由君主执行并结束。'
        elif self.monarch.handoff:
            message = '君主已交还本回合。' + self.monarch.handoff
        elif receipt:
            message = '君主已制定新国策，本次调用额度已用完，首辅接手。请先核实已经执行的行动。'
        else:
            raise RuntimeError(self.ui.text('orchestration.no_plan') + ' ' + self._budget_text(budget)
                               + self._action_handoff(start))
        data = dict(budget)
        if mandate:
            data['control_term'] = mandate.describe()
        else:
            data['plan'] = player.query('government')['plan']
        return local_receipt(player, period, 'ask_monarch', message + self._action_handoff(start), data=data)

    def _submit(self, player, action, arguments):
        if self._switch:
            return local_receipt(player, self._observed_period, action, '君主已亲政，首辅本批后续指令未执行。',
                                 code='unavailable_action')
        period = self._observed_period
        if action=='control_history' and self._handover:
            if not player.action_state()['active']:
                return local_receipt(player,period,action,self.ui.text('orchestration.inactive'),code='unavailable_action')
            try:
                if not isinstance(arguments,dict):raise ValueError(self.ui.text('orchestration.invalid_arguments'))
                data = log_page(self.ui,self._handover_actions(),**arguments)
            except (ValueError,TypeError) as exc:
                receipt = local_receipt(player,period,action,str(exc),code='invalid_arguments')
            else:receipt = local_receipt(player,period,action,data=data)
            report=getattr(player,'report_model',None)
            if report:report('receipt',action=action,arguments=arguments,receipt=receipt)
            return receipt
        if action=='ask_monarch':
            receipt = self._ask(player,period,arguments)
            self.record_coordination(player,arguments,receipt)
            return receipt
        receipt = super()._submit(player,action,arguments)
        if action=='end_turn' and not receipt['ok'] and receipt['message']=='Update the national plan first':
            return {**receipt,'message':self.ui.text('orchestration.expired')+' '+self._budget_text(self._budget(period))}
        return receipt

    def record_action(self, action, arguments, receipt, error):
        row = {'id':len(self.action_log)+1,'period':receipt['period'],'action':action,
               'arguments':arguments,'receipt':receipt}
        if error:row['error']=type(error).__name__
        self.action_log.append(deepcopy(row))

    def to_save(self):
        term = self.control_term
        return {'kind':self.kind,'version':self.version,'state':{
            'minister':self.state.to_save(),'monarch':self.monarch.state.to_save(),
            'requests':self.requests[:],'action_log':deepcopy(self.action_log),
            'control_term':{'start':term.start,'reason':term.reason} if term else None}}
