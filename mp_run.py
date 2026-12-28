"""Session host CLI: clients act through PlayerSession, host settles and saves."""
from __future__ import annotations
import argparse
from functools import partial
import json
import os
from pathlib import Path
import queue
import re
import sys
import time

from ui.terminal import Console
from host import GameHost
from ui import load_ui
from engine.config import read_config, require_ready, PreparedConfig
from engine.diagnostics import exception_info, format_fault
from clients.config import require_model_fields, model_issues
from presentation.context_stats import MODEL_PROTOCOLS, model_role

CONSOLE=None
ANSI_ESCAPE=re.compile(r'\033\[[0-9;]*m')


def to_journal(path,text):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('a',encoding='utf-8') as stream:stream.write(ANSI_ESCAPE.sub('',text)+'\n')


def write_fault(path,text):
    try:to_journal(path,text)
    except OSError as exc:print(f'{text}\n写入日志失败：{type(exc).__name__}: {exc}',file=sys.stderr)


def echo_line(text):
    if CONSOLE is not None:CONSOLE.write(text)
    else:print(ANSI_ESCAPE.sub('',text),flush=True)


def panel_note(journal_path,text,head=False):
    to_journal(journal_path,text)
    if CONSOLE is not None and CONSOLE.panel_on:CONSOLE.set_panel(head=text if head else None,note=None if head else text)
    else:echo_line(text)


def make_world(cfg,force_new,save_path):
    if not force_new and Path(save_path).exists():return GameHost.load(save_path,cfg),False
    host=GameHost.new(cfg);host.save(save_path);return host,True


class Observer:
    def __init__(self,host,journal_path,*,resume=False,ordered_turns=False):
        required=('add','records','announce','send','board')
        describe=getattr(host,'management',None)
        available=describe() if callable(describe) else tuple(name for name in required if callable(getattr(host,name,None)))
        missing=[name for name in required if name not in available]
        if missing:raise ValueError('当前发行版不支持终端管理接口：'+', '.join(missing))
        self.host,self.path=host,Path(journal_path)
        self.ordered_turns=ordered_turns
        self.parallel_panel=None
        self.ui=host.ui
        records=host.records()
        self.event=max([0,*[row['id'] for row in records['events']]]) if resume else 0
        self.action_events_seen=set()
        self.faults_seen=0
        # Dispatch IDs are allocated before delivery; a delayed spy can arrive
        # after a newer letter. A maximum ID would silently skip that report.
        self.messages_seen={row['id'] for row in records['messages']} if resume else set()
        self.overview_period=None
        self.pending={};self.results=[];self.stop_requested=False;self.paused=False
        # 看海时最常问的两件事：现在是谁在行动、他为什么这么做。
        # (period,actor) 作键：同一国跨回合连续行动时也要重新打抬头。
        self.current_actor=None;self.started_at=0;self.show_thinking='brief';self.last_thinking=''
        self.model_contexts={};self.consultations={}
        self.diplomat_hosts={}
        self.settlement_period=None
        # 完整思考另存一份：日志只保留结论和回执，免得一局几千行全是内心戏。
        self.thoughts=Path(journal_path).with_suffix('.thoughts.md')
    def names(self):
        return {**{a:r['name'] for a,r in self.host.roster.items()},
                **{a:c.cfg['name'] for a,c in getattr(self.host,'diplomat_clients',{}).items()}}
    def report_faults(self):
        faults=getattr(self.host,'faults',())
        pending=faults[self.faults_seen:]
        if pending:
            names=self.names()
            for row in pending:
                write_fault(self.path,format_fault(self.ui,row,names))
                self.faults_seen+=1
                if row.get('stage')=='模块动作':
                    self.notice(self.ui.text('console.module_fault',period=row['period'],action=row['action'],
                                             kind=row['type'],error=row['message']))

    def role_marker(self,actor,period=None):
        info=self.model_contexts.get(actor)
        if info is None or info['period']!=(self.host.clock() if period is None else period):return ''
        return model_role(self.ui.text,info['role'])
    def actor_label(self,actor):
        name=self.names()[actor]
        role=self.role_marker(actor)
        return f'{role} {name}' if role else name
    def parallel_progress(self,remaining):
        if CONSOLE is None or not CONSOLE.panel_on:return
        models={}
        clients=[]
        for actor,client in self.host.clients.items():
            if actor not in self.host.roster:continue
            seat_cfg=getattr(client,'cfg',{})
            default=seat_cfg.get('agent') or '规则 AI'
            model=seat_cfg.get('model') or default
            monarch=getattr(client,'monarch',None)
            if monarch is not None:
                model=f'首辅 {model} / 君主 {monarch.cfg["model"]}'
                clients.append(monarch)
            clients.append(client)
            models.setdefault(model,[]).append(self.host.roster[actor]['name'])
        clients.extend(getattr(self.host,'diplomat_clients',{}).values())
        hit=miss=output=0
        for client in clients:
            usage=getattr(getattr(client,'state',None),'usage',{}).copy()
            hit+=usage.get('hit',0)
            miss+=usage.get('miss',0)
            output+=usage.get('out_tokens',0)
        inputs=hit+miss
        rate=f'{hit/inputs:.1%}' if inputs else '—'
        heading=(f'未完成 {remaining} 国 · 全局缓存命中率 {rate} · 输入 {inputs:,} tokens · 输出 {output:,} tokens\n'
                 +' · '.join(f'{"、".join(names)} {model}' for model,names in models.items()))
        if heading!=self.parallel_panel:
            CONSOLE.set_panel(head=heading)
            self.parallel_panel=heading

    def show_model_context(self,actor,info,*,journal=True):
        protocol=MODEL_PROTOCOLS.get(info['protocol'],info['protocol'])
        label=self.actor_label(actor)
        identity=self.ui.text('console.model_identity',actor=label,model=info['model'] or 'LLM',protocol=protocol)
        heading=identity+'\n'+info['text'].replace('🧠 '+actor+' ','🧠 '+label+' ',1)
        if self.ordered_turns:
            if journal:to_journal(self.path,heading)
        elif journal:panel_note(self.path,heading,head=True)
        elif CONSOLE is not None and CONSOLE.panel_on:CONSOLE.set_panel(head=heading)
    def audience_event(self,actor,fields):
        stage=fields['stage']
        panel=not self.ordered_turns and CONSOLE is not None and CONSOLE.panel_on
        if stage=='close':
            self.report_faults()
            if panel:
                CONSOLE.clear_panel()
                context=self.model_contexts.get(actor)
                if context is not None:self.show_model_context(actor,context,journal=False)
            return
        speaker=fields['speaker']
        visitor=fields['visitor']
        if stage=='spoken':
            echo_line(f'🗣 【密谈 {fields["round"]}/{fields["limit"]}】{speaker} {fields["text"]}')
        elif stage=='payment':
            if event := fields.get('event'):
                self.show_action_event(event)
            else:
                self.line(self.ui.text('diplomat.dialogue.live_award_failed',period=fields['period'],
                                       round=fields['round'],limit=fields['limit'],speaker=speaker,
                                       reason=fields['reason']))
        elif stage=='thought':
            label=speaker
            if fields.get('peer') or speaker==fields['visitor']:
                label=f'[纵横家] {speaker.removesuffix("（纵横家）")}'
            suffix=' · 未完成' if fields['interrupted'] else ''
            heading=f'【第 {fields["period"]} 回合 · {fields["phase"]} {fields["round"]}/{fields["limit"]}{suffix}】'
            line=f'💭 {label} {heading}{fields["text"]}'
            if fields['phase']=='密谈' and fields['interrupted']:
                to_journal(self.thoughts,line)
            else:self.model_output(line)
        elif panel:
            heading=f'【密谈】{fields["court"]}与{visitor}'
            if stage=='consent':
                kind = '答复同行密谈邀约' if fields.get('peer') else '答复召见'
                status=(f'{speaker} {kind} {fields["round"]}/{fields["limit"]} · '
                        f'本轮后剩 {fields["remaining"]} 轮，届时无答复则自动拒绝')
            else:
                heading+=f' · 第 {fields["round"]}/{fields["limit"]} 轮'
                if 'call' in fields:
                    heading+=f' · 个人调用 {fields["call"]}/{fields["call_limit"]}'
                status=f'{speaker}正在发言'
            CONSOLE.clear_panel()
            CONSOLE.set_panel(head=heading,note=status)
    def model_event(self,actor,event,fields):
        if event=='context':
            self.actor_start(actor)
            if fields['role']=='monarch':
                if self.pending.get(actor):self.flush(actor)
                self.consultations[actor]=self.model_contexts.get(actor)
                if not self.ordered_turns and CONSOLE is not None:CONSOLE.clear_panel()
            self.model_contexts[actor]=fields
            self.show_model_context(actor,fields)
        elif event=='resume' and actor in self.consultations:
            context=self.consultations.pop(actor)
            if context is not None:
                self.model_contexts[actor]=context
                if not self.ordered_turns and CONSOLE is not None:CONSOLE.clear_panel()
                self.show_model_context(actor,context,journal=False)
        elif event=='request':
            if self.ordered_turns:return
            role=self.model_contexts[actor]['role']
            key='console.model_deliberating' if role=='monarch' else 'console.model_waiting'
            text=self.ui.text(key,actor=self.actor_label(actor),**fields)
            if CONSOLE is not None and CONSOLE.panel_on:CONSOLE.set_panel(note=text)
            else:echo_line(text)
        elif event=='usage':
            trace={'event':'model_usage','actor':actor,**fields}
            to_journal(self.path,json.dumps(trace,ensure_ascii=False,separators=(',',':')))
        elif event=='text':self.model_output(fields['text'])
        elif event=='receipt':self.result(actor,fields['action'],fields['arguments'],fields['receipt'])
        elif event=='batch':self.on_call(actor,fields['step'],fields['receipts'])
        elif event=='audience':self.audience_event(actor,fields)
        elif event=='diplomat':self.diplomat_event(**fields)

    def diplomat_event(self,actor,event,fields):
        if event=='start':
            host=fields['host']
            self.diplomat_hosts[actor]=host
            self.actor_start(actor)
        elif event=='finish':
            self.report_faults()
            self.flush(actor)
            self.actor_finish(actor,fields['seconds'])
            self.diplomat_hosts.pop(actor)
        else:self.model_event(actor,event,fields)

    def snapshot(self):
        method=getattr(self.host,'observer_snapshot',None)
        if not callable(method):raise ValueError(self.ui.text('console.unsupported',name='observer_snapshot'))
        return method()
    def board(self):
        if callable(getattr(self.host,'observer_snapshot',None)):
            return self.ui.console.overview(self.snapshot())
        return self.host.board()
    def show_overview(self):
        period=self.host.clock()
        if self.overview_period==period:return
        self.line(self.ui.text('console.period',period=period))
        self.line(self.board())
        self.overview_period=period
    def model_output(self,text):
        if text.startswith('📜'):
            to_journal(self.path,text)
            return
        # Preserve speech and reasoning in the journal; reasoning may be folded on screen.
        for actor in self.names():
            name=self.actor_label(actor)
            for icon in ('🗣','💭','🧠','⚠','⏳'):
                text=text.replace(icon+' '+actor+' ',icon+' '+name+' ',1)
        if text.startswith('💭'):
            self.last_thinking=text
            to_journal(self.thoughts,text)   # 全文另存，主日志保持可读
            if self.show_thinking=='off':
                return
            if self.show_thinking!='full':
                # 摘要模式：终端只留思考的第一行。
                first=next((row for row in text.splitlines() if row.strip()),'')
                if len(first)>160:first=first[:160]+'…'
                # 进滚动区（不是状态面板）：看海时要能往回翻“当时为什么这么做”。
                echo_line(first)
                return
            echo_line(text)
            return
        if text.startswith('⏳') and '正在等待模型' in text:
            # 每次模型往返一行，纯进度噪声：只进状态面板，不进日志。
            if self.ordered_turns:return
            if CONSOLE is not None and CONSOLE.panel_on:CONSOLE.set_panel(note=text)
            else:echo_line(text)
            return
        if text.startswith(('⚠','🧠','⏳')):self.notice(text)
        else:self.line(text)
    def actor_start(self,actor):
        key=(self.host.clock(),actor)
        if key==self.current_actor:return
        self.current_actor=key;self.started_at=time.monotonic()
        clear=getattr(CONSOLE,'clear_panel',None)
        if callable(clear) and not self.ordered_turns:clear()
        names=self.names();label=names.get(actor,actor)
        if actor in self.diplomat_hosts:
            host=self.diplomat_hosts[actor]
            label=(self.ui.text('console.diplomat_at',actor=label,host=names[host]) if host is not None
                   else self.ui.text('console.diplomat_on_road',actor=label))
        self.line(self.ui.text('console.actor_start',actor=label,period=self.host.clock()))
    def actor_finish(self,actor,seconds=None):
        if not self.current_actor or self.current_actor[1]!=actor:return
        if seconds is None:seconds=time.monotonic()-self.started_at
        self.line(self.ui.text('console.actor_finish',actor=self.names().get(actor,actor),seconds=seconds))
        self.current_actor=None
    def context_head(self,text):
        for actor,name in self.names().items():
            if text.startswith('🧠 '+actor+' '):self.actor_start(actor)
            text=text.replace('🧠 '+actor+' ','🧠 '+name+' ',1)
        self.notice(text,head=True)
    def line(self,text):
        # 规则全量、行情全量这类长回执在日志里只留开头，完整内容仍在回执与审计里。
        clipped=text if len(text)<=2000 else text[:2000]+f'\n…（回执共 {len(text)} 字，已截断）'
        to_journal(self.path,clipped);echo_line(text)
    def notice(self,text,head=False):
        if self.ordered_turns:self.line(text)
        else:panel_note(self.path,text,head)
    def result(self,actor,action,arguments,receipt):
        deferred=receipt.get('automatic') in ('production_queue','auto_trades','diplomacy_finish')
        if deferred:
            period=receipt.get('period',self.host.clock())
            if self.settlement_period!=period:
                self.settlement_period=period
                clear=getattr(CONSOLE,'clear_panel',None)
                if callable(clear) and not self.ordered_turns:clear()
                self.line(self.ui.text('console.settlement_start',period=period))
        else:self.actor_start(actor)
        role=self.role_marker(actor,receipt.get('period'))
        self.pending.setdefault(actor,[]).append((action,arguments,receipt,role))
        if (action=='court' and receipt['ok'] and isinstance(arguments,dict)
                and arguments.get('action') in ('gift','pay')):
            self.flush(actor)
            event_id = (receipt.get('data') or {}).get('event_id')
            if type(event_id) is int:
                self.action_events_seen.add(event_id)
        automatic_march=receipt.get('automatic')=='march_orders'
        client=self.host.clients.get(actor)
        if getattr(client,'kind',None)=='rule' or automatic_march:
            self.flush(actor)
            self.action_events(actor if self.ordered_turns else None)
            if automatic_march or deferred or self.ordered_turns:return
            if action=='end_turn' and receipt['ok']:self.actor_finish(actor)
            try:
                if not self.host.player(actor).action_state().get('can_act'):self.actor_finish(actor)
            except Exception:pass
        # LLM batches finish in on_call, after their receipts have been flushed.
        # Closing here would make on_call restart the clock and report 0.0s.
    def flush(self,actor):
        remember=getattr(self.ui.console,'remember',None)
        # Settlement may eliminate an actor whose final receipts are still queued.
        # Keep rendering those receipts with the cached labels; an extinct actor
        # no longer has a player view and must not be queried for one.
        if callable(remember) and actor in self.host.actors():
            remember(self.host.player(actor).observe())
        for action,args,receipt,role in self.pending.pop(actor,[]):
            # Settlement receipts may be flushed after the clock advances.
            period=receipt.get('period')
            if type(period) is not int:period=self.host.clock()
            full=self.ui.console.action(period,actor,action,args,receipt,self.names())
            if role:full=role+' '+full
            to_journal(self.path,full)
            if receipt.get('ok') is False:
                trace={'event':'tool_rejected','actor':actor,'role':role,'period':period,
                       'action':action,'code':receipt.get('code'),'step':(receipt.get('steps') or {}).get('used')}
                to_journal(self.path,json.dumps(trace,ensure_ascii=False,separators=(',',':')))
            preview=getattr(self.ui.console,'preview',None)
            echo_line(preview(full,action=action) if callable(preview) else full)

    def on_call(self,actor,step,receipts):
        self.report_faults()
        self.actor_start(actor)
        self.line(self.ui.text('console.call',actor=self.actor_label(actor),count=step+1));self.flush(actor)
        self.action_events(actor if self.ordered_turns else None)
        if not _commands(self.host,self):self.stop_requested=True
        if self.ordered_turns or actor in self.diplomat_hosts:return
        if any(r.get('action')=='end_turn' and r.get('ok') for r in receipts):self.actor_finish(actor)
        else:
            # Control can end without an explicit end_turn, e.g. a council transition.
            try:
                if not self.host.player(actor).action_state().get('can_act'):self.actor_finish(actor)
            except Exception:pass
    def end_ordered_actor(self,actor,seconds):
        self.report_faults()
        self.flush(actor)
        self.action_events(actor)
        self.actor_finish(actor,seconds)

    def show_action_event(self,event):
        if event['id']>self.event and event['id'] not in self.action_events_seen:
            self.line(self.ui.console.event(event,self.names()))
            self.action_events_seen.add(event['id'])

    def action_events(self,actor=None):
        # Leave the general cursor untouched: an older announcement may still
        # be waiting for the boundary while a newer capture is shown now.
        for event in self.host.records()['events']:
            detail=event.get('details')
            if (isinstance(detail,dict) and detail.get('phase')=='action'
                    and (actor is None or detail.get('action_actor',detail.get('owner'))==actor)):
                self.show_action_event(event)

    def events(self,*,period=None):
        records=self.host.records()
        fresh_events=[]
        for event in records['events']:
            # These remain in player-visible history; the observer already
            # writes each primary receipt through flush().
            detail=event.get('details')
            mirrored=isinstance(detail,dict) and detail.get('source')=='action_receipt'
            if event['id']>self.event and event['id'] not in self.action_events_seen and not mirrored:fresh_events.append(event)
        messages=[message for message in records['messages'] if message['id'] not in self.messages_seen]
        if period is not None and (fresh_events or messages):
            self.line(self.ui.text('console.round_events',period=period))
        for event in fresh_events:self.line(self.ui.console.event(event,self.names()))
        self.event=max([self.event,*[row['id'] for row in records['events']]])
        self.action_events_seen.clear()
        for message in messages:
            full=self.ui.console.message(message,self.names())
            to_journal(self.path,full)
            preview=getattr(self.ui.console,'preview',None)
            echo_line(preview(full) if callable(preview) else full)
        self.messages_seen={row['id'] for row in records['messages']}


def _body(text):
    return Path(text[1:]).read_text(encoding='utf-8') if text.startswith('@') else text


def split_args(text):
    """Split a command body without eating Windows path separators."""
    if os.name != 'nt':
        import shlex
        return shlex.split(text)
    result, buf, quote = [], [], None
    for char in text:
        if quote:
            if char == quote:quote = None
            else:buf.append(char)
        elif char in ('"', "'"):quote = char
        elif char.isspace():
            if buf:result.append(''.join(buf));buf = []
        else:buf.append(char)
    if buf:result.append(''.join(buf))
    return result


def command(host,line,observer):
    text_ui=observer.ui.text
    line=line.strip()
    if not line:return True
    first,_,body=line.partition(' ')
    if first in ('quit','exit','结束','退出'):return False
    if first in ('help','帮助','?'):observer.line(text_ui('console.commands'))
    elif first in ('pause','暂停'):
        if CONSOLE is None:raise ValueError(text_ui('console.interactive_only'))
        observer.paused=True;observer.notice(text_ui('console.pause_pending'))
    elif first in ('resume','继续'):
        observer.paused=False;observer.notice(text_ui('console.resumed'))
    elif first in ('thoughts','思考'):
        mode=body.strip()
        if mode in ('on','展开'):observer.show_thinking='full'
        elif mode in ('off','收起'):observer.show_thinking='off'
        elif mode in ('brief','摘要'):observer.show_thinking='brief'
        elif mode:raise ValueError(text_ui('console.thought_usage'))
        elif observer.last_thinking:echo_line(observer.last_thinking)
        label={'full':'console.on','off':'console.off','brief':'console.brief'}[observer.show_thinking]
        observer.notice(text_ui('console.thought_mode',mode=text_ui(label)))
    elif first in ('add','加入','加'):
        parts=body.split()
        if not 1<=len(parts)<=2:raise ValueError(text_ui('console.add_usage'))
        if len(parts)==1:actor=host.add(parts[0])
        else:actor=host.add(parts[0],polity=parts[1])
        observer.line(text_ui('console.joined',name=host.roster[actor]['name']))
    elif first in ('say','公告','广播','宣告','announce'):
        text=_body(body)
        if not text.strip():raise ValueError(text_ui('console.empty_announcement'))
        host.announce(text);observer.line(text_ui('console.broadcast'))
    elif first in ('send','寄信','寄','写信','神秘信'):
        target,_,text=body.partition(' ')
        names=observer.names()
        resolve=getattr(host,'resolve_recipient',None)
        if callable(resolve):actor=resolve(target)
        else:actor=target if target in names else next((a for a,name in names.items() if name==target),None)
        diplomat=actor in getattr(host,'diplomat_clients',{})
        if not diplomat and actor not in host.actors():raise ValueError(text_ui('console.missing_country'))
        text=_body(text)
        if not text.strip():raise ValueError(text_ui('console.empty_letter'))
        result=host.send(actor,text)
        if diplomat:observer.line(text_ui('console.diplomat_letter_queued',target=names[actor],period=result))
        else:observer.line(text_ui('console.sent',target=target))
    elif first in ('board','国力'):observer.line(observer.board())
    elif first in ('map','地图'):
        parts=split_args(body)
        if len(parts)>2:raise ValueError(text_ui('console.map_usage'))
        actor=next((a for a,row in host.roster.items() if parts and parts[0] in (a,row['name'])),None)
        if actor is None:
            if len(parts)>1 or parts and Path(parts[0]).suffix.lower() not in ('.txt','.svg','.png'):raise ValueError(text_ui('console.map_usage'))
            state=observer.snapshot();obs=state.get('map')
            if obs is None:raise ValueError(text_ui('console.map_usage'))
            map_text=observer.ui.observer_map(state)
            path=Path(parts[0]) if parts else None
        else:
            if actor not in host.actors():raise ValueError(text_ui('console.map_usage'))
            obs=host.player(actor).observe();map_text=observer.ui.map_text(obs)
            path=Path(parts[1]) if len(parts)==2 else None
        if path is None:observer.line(map_text)
        else:
            if path.suffix.lower()=='.svg':content=observer.ui.map_svg(obs).encode('utf-8')
            elif path.suffix.lower()=='.png':
                content=observer.ui.map_image(obs)
                if content is None:raise ValueError(text_ui('map.empty'))
            elif path.suffix.lower()=='.txt':content=map_text.encode('utf-8')
            else:raise ValueError(text_ui('console.map_format'))
            path.parent.mkdir(parents=True,exist_ok=True);path.write_bytes(content)
            observer.line(text_ui('console.map_saved',path=path))
    elif first in ('rate','利率'):
        import math
        method=getattr(host,'set_rate',None)
        if not callable(method):raise ValueError(text_ui('console.unsupported',name='set_rate'))
        rate=None
        if body.strip():
            try:rate=float(body.strip().rstrip('%'))/100
            except ValueError:raise ValueError(text_ui('console.rate_usage')) from None
            if not math.isfinite(rate):raise ValueError(text_ui('console.rate_usage'))
        observer.line(text_ui('console.bank',**method(rate)))
    elif first in ('cheat','作弊','补助','打赏'):
        import re
        parts=body.split();resources={};cavalry=0
        keys={'金':'gold','粮':'food','木':'wood','矿':'ore','油':'oil','装':'equipment','补':'supply','骑':'cavalry'}
        if len(parts)<2:raise ValueError(text_ui('console.cheat_usage'))
        actor=next((a for a,row in host.roster.items() if parts[0] in (a,row['name'])),parts[0])
        for value in parts[1:]:
            match=re.fullmatch(r'(金|粮|木|矿|油|装|补|骑|gold|food|wood|ore|oil|equipment|supply|cavalry)=?(\d+)',value)
            if not match:raise ValueError(text_ui('console.cheat_usage'))
            key=keys.get(match[1],match[1]);amount=int(match[2])
            if key=='cavalry':cavalry+=amount
            else:resources['native:'+key]=resources.get('native:'+key,0)+amount
        method=getattr(host,'subsidize',None)
        if not callable(method):raise ValueError(text_ui('console.unsupported',name='subsidize'))
        result=method(actor,resources,cavalry)
        if isinstance(result,dict):
            actor=result.get('diplomat',actor)
        observer.line(text_ui('console.subsidy',actor=observer.names().get(actor,actor),details=json.dumps(observer.ui.console.value(result,observer.names()),ensure_ascii=False)))
    else:raise ValueError(text_ui('console.commands'))
    return True


def _multiline(line):
    return line.strip() in ('say','公告','广播','宣告','announce') or line.strip().startswith(('send ','寄信 ','寄 ','写信 ','神秘信 ')) and len(line.strip().split())==2


def _commands(host,observer):
    while CONSOLE is not None:
        try:line=CONSOLE.queue.get_nowait()
        except queue.Empty:return True
        # Console preserves multiline bodies; the first newline is a separator.
        line=line.replace('\n',' ',1) if '\n' in line and line.split('\n',1)[0].strip() in ('say','公告','广播','宣告','announce') else line
        if line.startswith(('send ','寄信 ','寄 ','写信 ','神秘信 ')) and '\n' in line:
            first,body=line.split('\n',1);line=first+' '+body
        try:
            if not command(host,line,observer):
                observer.notice(observer.ui.text('console.stop_pending'));return False
        except (ValueError,OSError) as exc:observer.notice('⚠ '+str(exc))
    return True


def _piped(host,text,observer):
    pending=[]
    for line in text.splitlines():
        if pending:
            if line.strip().upper()!='END':pending.append(line);continue
            header,*body=pending;line=header+' '+'\n'.join(body);pending=[]
        elif _multiline(line):pending=[line];continue
        try:
            if not command(host,line,observer):return False
        except (ValueError,OSError) as exc:observer.notice('⚠ '+str(exc))
    if pending:observer.notice(observer.ui.text('console.missing_end'))
    return True


def report_config(cfg,runtime=None):
    """配置体检：逐国说明用什么客户端、连到哪、缺什么。返回进程退出码。"""
    issues=dict((location,missing) for location,_,missing in model_issues(cfg))
    declared=(runtime.distribution.get('ClientFactories',{}) if runtime else {})
    print('配置体检')
    name=(runtime.distribution.get('Id') if runtime else None) or '（未声明）'
    version=(runtime.distribution.get('Version') if runtime else None) or ''
    print(f'  发行版：{name}{" " + str(version) if version else ""}  （入口 {cfg.get("mods","mods.toml")}）')
    if runtime and (features:=runtime.distribution.get('Features')):
        switches='、'.join(f"{key}={'开启' if enabled else '关闭'}" for key,enabled in features.items())
        print('  实验功能：'+switches)
    if runtime and (expansions:=runtime.distribution.get('DLC')):
        print('  DLC：'+ '、'.join(f'{key} {release}' for key,release in expansions.items()))
    print(f'  地图：{cfg.get("map_size","—")}×{cfg.get("map_size","—")}  种子：{cfg.get("seed","—")}')
    print(f'  存档：{cfg.get("save","mp_save.json")}  日志：{cfg.get("journal","mp_journal.md")}')
    nations=cfg.get('nations') or []
    for index,nation in enumerate(nations):
        if not isinstance(nation,dict):continue
        client=str(nation.get('client') or '').strip()
        name=nation.get('name') or nation.get('id') or f'#{index}'
        print(f'  · {name}（{nation.get("id","—")}）')
        print(f'      客户端：{client or "（未声明）"}')
        if client=='llm':
            missing=issues.get(f'config.nations[{index}]',[])
            endpoint='CodeBuddy MCP' if nation.get('provider')=='codebuddy' else nation.get('base_url') or '（缺）'
            model=nation.get('model') or '（缺）'
            print(f'      端点：{endpoint}    模型：{model}')
            print('      状态：' + ('缺 ' + '、'.join(missing) if missing else '就绪'))
            if monarch:=nation.get('monarch'):
                missing=issues.get(f'config.nations[{index}].monarch',[])
                target='CodeBuddy MCP' if monarch.get('provider')=='codebuddy' else monarch.get('base_url') or '（缺）'
                print(f'      君主：{target}    模型：{monarch.get("model") or "（缺）"}')
                print('      君主状态：' + ('缺 ' + '、'.join(missing) if missing else '就绪'))
        elif client=='rule':
            print('      状态：就绪（内置规则 AI，不需要密钥）')
        elif client and client in declared:
            print(f'      状态：就绪（发行版自带的 {client} 客户端，不需要密钥）')
        else:
            print(f'      状态：{client or "（未声明）"} 不是本发行版声明的客户端'
                  + (f'（可用：{"、".join(sorted(declared)) or "无"}）' if declared else ''))
    if issues:
        print('\n配置不完整，缺上面列出的字段。')
        try:
            require_model_fields(cfg,clients=declared)
        except ValueError as exc:
            print(str(exc))
        return 2
    try:
        if runtime is not None:
            if runtime.dlc_enabled('diplomats'):
                from mods.dlc.diplomats.config import require_nations
                require_nations(cfg)
            require_ready(PreparedConfig(runtime,cfg))
    except ValueError as exc:
        print('\n扩展功能配置未就绪：'+str(exc));return 2
    print('\n配置就绪。')
    return 0


def run(argv=None):
    global CONSOLE
    parser=argparse.ArgumentParser(description='战国统一玩家 API 客户端宿主')
    parser.add_argument('--config',default='mp_config.json');parser.add_argument('--save')
    parser.add_argument('--new',action='store_true');parser.add_argument('--turns',type=int)
    parser.add_argument('--language',help='UI language, e.g. zh-CN or en-US')
    parser.add_argument('--small-ctx',action='store_true');parser.add_argument('--ctx-window',type=int)
    parser.add_argument('--check-config',action='store_true',
                        help='体检配置：逐国核对模型接入是否齐全，打印结果后退出（不开局）')
    args=parser.parse_args(argv)
    overrides={}
    if args.language is not None:overrides['language']=args.language
    if args.small_ctx:overrides['ctx_window']=262144
    if args.ctx_window is not None:overrides['ctx_window']=args.ctx_window
    if args.save is not None:overrides['save']=args.save
    if args.turns is not None:overrides['max_turns']=args.turns
    ui=None
    raw_config={}
    journal_path=None
    try:
        raw_config = read_config(args.config)
        has_diplomats = isinstance(raw_config.get('dlc'), list) and 'diplomats' in raw_config['dlc']
        if has_diplomats:
            # A CLI segment can stop early without ending the configured game.
            overrides.pop('max_turns', None)
            raw_config.setdefault('max_turns', 200)
        prepared=GameHost.prepare(raw_config,overrides=overrides)
        cfg=prepared.data
        if args.check_config:
            return report_config(cfg,prepared.runtime)
        save_path=Path(cfg.get('save','mp_save.json'))
        journal_path=Path(cfg.get('journal','mp_journal.md'))
        ui=load_ui(cfg,runtime=prepared.runtime)
        # 模型接入的必填项在这里就查清楚：开局前报，别等第一次请求时抛 KeyError。
        require_model_fields(cfg,clients=prepared.runtime.distribution.get('ClientFactories',{}))
        # A finished save can still be inspected without an unused reviewer.
        # Check new games before construction; resumed games before any action.
        creating=args.new or not save_path.exists()
        if creating:require_ready(prepared)
        host,new=make_world(prepared,args.new,save_path)
        if not creating and not host.finished() and host.clock()<cfg.get('max_turns',200):require_ready(prepared)
    except (ValueError,OSError) as exc:
        row=exception_info(exc,raw_config)
        message=ui.text('console.start_failed',error=row['message']) if ui else f'配置 / 启动失败：{row["message"]}'
        print(message,file=sys.stderr)
        if journal_path is None:print(row['detail'],file=sys.stderr)
        else:write_fault(journal_path,f'{message}\n{row["detail"]}')
        return 2
    ui=host.ui
    ordered_turns=(getattr(host,'planning_workers',0)>1
                   and prepared.runtime.distribution['Id'] in ('native','experimental')
                   and not any(client.kind=='human' for client in host.clients.values()))
    try:observer=Observer(host,journal_path,resume=not new,ordered_turns=ordered_turns)
    except (ValueError,OSError) as exc:
        row=exception_info(exc,cfg)
        message=ui.text('console.start_failed',error=row['message'])
        print(message,file=sys.stderr)
        write_fault(journal_path,f'{message}\n{row["detail"]}')
        return 2
    if sys.stdin.isatty():
        from _thread import interrupt_main
        CONSOLE=Console(prompt=ui.text('console.prompt'),on_interrupt=interrupt_main,is_multiline_start=_multiline).start()
    # Piped commands are deterministic and available before the first cycle.
    # A non-tty stdin is a batch stream: read it to EOF instead of racing on
    # readiness (Windows pipes report zero available bytes before the writer).
    elif not sys.stdin.closed:
        piped=sys.stdin.read()
        if piped.strip() and not _piped(host,piped,observer):
            host.save(save_path);return 0
    observer.line(ui.text('console.new' if new else 'console.resume'))
    observer.line(ui.text('console.banner'))
    observer.line(ui.text('console.watch',save=save_path,journal=journal_path))
    observer.line(ui.text('console.commands'))
    observer.events()
    stop=cfg.get('max_turns',200)
    if has_diplomats and args.turns is not None:
        stop = min(stop, args.turns)
    try:
        finalize = getattr(host, 'finalize_diplomats', None)
        if finalize and finalize(emit=observer.model_output):
            host.save(save_path)
        observer.report_faults()
        while host.clock()<stop:
            finished=getattr(host,'finished',None)
            if callable(finished) and finished():break
            if not _commands(host,observer):break
            while observer.paused:
                if not _commands(host,observer):observer.stop_requested=True;break
                time.sleep(.1)
            if observer.stop_requested:break
            observer.show_overview()
            observer.parallel_panel=None
            host.cycle(on_result=observer.result,emit=observer.model_output,
                       head=observer.context_head,on_call=observer.on_call,on_model=observer.model_event,
                       **({'watch_diplomats':True} if has_diplomats else {}),
                       **({'on_actor_done':observer.end_ordered_actor,'on_action_progress':observer.parallel_progress}
                          if ordered_turns else {}))
            # A completed cycle is durable before any observer formatting runs.
            # Display failures must not roll back already settled world state.
            host.save(save_path)
            observer.report_faults()
            for actor in list(observer.pending):observer.flush(actor)
            observer.events(period=host.clock()-1);ending=observer.snapshot() if callable(getattr(host,'observer_snapshot',None)) else None
            if isinstance(ending,dict) and ending.get('map'):
                map_path=journal_path.with_suffix('.map.txt')
                map_path.write_text(ui.observer_map(ending),encoding='utf-8')
            if CONSOLE is not None:CONSOLE.clear_panel()
            if observer.stop_requested:break
            finished=getattr(host,'finished',None)
            if callable(finished) and finished():break
        host.save(save_path)
        if getattr(host,'victory_event',None) is not None:
            observer.line(ui.text('console.victory',event=json.dumps(host.victory_event,ensure_ascii=False)))
        observer.line(ui.text('console.finish',period=host.clock(),path=save_path))
        return 0
    except KeyboardInterrupt as exc:
        if CONSOLE is not None:CONSOLE.close();CONSOLE=None
        observer.report_faults()
        row={**exception_info(exc,cfg),'period':host.clock(),'action':'手动中断'}
        write_fault(journal_path,format_fault(ui,row,{}))
        observer.line(ui.text('console.interrupt'));return 130
    except Exception as exc:
        observer.report_faults()
        row=exception_info(exc,cfg)
        write_fault(journal_path,ui.text('console.failure_detail',kind=row['type'],error=row['message'],
                                         period=host.clock(),detail=row['detail']))
        observer.line(ui.text('console.failure',kind=row['type'],error=row['message'],
                              period=host.clock(),path=save_path))
        if CONSOLE is None:return 1
        # 失败后不退出：留在控制台，面板与命令照旧可用（board / thoughts / quit），
        # 否则 tmux 里只剩一行字，日志和现场全被带走。
        observer.line(ui.text('console.failure_hold'))
        try:
            while _commands(host,observer):
                time.sleep(.2)
        except KeyboardInterrupt:
            pass
        return 1
    finally:
        if CONSOLE is not None:CONSOLE.close();CONSOLE=None


if __name__=='__main__':raise SystemExit(run())
