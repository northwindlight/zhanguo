"""LLM player: provider tools, replay, compression and memory belong here."""
from copy import deepcopy
from dataclasses import dataclass,field
import json
from itertools import chain,islice
from urllib.parse import urlsplit
from types import SimpleNamespace
from clients import context as ctx
from clients import memory
from clients.tool_io import tool_arguments
from clients.model_view import ModelView
from clients.provider import EndpointError,make_backend,REPLAY_KEY,NO_OUTPUT_LIMIT


@dataclass
class LLMState:
    history:list=field(default_factory=list)
    replay:list=field(default_factory=list)
    summaries:list=field(default_factory=list)
    blocks:list=field(default_factory=list)
    long_memory:str=''
    usage:dict=field(default_factory=dict)
    event_cursor:int=0
    generation:int=0
    thoughts:list=field(default_factory=list)
    codebuddy:dict|None=None

    def to_save(self):
        data={'replay':self.replay,'summaries':self.summaries,'blocks':self.blocks,
              'long_memory':self.long_memory,'usage':self.usage,'event_cursor':self.event_cursor,
              'generation':self.generation,'history':self.history}
        if self.thoughts:data['thoughts']=self.thoughts
        if self.codebuddy is not None:data['codebuddy']=self.codebuddy
        return deepcopy(data)

    @classmethod
    def from_save(cls,data):
        fields={'replay','summaries','blocks','long_memory','usage','event_cursor','generation','history'}
        if not isinstance(data,dict) or not fields <= data.keys() <= fields | {'thoughts','codebuddy'}:
            raise ValueError('Invalid LLM state')
        if 'codebuddy' in data:
            from clients.codebuddy_turn import validate_checkpoint
            validate_checkpoint(data['codebuddy'])
        thoughts=data.get('thoughts', [])
        if not isinstance(thoughts,list) or any(
                not isinstance(row,dict) or row.keys()!={'period','phase','generation','text','interrupted'}
                or type(row['period']) is not int or row['period']<0
                or type(row['generation']) is not int or row['generation']<0
                or not isinstance(row['phase'],str) or not row['phase']
                or not isinstance(row['text'],str) or not row['text']
                or type(row['interrupted']) is not bool for row in thoughts):
            raise ValueError('Invalid saved model reasoning')
        data=deepcopy(data)
        if any(not isinstance(data[key],list) for key in ('replay','summaries','blocks','history')) or not isinstance(data['long_memory'],str) or not isinstance(data['usage'],dict) or type(data['event_cursor']) is not int or data['event_cursor']<0:raise ValueError('Invalid LLM state fields')
        if type(data['generation']) is not int or data['generation']<0:raise ValueError('Invalid control generation')
        if any(not isinstance(row,dict) or set(row)!={'period','text'} or type(row['period']) is not int or row['period']<0 or not isinstance(row['text'],str) for row in data['history']):raise ValueError('Invalid searchable history')
        for record in data['replay']:
            if not isinstance(record,dict) or type(record.get('turn')) is not int or record['turn']<0 or not isinstance(record.get('messages'),list):raise ValueError('Invalid replay')
            assert_paired(record['messages'])
            record['_tokens']=ctx.messages_tokens(record['messages'])
        return cls(**data)


def assert_paired(messages):
    pending=set()
    for msg in messages:
        if not isinstance(msg,dict):raise ValueError('Invalid replay message')
        if msg.get('role')=='assistant':
            if pending:raise ValueError('Unanswered tool batch')
            for call in msg.get('tool_calls') or []:
                ident=call.get('id')
                if not isinstance(ident,str) or not ident or ident in pending:raise ValueError('Invalid tool ID')
                pending.add(ident)
        elif msg.get('role')=='tool':
            ident=msg.get('tool_call_id')
            if ident not in pending:raise ValueError('Orphan tool reply')
            pending.remove(ident)
    if pending:raise ValueError('Unanswered tool call')


class LLMClient:
    kind='llm';version='2'
    persist_opening_notes=False
    trace_cache_prefix=False
    strict_model_requests=False
    def __init__(self,cfg,state=None,backend=None,ui=None,record=None,services=None,role='player'):
        """接受宿主的客户端工厂契约（cfg / record / services）。

        发行版可以在 ``[Distribution.ClientFactories.llm]`` 里写
        ``Entry = "clients.llm:LLMClient"``，把模型客户端装到自己的发行版上；
        这时 record 是本客户端的存档状态，services 是宿主授予的能力（ui 在内）。
        """
        if state is None and isinstance(record,dict):
            from engine.session import SaveFormatError
            if record.get('kind') not in (None,self.kind):raise SaveFormatError('Client state kind mismatch')
            if record.get('version') not in (None,self.version):raise SaveFormatError('Unsupported LLM client state')
            state=LLMState.from_save(record['state']) if isinstance(record.get('state'),dict) else None
        self.cfg=deepcopy(cfg);self.state=state or LLMState();self._backend=backend
        if backend is None and str(cfg.get('provider') or 'openai').strip().lower() in ('openai','responses','anthropic','gemini','codebuddy'):
            # Load the official SDKs (pydantic-core/jiter are native extensions)
            # before the console's stdin thread starts; on Windows a first native
            # import concurrent with that read blocks. Also reports a missing SDK
            # during startup/configuration.
            self._backend=make_backend(self.cfg)
        if ui is None and isinstance(services,dict):ui=services.get('ui')
        if ui is None:
            # Standalone construction (tests, embedding): no mounted UI mod; the
            # model view composes its own translator/renderer from presentation.
            from presentation.maps import expand_message
            ui=SimpleNamespace(cfg=self.cfg,tool_layer=None,expand_message=expand_message)
        self.presentation=ui
        self.ui=ModelView(self.cfg,presentation=ui,role=role)
        self._allowed_actions=None
        self._opening_thought_cursor=0
        if self.trace_cache_prefix:
            from .cache_trace import CacheTrace
            self._cache_trace=CacheTrace()

    def _provider(self):
        if self._backend is None:self._backend=make_backend(self.cfg)
        return self._backend

    def _request_config(self):
        return {**self.cfg,'_ui_expand_message':self.presentation.expand_message}

    def _remember_thought(self, period, phase, text, *, interrupted=False):
        if (period is not None and isinstance(text,str) and text
                and not ctx.is_archive_reasoning_placeholder(text)):
            self.state.thoughts.append({'period':period,'phase':phase,'generation':self.state.generation,
                                        'text':text,'interrupted':interrupted})
            return True
        return False

    def _thought_context(self, *, include_actions=False, start=0):
        # Earlier raw replay is still available in saves from before the reasoning archive.
        history=[]
        if include_actions and start == 0 and not any(row['phase']=='行动' and row['generation']==self.state.generation
                                       for row in self.state.thoughts):
            for record in self.state.replay[-2:]:
                history.extend({'period':record['turn'],'phase':'行动','text':m['reasoning_content'],
                                'interrupted':False} for m in record['messages']
                               if m.get('reasoning_content') and not ctx.is_archive_reasoning_placeholder(m['reasoning_content']))
        budget=min(12000, max(256,int(self.cfg.get('ctx_window') or 128000)//12))
        selected=[]
        thoughts=islice(reversed(self.state.thoughts),len(self.state.thoughts)-start)
        for row in chain(thoughts, reversed(history)):
            if row.get('generation',self.state.generation)!=self.state.generation:
                continue
            if row['phase']=='记忆压缩':
                continue  # The summary already carries the durable result of this request.
            if not include_actions and row['phase']=='行动' and not row['interrupted']:
                continue
            context=f"第 {row['period']} 回合 · {row['phase']}"
            if row['interrupted']:context+='（未完成的推理）'
            prefix=context+'\n'
            room=budget-len(prefix)
            if room<=16:break
            text=row['text']
            selected.append(prefix+(text if len(text)<=room else '〔前文省略〕'+text[-(room-6):]))
            budget-=len(selected[-1])+2
            if len(selected)==8:break
        if not selected:return ''
        return ('【你自己的近期推理】仅供延续思路，推断须按当前事实复核。\n'
                +'\n\n'.join(reversed(selected)))

    def _opening_notes(self):
        if not self.persist_opening_notes:
            return self._thought_context()
        previous=self.state.replay[-1] if self.state.replay else {}
        start=previous.get('thought_cursor',0)
        self._opening_thought_cursor=len(self.state.thoughts)
        if type(start) is not int or not 0 <= start <= self._opening_thought_cursor:
            start=0
        return self._thought_context(start=start)

    @staticmethod
    def _with_private_notes(messages, private_context):
        if not private_context or not private_context[1]:return messages
        index,notes=private_context
        messages=list(messages)
        messages[index]={**messages[index],'content':messages[index]['content']+'\n\n'+notes}
        return messages

    def _chat_turn(self, messages, tools, *, period=None, phase='行动', private_context=None,
                   on_thought=None, on_continuation_error=None, request_overrides=None,
                   sent_messages=None, **kwargs):
        config=self._request_config()
        if request_overrides:config.update(request_overrides)
        if self.strict_model_requests:
            def fail_continuation(exc):
                raise exc
            config['_on_continuation_error']=fail_continuation
        elif on_continuation_error:config['_on_continuation_error']=on_continuation_error
        # Add to a request copy so observers and shared dialogue never receive private notes.
        if private_context is None and period is not None:
            notes=self._thought_context(include_actions=True)
            if notes:messages=[*messages[:-1],{'role':'user','content':notes},messages[-1]]
        else:
            messages=self._with_private_notes(messages,private_context)
        if sent_messages is not None:
            sent_messages[:] = messages
        fragments=[]
        prefix=None
        if self.trace_cache_prefix:
            mode='audience' if phase.startswith('密谈 · ') else self.ui.role

            def trace_request(body, message_key):
                nonlocal prefix
                if prefix is None:
                    try:
                        prefix=self._cache_trace.observe(mode,config,body,message_key)
                    except (TypeError, ValueError):
                        # A provider-specific SDK value may not have a stable representation.
                        pass

            config['_trace_request_body']=trace_request

        def record(text, *, interrupted=False, discarded=False):
            if self._remember_thought(period,phase,text,interrupted=interrupted) and on_thought:
                on_thought(text,interrupted=interrupted,discarded=discarded)

        def capture(kind, text):
            if kind=='thinking':
                fragments.append(text)
            elif kind=='reset' and fragments:
                record(''.join(fragments),interrupted=True,discarded=True)
                fragments.clear()

        if period is not None:config['_on_reasoning_delta']=capture
        try:
            msg,stats=self._provider().chat_turn(messages, tools, config, **kwargs)
        except Exception:
            capture('reset','')
            raise
        text=msg.get('reasoning_content')
        streamed=''.join(fragments)
        interrupted=stats.get('stop_reason') in ('length','max_tokens')
        if text:
            record(text,interrupted=interrupted)
            if streamed and streamed not in text:
                record(streamed.removeprefix(text),interrupted=True,discarded=True)
        elif streamed:
            record(streamed,interrupted=interrupted,discarded=True)
        if prefix is not None:
            stats={**stats,'cache_prefix':prefix}
        return msg,stats

    @staticmethod
    def _control_context(state):
        context=state.get('context',{})
        return '\n'.join(context[key] for key in ('prompt','summary') if context.get(key))

    def _system(self,player):
        text=self.ui.system()
        update=self._control_context(player.action_state()) if hasattr(player,'action_state') else ''
        return text+'\n'+update if update else text

    def _usage(self,stats):
        for key,value in stats.items():
            if isinstance(value,(int,float)) and not isinstance(value,bool):self.state.usage[key]=self.state.usage.get(key,0)+value

    def request_usage(self, stats, *, period, phase, step, attempt=1):
        hit, miss = stats.get('hit', 0), stats.get('miss', 0)
        reported = bool(hit or miss) and stats.get('usage_reported', True)
        try:
            endpoint = urlsplit(self.cfg.get('base_url') or '').hostname
        except ValueError:
            endpoint = None
        usage={'period':period,'phase':phase,'step':step,'attempt':attempt,'role':self.ui.role,
                'model':self.cfg.get('model') or '','protocol':self.cfg.get('provider') or 'openai',
                'endpoint':endpoint,'hit':hit if reported else None,
                'miss':miss if reported else None,'output':stats.get('out_tokens'),
                'stop':stats.get('stop_reason'),'estimated':bool(stats.get('estimated'))}
        if 'cache_prefix' in stats:
            usage['cache_prefix']=stats['cache_prefix']
        return usage

    def _prepare(self,player):
        if hasattr(player,'action_state'):
            state=player.action_state()
            if state['generation']!=self.state.generation:
                if state['context'].get('reset_memory'):
                    self.state=LLMState(usage=deepcopy(self.state.usage),event_cursor=player.events(0)['cursor'],
                                        generation=state['generation'],thoughts=self.state.thoughts)
                else:self.state.generation=state['generation']

    @staticmethod
    def _dialogue(player,messages):
        if hasattr(player,'record_dialogue'):player.record_dialogue(messages)
    PROSE={'query','text','summary','note','old','new','source','content','reason','output','inputs'}

    def _arguments(self,arguments):
        """入口：模型用本地化键值（金/农场/步兵），翻回引擎认的短键。

        正文参数（text/summary/note/…）不碰：里面出现"木"是文章，不是键值。
        """
        values=getattr(self.ui,'localized_values',None)
        if not isinstance(arguments,dict) or values is None:return arguments
        table=values()
        def fix(value):
            if isinstance(value,str):return table.get(value,value)
            if isinstance(value,list):return [fix(item) for item in value]
            if isinstance(value,dict):return {k:fix(v) for k,v in value.items()}
            return value
        return {key:(value if key in self.PROSE else fix(value)) for key,value in arguments.items()}

    def _submit(self,player,action,arguments):
        if self._allowed_actions is not None and (not isinstance(action,str) or action not in self._allowed_actions):
            # 把收到的名字原样回给模型：名字畸形（重复、带空格、拼错）时它才能自己纠正，
            # 否则只会看到一句“该工具未开放”，反复盲试。
            got = action if isinstance(action, str) else repr(action)
            return {'api':player.api_version,'actor':player.actor,'action':action,'period':self._observed_period,
                    'ok':False,'status':'rejected','code':'tool_not_exposed',
                    'message':self.ui.text('llm.tool_not_exposed')+f'（收到的名字：{got!r}）','data':None}
        if action!='memory_search' or hasattr(player,'action_state'):return player.submit(action,self._arguments(arguments))
        base={'api':player.api_version,'actor':player.actor,'action':action,'period':player.observe()['period']}
        try:
            if not isinstance(arguments,dict) or set(arguments)-{'query','limit'}:raise ValueError('memory_search 参数为 query 与可选 limit')
            data=memory.search(self.state.history,render=self._memory_render,**arguments)
        except (ValueError,TypeError) as exc:return {**base,'ok':False,'status':'rejected','code':'invalid_arguments','message':str(exc),'data':None}
        return {**base,'ok':True,'status':'effective','code':None,'message':'','data':data}

    def _memory_render(self,action,arguments,receipt):
        """Render an old JSON history line through the same UI the model sees."""
        render=getattr(self.ui,'receipt',None)
        if not callable(render):return ''
        try:return render({**receipt,'action':action},arguments)
        except (KeyError,TypeError,ValueError,AttributeError,IndexError):return ''

    def _receipt(self,player,action,arguments,receipt):pass
    def _exchange(self,player,assistant,replies):pass

    def _opening_dialogue(self, messages):
        return [messages[0], messages[-1]]
    def _after_batch(self,player,messages,emit):return False
    def _schemas(self,player):
        schemas=player.actions()
        return schemas if any(s['function']['name']=='memory_search' for s in schemas) else [*schemas,deepcopy(memory.SCHEMA)]

    def _tail(self,obs,batch,tool_tokens):return self.ui.state(obs,batch['items'])

    def _replay_record(self,period,messages,notes):
        record={'turn':period,'messages':messages}
        if self.persist_opening_notes:
            record['messages']=self._with_private_notes(messages,(0,notes))
            record['thought_cursor']=self._opening_thought_cursor
        return record

    def _yield_seat(self):
        """A new executor will continue the turn after this paired batch."""
        return False

    def _completion_action(self):return 'end_turn'

    def _completion_summary(self,action,receipt):
        if action==self._completion_action() and receipt['ok']:return receipt['data']['text']
        return None

    def _continue_prompt(self):return self.ui.text('llm.continue')

    def _cache_key(self,player):return player.actor

    def _context(self,player,obs,batch,tools,*,extra_input_tokens=0):
        tool_tokens=ctx.est_tokens(json.dumps(tools,ensure_ascii=False))+extra_input_tokens
        tail,image=self._tail(obs,batch,tool_tokens)
        return ctx.build(cfg=self.cfg,mem=self.state.replay,sums=self.state.summaries,blocks=self.state.blocks,
                         system_text=self._system(player),tail_text=tail,tail_map=image,archive_messages=self.ui.text,
                         tool_tokens=tool_tokens,long_memory=self.state.long_memory)

    def _compact(self,player,messages,plan,tools,emit):
        # ctx.slide operates on a client-owned memory store, never the game world.
        memory=SimpleNamespace(turn_memory={player.actor:self.state.replay},summary_blocks={player.actor:self.state.blocks},turn=player.observe()['period'])
        dropped=ctx.slide(memory,player.actor,plan)
        if not dropped:return
        summary='\n'.join(f'第{row["turn"]}期：{row["text"]}' for row in self.state.summaries if dropped[0]['turn']<=row['turn']<=dropped[-1]['turn'])
        # 压缩成功后块里存的是「当时那份长期记忆」，会被下一次压缩整体取代；压缩失败时
        # 存的是逐期小结，不能被取代——归档渲染据此决定要不要重播这个块。
        snapshot=False
        if plan.compact:
            # Reuse the actual request prefix once, without dumping the same
            # replay as JSON again. The compression input keeps its own budget;
            # the OUTPUT is uncapped（用户 2026-11-19「正式取消压缩文本上限」）：
            # hy4-flash 旧记忆涨到 7k+ 字后，一次压缩的自然输出 ≈13k token（含 ~6k
            # 上游强开的思考），8192 上限让每轮都 length 腰斩、十次重试全废再回退；
            # 不设上限后同一 prompt 以 stop 自然收尾。截断拒绝纪律照旧保留。
            ceiling=plan.budget or int(self.cfg.get('ctx_window') or 128000)
            instruction={'role':'user','content':self.ui.text('llm.compact',memory=self.state.long_memory,history=summary)}
            instruction_tokens=ctx.msg_tokens(instruction)
            system_tokens=ctx.msg_tokens(messages[0]) if messages else 0
            tool_tokens=ctx.est_tokens(json.dumps(tools,ensure_ascii=False)) if tools else 0
            compact_tools=tools if ctx.SAFETY_TOKENS+system_tokens+instruction_tokens+tool_tokens<=ceiling else []
            reserve=ctx.SAFETY_TOKENS+(tool_tokens if compact_tools else 0)
            budget=max(0,ceiling-reserve-instruction_tokens)
            prefix=[];pending=set();used=0
            for message in messages:
                cost=ctx.msg_tokens(message)
                if used+cost>budget:break
                prefix.append(deepcopy(message));used+=cost
                if message.get('role')=='assistant':pending.update(c['id'] for c in message.get('tool_calls',[]))
                elif message.get('role')=='tool':pending.discard(message.get('tool_call_id'))
            while pending and prefix:
                last=prefix.pop()
                if last.get('role')=='tool':pending.add(last['tool_call_id'])
                if last.get('role')=='assistant':pending.difference_update(c['id'] for c in last.get('tool_calls',[]))
            prompt=prefix+[instruction]
            try:
                if ctx.messages_tokens(prompt)+reserve>ceiling:
                    raise ValueError('Compression instruction cannot fit the configured window')
                request_cfg={**self._request_config(),'_context_compaction':True}
                for attempt in range(1,11):
                    if emit:emit(self.ui.text('llm.compacting',actor=player.actor,attempt=attempt,limit=10))
                    compressed,stats=self._provider().complete_text(prompt,request_cfg,max_tokens=NO_OUTPUT_LIMIT,tools=compact_tools)
                    self._usage(stats)
                    report=getattr(player,'report_model',None)
                    if report:report('usage',**self.request_usage(stats,period=memory.turn,phase='compaction',step=attempt))
                    thought=stats.get('reasoning_content')
                    interrupted=stats.get('stop_reason') in ('length','max_tokens')
                    if self._remember_thought(memory.turn,'记忆压缩',thought,interrupted=interrupted) and emit:
                        label='记忆压缩未完成' if interrupted else '记忆压缩'
                        emit(self.ui.text('llm.thinking',actor=player.actor,text=f'【{label}】{thought}'))
                    stop=stats.get('stop_reason')
                    if stop in ('tool_calls','tool_use','function_call','incomplete'):
                        raise ValueError('Compression returned a tool call or incomplete response')
                    if isinstance(compressed,str) and len(compressed.strip())>=20 and not interrupted:break
                else:raise ValueError('Empty, too short, or truncated memory compression after 10 attempts')
            except Exception as exc:
                # Legacy behavior: compression is optional. Keep the previous
                # long-term memory and archive these turns using their summaries.
                diagnostic=getattr(player,'report_fault',None)
                if diagnostic:diagnostic('记忆压缩',exc,stage=self.cfg.get('model'))
                if self.strict_model_requests and isinstance(exc,(EndpointError,TimeoutError)):raise
                if emit:emit(self.ui.text('llm.compact_failed',actor=player.actor,error=type(exc).__name__))
            else:
                summary=compressed.strip();self.state.long_memory=summary;snapshot=True
        if plan.compact and summary:self.state.blocks.append({'from':dropped[0]['turn'],'to':dropped[-1]['turn'],'at':memory.turn,'text':summary,'memory':snapshot})
        # Long memory subsumes older archive blocks; summaries remain available
        # through the bounded searchable history.
        self.state.blocks=self.state.blocks[-20:]
        self.state.summaries=self.state.summaries[-240:]
        if emit:emit(self.ui.text('llm.archived',actor=player.actor,count=len(dropped)))

    def play(self,player,*,max_steps=None,emit=None,head=None,on_call=None,on_result=None,on_stream=None):
        self._prepare(player)
        rules=getattr(self.ui,'rules',None)
        if callable(rules):rules(player.rules('all'))
        obs=player.observe()
        if not obs['can_act']:return []
        tools=self.ui.actions(self._schemas(player));batch=player.events(self.state.event_cursor)
        self._allowed_actions={tool['function']['name'] for tool in tools}
        self._observed_period=obs['period']
        notes=self._opening_notes()
        messages,plan=self._context(player,obs,batch,tools,extra_input_tokens=ctx.est_tokens(notes))
        private_context=(len(messages)-1,notes)
        self._dialogue(player,self._opening_dialogue(messages))
        cache_key=self._cache_key(player)
        description=self.ui.context_plan(plan);hit=ctx.rolling_hit(cache_key)
        if hit is not None:description+=self.ui.text('context.observed',ratio=hit)
        heading=self.ui.text('llm.context',actor=player.actor,plan=description)
        report=getattr(player,'report_model',None)
        observed=report and report('context',text=heading,period=obs['period'],role=getattr(self.ui,'role','player'),
                                   model=self.cfg.get('model') or '',protocol=str(self.cfg.get('provider') or 'openai').strip().lower())
        if observed:emit=lambda message:report('text',text=message)
        elif head:head(heading)
        elif emit:emit(heading)
        start=len(messages)-1;receipts=[];ended=False;completion=self._completion_action()
        full_replies={}
        sent_messages=[]
        limit=int(max_steps if max_steps is not None else self.cfg.get('max_steps',28))
        if limit<1:raise ValueError('max_steps must be positive')
        diagnostic=getattr(player,'report_fault',None)
        note_step=getattr(player,'note_step',None)
        if callable(note_step):note_step(0,limit)
        for step in range(limit):
            if callable(note_step):note_step(step+1,limit)
            if observed:report('request',count=step+1,limit=limit)
            elif emit:emit(self.ui.text('llm.request',actor=player.actor,count=step+1))
            def stream(event, **fields):
                if on_stream:
                    try:on_stream(player.actor, {'event':event,'call':step+1,'period':obs['period'],**fields})
                    except Exception:pass
            stream('begin')
            def delta(kind, text):
                stream('reset' if kind=='reset' else 'delta',kind=kind,text=text)
            def log_extra_thought(text, *, interrupted, discarded):
                if emit and discarded:
                    label='未完成的推理' if interrupted else '流式推理'
                    emit(self.ui.text('llm.thinking',actor=player.actor,text=f'【{label}】{text}'))
            try:
                msg,stats=self._chat_turn(messages,tools,period=obs['period'],private_context=private_context,
                    sent_messages=sent_messages,on_thought=log_extra_thought,
                    on_continuation_error=(lambda exc:diagnostic('模型续写',exc,stage=f'{self.cfg.get("model")} · 第 {step+1} 次调用')) if diagnostic else None,
                    on_retry=(lambda attempt,error,wait,total:emit(self.ui.text('llm.retry',actor=player.actor,attempt=attempt,total=total,error=error,wait=wait))) if emit else None,
                    **({'on_delta':delta} if on_stream else {}))
            except Exception as exc:
                role=getattr(self.ui,'role','player')
                exc.add_note(f'第 {obs["period"]} 回合 · {player.actor} · {role} · '
                             f'{self.cfg.get("model", "LLM")} · 第 {step+1} 次调用')
                stream('failed')
                raise
            if ctx.is_archive_reasoning_placeholder(msg.get('reasoning_content')):
                msg.pop('reasoning_content', None)
            # Authoritative reconciliation also removes any aborted continuation.
            stream('complete',thinking=msg.get('reasoning_content') or '',body=msg.get('content') or '',
                   tokens=stats.get('out_tokens'),estimated=bool(stats.get('estimated')),seconds=stats.get('wall'))
            self._usage(stats)
            ctx.record_hit(cache_key,stats.get('hit',0),stats.get('miss',0))
            if observed:
                phase = 'opening' if len(messages)-1 == start else 'followup'
                usage = self.request_usage(stats,period=obs['period'],phase=phase,step=step+1)
                report('usage',**usage)
            calls=msg.get('tool_calls') or []
            assistant={key:deepcopy(msg[key]) for key in ('content','reasoning_content','tool_calls',REPLAY_KEY) if key in msg}
            assistant['role']='assistant';messages.append(assistant)
            if emit and msg.get('content'):emit(self.ui.text('llm.speech',actor=player.actor,text=msg['content']))
            if emit and msg.get('reasoning_content'):emit(self.ui.text('llm.thinking',actor=player.actor,text=msg['reasoning_content']))
            # Validate the batch before any action, to avoid malformed provider
            # responses leaving executed commands without replay counterparts.
            ids=[call.get('id') for call in calls]
            if any(not isinstance(ident,str) or not ident for ident in ids) or len(set(ids))!=len(ids):raise ValueError('Invalid provider tool IDs')
            self._dialogue(player,[assistant])
            batch_receipts=[];batch_contents=[];dialogue_replies=[]
            for call in calls:
                fn=call.get('function') or {};action=fn.get('name');arguments={}
                try:
                    arguments=tool_arguments(fn.get('arguments'))
                except (ValueError,TypeError) as exc:
                    message=str(exc)
                    if stats.get('stop_reason') in ('length','max_tokens'):
                        message += '（上一段回复写到工具参数时达到输出上限，参数被截断；请把内容压缩后重发完整参数对象）'
                    receipt={'api':player.api_version,'actor':player.actor,'action':action,'period':obs['period'],
                             'ok':False,'status':'rejected','code':'invalid_arguments','message':message,'data':None}
                    if observed and on_result is None:
                        report('receipt',action=action,arguments=fn.get('arguments'),receipt=receipt)
                else:
                    if action == 'court':
                        # A meeting can interrupt a batch before its tool replies pair up.
                        self._meeting_actions = messages[start+1:]
                        try:
                            receipt=self._submit(player,action,arguments)
                        finally:
                            self._meeting_actions = []
                    else:
                        receipt=self._submit(player,action,arguments)
                private = receipt.pop('_private_dialogue', None)
                receipts.append(receipt);batch_receipts.append(receipt)
                if receipt.get('code')=='tool_not_exposed' and emit and not observed:emit('⚠ '+receipt['message'])
                render=getattr(self.ui,'receipt',None)
                public_content=render(receipt,arguments) if callable(render) else json.dumps(receipt,ensure_ascii=False)
                content=public_content
                if private is not None:
                    content += '\n' + (private if isinstance(private,str) else json.dumps(private,ensure_ascii=False))
                trimmed=ctx.trim_tool_content(content,action,plan.tool_trim) if isinstance(content,str) else content
                if trimmed!=content:full_replies[len(messages)-start]=content
                message={'role':'tool','tool_call_id':call['id'],'content':trimmed}
                messages.append(message)
                dialogue_replies.append({**message,'content':public_content})
                batch_contents.append(content if callable(render) and isinstance(content,str) else '')
                self._receipt(player,action,fn.get('arguments'),receipt)
                if on_result:on_result(action,fn.get('arguments'),receipt)
                summary=self._completion_summary(action,receipt)
                if summary is not None:
                    ended=True
                    if completion=='end_turn':stream('summary',text=summary)
                    self.state.summaries.append({'turn':obs['period'],'text':summary})
            memory.record(self.state.history,obs['period'],memory.action_text(assistant,calls,batch_receipts,batch_contents))
            if on_call:on_call(step,receipts)
            assert_paired(messages[start:])
            self._dialogue(player,dialogue_replies)
            self._exchange(player,assistant,messages[-len(calls):] if calls else [])
            if hasattr(player,'action_state') and not player.action_state()['active']:
                if emit:emit(player.action_state()['context'].get('prompt','Actor control changed'))
                return receipts
            current_observation=player.observe()
            if self._yield_seat():
                ended = True
                break
            if not current_observation['can_act']:ended=True
            if self._after_batch(player,messages,emit):
                obs=player.observe();batch=player.events(self.state.event_cursor)
                notes=self._opening_notes()
                messages,plan=self._context(player,obs,batch,tools,extra_input_tokens=ctx.est_tokens(notes))
                private_context=(len(messages)-1,notes)
                start=len(messages)-1;ended=False
                full_replies.clear()
                continue
            if ended:break
            # 不再在批次之间追加上下文：模型本来就带着自己的对话历史与全部工具回执，
            # 要看最新状态就再调一次专门工具。回合开局的战情总纲负责给全景。
            if not calls:
                more=self._continue_prompt()
                if stats.get('stop_reason') in ('length','max_tokens'):
                    more += '\n（上一段回复达到输出上限而被截断；请精简内容，直接继续或提交完整工具调用。）'
                messages.append({'role':'user','content':more})
        # Only the normal end_turn gate can finish a step-limited turn.
        if not ended and completion=='end_turn':
            fallback='达到本回合调用上限；已执行行动以回执为准，其余计划下回合继续。'
            receipt=self._submit(player,'end_turn',{'summary':fallback})
            receipts.append(receipt)
            if not receipt['ok']:raise RuntimeError(self.ui.text('llm.limit')+' '+receipt['message'])
            self.state.summaries.append({'turn':obs['period'],'text':fallback})
            messages.append({'role':'user','content':fallback})
            if emit:emit(fallback)
            if on_result:on_result('end_turn',{'summary':fallback},receipt)
        # Store the observation separately from any archive merged into the request.
        replay=deepcopy([plan.tail_message,*messages[start+1:]])
        for index,content in full_replies.items():replay[index]['content']=content
        record=self._replay_record(obs['period'],replay,notes)
        record['_tokens']=ctx.messages_tokens(record['messages']);self.state.replay.append(record)
        self.state.event_cursor=batch['cursor']
        self._compact(player,sent_messages,plan,tools,emit)
        return receipts

    def search_memory(self,query,limit=3):return memory.search(self.state.history,query,limit,render=self._memory_render)

    def to_save(self):return {'kind':self.kind,'version':self.version,'state':self.state.to_save()}
