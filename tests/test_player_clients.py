"""Client/host behavior over synthetic worlds and disposable session files."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests import test_world_domains as fixtures
from clients.llm import LLMClient,LLMState,assert_paired
from clients.provider import NO_OUTPUT_LIMIT,_retry_stream
from clients.tool_io import tool_arguments
from ruleai.v11plus import RuleClient,RuleState
from ruleai.v13 import RuleClient as V13Client, RuleState as V13State
from ruleai.v14 import RuleClient as V14Client
from ruleai.v11plus.ledger import Ledger
from host import GameHost,SaveFormatError,ROOT
import ruleai as rule_ai
Q,C=fixtures.Q,fixtures.C


def call(ident,name,**arguments):
    return {'id':ident,'type':'function','function':{'name':name,'arguments':json.dumps(arguments,ensure_ascii=False)}}


class FakeBackend:
    def __init__(self,responses=None):
        self.responses=list(responses or []);self.requests=[];self.tool_tables=[];self.compressions=[]
    def chat_turn(self,messages,tools,cfg,on_retry=None):
        self.requests.append(deepcopy(messages));self.tool_tables.append(deepcopy(tools))
        if self.responses:message=self.responses.pop(0)
        else:message={'content':'本期发展','reasoning_content':'按可见事实决定','reasoning_signature':{'model':'fake','signature':'signed'},
                      'tool_calls':[call('plan','plan',text='发展经济'),call('end','end_turn',summary='本期已经完成经营')]}
        return message,{'hit':10,'miss':2}
    def complete_text(self,messages,cfg,tools=None,max_tokens=None,**kwargs):
        self.compressions.append((deepcopy(messages),deepcopy(tools),max_tokens))
        self.compression_config = dict(cfg)
        return '持续发展经济，记住已生效条约与待办事项。',{'hit':8,'miss':1}


class TestPlayerClients(unittest.TestCase):
    def world(self):
        t=fixtures.TestWorldDomains();w=t.world();t.site(w,'scenario:qc',Q,1,1)
        return w
    def cfg(self):return {'map_size':12,'seed':73,'nations':[{'name':'秦','id':Q},{'name':'楚','id':C}]}

    def test_archive_placeholder_is_removed_before_the_next_call_and_save(self):
        world=self.world();player=world.runtime.player(world,Q)
        marker='（思考过程已整合至历史归档，具体细节以规则/面板为准。）'
        genuine='本期按回执确认库存，再结束行动。'
        backend=FakeBackend([
            {'content':'','reasoning_content':marker+'\n','tool_calls':[call('policy','plan',text='发展经济')]},
            {'content':'','reasoning_content':genuine,'tool_calls':[call('end','end_turn',summary='本期已经完成经营')]},
        ])
        client=LLMClient({},backend=backend)
        receipts=client.play(player)
        self.assertTrue(all(r['ok'] for r in receipts))
        self.assertNotIn(marker,str(backend.requests[-1]))
        messages=client.state.replay[-1]['messages']
        self.assertNotIn(marker,str(messages))
        self.assertIn(genuine,str(messages))
        assert_paired(messages)

    def test_thought_archive_preserves_both_failed_stream_and_success_after_replay_is_pruned(self):
        class StreamBackend:
            def __init__(self):
                self.calls=0

            def chat_turn(self,messages,tools,cfg,**kwargs):
                return _retry_stream(self.respond,messages,tools,cfg,**kwargs)

            def respond(self,messages,tools,cfg,on_delta):
                self.calls+=1
                if self.calls==1:
                    on_delta('thinking','断线前已收到的推理')
                    raise TimeoutError('synthetic failure')
                on_delta('thinking','完成请求的推理')
                return {'content':'','reasoning_content':'完成请求的推理',
                        'tool_calls':[call('plan','plan',text='生产优先'),
                                      call('end','end_turn',summary='本期已经完成')]},{}

        world=self.world()
        client=LLMClient({'api_retries':2,'api_retry_wait':0},backend=StreamBackend())
        self.assertTrue(all(r['ok'] for r in client.play(world.runtime.player(world,Q))))
        client.state.replay.clear()
        saved=LLMState.from_save(json.loads(json.dumps(client.state.to_save())))
        self.assertEqual([(r['text'],r['interrupted']) for r in saved.thoughts],
                         [('断线前已收到的推理',True),('完成请求的推理',False)])

    def test_registry_has_only_active_version_and_rejects_all_retired_names(self):
        self.assertEqual(rule_ai.versions(),('v14','v13','v11plus'));self.assertEqual(rule_ai.resolve()[0],'v13')
        for version in ('ai','v4','v5','v6','v7','v8','v9','v10','v11','v12'):
            with self.assertRaises(ValueError):rule_ai.resolve(version)
        self.assertIsInstance(rule_ai.create(),V13Client)
        self.assertIsInstance(rule_ai.create('v13'),V13Client)
        self.assertIsInstance(rule_ai.create('v14'),V14Client)
        self.assertIsInstance(rule_ai.create('v11plus'),RuleClient)

    def test_llm_and_rule_ledger_have_identical_actions_receipts_and_game_effects(self):
        w=self.world();other=w.runtime.world_class()();w.runtime.load_mod_state(other,w.runtime.save_mod_state(w))
        commands=[('plan',{'text':'发展经济'}),('build',{'site':'scenario:qc','kind':'native:farm'}),('end_turn',{'summary':'本期已经完成经营'})]
        backend=FakeBackend([{'content':'','tool_calls':[call(str(i),name,**args) for i,(name,args) in enumerate(commands)]}])
        llm=LLMClient({},backend=backend);left=llm.play(w.runtime.player(w,Q))
        ledger=Ledger(other.runtime.player(other,Q))
        for name,args in commands:self.assertTrue(ledger.do(name,**args))
        # steps 是模型客户端的调用进度（clients/llm.py 上报），不是游戏效果：
        # 规则客户端没有这个字段，比对回执时按传输层元数据剔除。
        plain=lambda rows:[{k:v for k,v in row.items() if k!='steps'} for row in rows]
        self.assertEqual(plain(left),plain(ledger.acts))
        self.assertEqual(w.runtime.save_mod_state(w),other.runtime.save_mod_state(other))
        self.assertFalse(hasattr(w,'turn_memory'))

    def test_full_replay_is_preserved_and_provider_private_signature_survives_reload(self):
        w=self.world();backend=FakeBackend();client=LLMClient({'ctx_full_turns':8},backend=backend)
        client.play(w.runtime.player(w,Q));record=deepcopy(client.state.replay[0]['messages'])
        w.resolve_turn();w.phase='行动';client.play(w.runtime.player(w,Q))
        requested=backend.requests[1]
        first_state=next(i for i,m in enumerate(requested) if m==record[0])
        self.assertEqual(requested[first_state:first_state+len(record)],record)
        assert_paired(record)
        state=LLMState.from_save(json.loads(json.dumps(client.state.to_save())))
        self.assertEqual(state.replay,client.state.replay)
        self.assertEqual(state.replay[0]['messages'][1]['reasoning_signature']['signature'],'signed')

    def test_trimmed_tool_and_archive_keep_the_same_prefix_on_next_turn(self):
        from clients import context
        w=self.world();backend=FakeBackend([{'tool_calls':[call('q','query',panel='overview')]}])
        client=LLMClient({'ctx_full_turns':8,'ctx_trim_tool_chars':120},backend=backend)
        client.state.long_memory='早前盟约只在归档中出现一次'
        raw='完整工具回执'*80
        with patch.object(client.ui,'receipt',return_value=raw):
            client.play(w.runtime.player(w,Q))
            record=client.state.replay[0]
            w.resolve_turn();w.phase='行动';client.play(w.runtime.player(w,Q))
        previous=backend.requests[1]
        current=backend.requests[2]
        self.assertEqual(current[:len(previous)],previous)
        self.assertNotIn('早前盟约',record['messages'][0]['content'])
        self.assertEqual(sum((m.get('content') or '').count('早前盟约') for m in current),1)
        raw_result=next(m for m in record['messages'] if m.get('tool_call_id')=='q')
        live_result=next(m for m in previous if m.get('tool_call_id')=='q')
        self.assertEqual(raw_result['content'],raw)
        self.assertEqual(live_result['content'],context.trim_tool_content(raw,'query',120))
        shrunk=context.shrink_records([record],newest_turn=record['turn'],tool_trim=120)[0]
        self.assertEqual(context.record_tokens(shrunk),context.messages_tokens(shrunk['messages']))
        self.assertLess(context.record_tokens(shrunk),context.record_tokens(record))

    def test_every_tool_in_a_batch_gets_a_reply_even_after_end_turn(self):
        w=self.world();backend=FakeBackend([{'content':'','tool_calls':[call('a','plan',text='发展'),call('b','end_turn',summary='本期已经完成'),call('c','economy',action='buy',resource='native:wood',quantity=1)]}])
        client=LLMClient({},backend=backend);receipts=client.play(w.runtime.player(w,Q))
        self.assertFalse(receipts[-1]['ok']);self.assertEqual(receipts[-1]['code'],'unavailable_action')
        assert_paired(client.state.replay[0]['messages'])
        self.assertEqual(sum(m['role']=='tool' for m in client.state.replay[0]['messages']),3)

    def test_bad_arguments_retry_body_and_expired_plan_need_real_end_turn(self):
        w=self.world();bad=call('bad','economy');bad['function']['arguments']='not json'
        backend=FakeBackend([{'content':'正文不能代替结束','tool_calls':[bad]},
                             {'content':'','tool_calls':[call('end','end_turn',summary='尚未写国策')]},
                             {'content':'','tool_calls':[call('p','plan',text='更新国策'),call('e','end_turn',summary='本期已经完成经营')]}])
        client=LLMClient({},backend=backend);receipts=client.play(w.runtime.player(w,Q))
        self.assertEqual(receipts[0]['code'],'invalid_arguments');self.assertFalse(receipts[1]['ok']);self.assertTrue(receipts[-1]['ok'])
        self.assertEqual(len(backend.requests),3)

    def test_truncated_tool_arguments_report_the_output_limit(self):
        w=self.world();player=w.runtime.player(w,Q)
        truncated=call('p','plan',text='国策')
        truncated['function']['arguments']='{"text":"国策写到一半'
        class LengthOnce(FakeBackend):
            def __init__(self,responses):
                super().__init__(responses);self.calls=0
            def chat_turn(self,messages,tools,cfg,on_retry=None):
                message,stats=super().chat_turn(messages,tools,cfg,on_retry=on_retry)
                self.calls+=1
                if self.calls==1:stats={**stats,'stop_reason':'length','out_tokens':16384}
                return message,stats
        backend=LengthOnce([{'tool_calls':[truncated]},
            {'tool_calls':[call('p2','plan',text='精简后的国策'),
                           call('e','end_turn',summary='本期已按国策完成经营')]}])
        client=LLMClient({},backend=backend)
        receipts=client.play(player)
        self.assertEqual(receipts[0]['code'],'invalid_arguments')
        self.assertIn('输出上限',receipts[0]['message']);self.assertIn('截断',receipts[0]['message'])
        self.assertTrue(receipts[-1]['ok'])
        retry=next(m['content'] for m in backend.requests[1] if m.get('tool_call_id')=='p')
        self.assertIn('输出上限',retry)

    def test_truncated_text_only_reply_asks_to_shorten_before_continuing(self):
        w=self.world();player=w.runtime.player(w,Q)
        class LengthOnce(FakeBackend):
            def __init__(self,responses):
                super().__init__(responses);self.calls=0
            def chat_turn(self,messages,tools,cfg,on_retry=None):
                message,stats=super().chat_turn(messages,tools,cfg,on_retry=on_retry)
                self.calls+=1
                if self.calls==1:stats={**stats,'stop_reason':'length','out_tokens':16384}
                return message,stats
        backend=LengthOnce([{'content':'长篇正文写到一半','tool_calls':[]},
            {'tool_calls':[call('p','plan',text='精简后的国策'),
                           call('e','end_turn',summary='本期已按国策完成经营')]}])
        client=LLMClient({},backend=backend)
        receipts=client.play(player)
        self.assertTrue(receipts[-1]['ok'])
        note=backend.requests[1][-1]
        self.assertEqual(note['role'],'user')
        self.assertIn('输出上限',note['content']);self.assertIn('精简',note['content'])

    def test_tool_wrappers_and_duplicate_fields_at_the_action_boundary(self):
        world = self.world()
        player = world.runtime.player(world, Q)
        fenced = chr(96) * 3
        policy = call('p','plan')
        policy['function']['arguments'] = fenced+'json\n{"text":"保留正文里的 ,}",}\n'+fenced
        duplicate = call('bad','economy')
        duplicate['function']['arguments'] = '{"action":"buy","resource":"native:wood","quantity":1,"quantity":2}'
        truncated = call('short','economy')
        truncated['function']['arguments'] = '{"action":"buy","resource":"native:wood","quantity":1'
        backend = FakeBackend([{'tool_calls':[policy,duplicate,truncated,call('e','end_turn',summary='本期行动已经完成')]}])
        client = LLMClient({}, backend=backend)
        receipts = client.play(player)
        self.assertEqual([r['ok'] for r in receipts],[True,False,False,True])
        self.assertIn('重复',receipts[1]['message'])
        self.assertIn('不是完整 JSON',receipts[2]['message'])
        self.assertEqual(player.query('government')['plan']['text'],'保留正文里的 ,}')
        replay = client.state.replay[-1]['messages']
        assert_paired(replay)
        self.assertEqual(replay[1]['tool_calls'][0]['function']['arguments'],policy['function']['arguments'])
        repaired = tool_arguments('{"x":4,"y</arg_value:6124c78e><arg_key:6124c78e>y":"7"}')
        self.assertEqual(repaired,{'x':4,'y':'7'})
        for bad in ('null','[]','{"amount":NaN}','{"amount":1e999}',
                    '{"x":4,"y</arg_value:aa><arg_key:bb>x":7}'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                tool_arguments(bad)

    def test_recursive_compression_keeps_request_prefix_and_client_only_state(self):
        w=self.world();backend=FakeBackend()
        client=LLMClient({'ctx_full_turns':1,'ctx_compact':'llm','thinking':'enabled','reasoning_effort':'low'},backend=backend)
        client.state.long_memory='已有长期盟约'
        for _ in range(6):client.play(w.runtime.player(w,Q));w.resolve_turn();w.phase='行动'
        self.assertTrue(backend.compressions)
        compression,tools,cap=backend.compressions[0]
        self.assertIs(cap,NO_OUTPUT_LIMIT,"压缩输出不设上限（2026-11-19 取消压缩文本上限）")
        prefix=compression[:-1]
        self.assertEqual(prefix,backend.requests[5])
        self.assertIn('已有长期盟约',compression[-1]['content'])
        self.assertEqual(tools,backend.tool_tables[5])
        self.assertTrue(backend.compression_config['_context_compaction'])
        self.assertEqual(backend.compression_config['thinking'],'enabled')
        self.assertEqual(backend.compression_config['reasoning_effort'],'low')
        self.assertEqual(client.state.long_memory,'持续发展经济，记住已生效条约与待办事项。')
        self.assertFalse(hasattr(w,'long_memory'));self.assertEqual(len(client.state.blocks),1)
        self.assertEqual(len(client.state.history),6)
        self.assertGreater(len(client.state.history),len(client.state.replay))

    def test_failed_compression_uses_turn_summaries_after_bounded_retries(self):
        for failure in ('empty','short','truncated','tool_calls','provider'):
            with self.subTest(failure=failure):
                w=self.world();backend=FakeBackend();client=LLMClient({'ctx_full_turns':1,'ctx_compact':'llm'},backend=backend)
                client.state.long_memory='原有盟约'
                def complete(messages,cfg,tools=None,max_tokens=None):
                    if failure=='provider':raise RuntimeError('provider failed')
                    if failure in ('truncated','tool_calls'):
                        stop='length' if failure=='truncated' else 'tool_calls'
                        return '这段输出虽超过二十字但还未正常结束，不能作为新的长期记忆。',{'hit':8,'miss':1,'stop_reason':stop}
                    return '   ' if failure=='empty' else '不足二十字',{'hit':8,'miss':1}
                notices=[]
                with patch.object(backend,'complete_text',side_effect=complete) as mocked:
                    for _ in range(6):client.play(w.runtime.player(w,Q),emit=notices.append);w.resolve_turn();w.phase='行动'
                self.assertEqual(mocked.call_count,1 if failure in ('provider','tool_calls') else 10)
                self.assertEqual(mocked.call_args.kwargs['tools'],backend.tool_tables[5])
                self.assertEqual(client.state.long_memory,'原有盟约')
                self.assertEqual(len(client.state.replay),1);self.assertEqual(len(client.state.history),6)
                block=client.state.blocks[0]
                self.assertEqual((block['from'],block['to']),(0,4))
                self.assertEqual(block['text'],'\n'.join(f'第{row["turn"]}期：{row["text"]}' for row in client.state.summaries[:5]))
                self.assertTrue(any('记忆压缩失败' in text for text in notices))
                recorded=0 if failure=='provider' else mocked.call_count
                self.assertEqual(client.state.usage,{'hit':60+8*recorded,'miss':12+recorded})
                self.assertEqual(LLMState.from_save(client.state.to_save()).to_save(),client.state.to_save())
                client.play(w.runtime.player(w,Q))
                prompt=backend.requests[-1]
                context='\n'.join(m.get('content') or '' for m in prompt)
                self.assertIn('原有盟约',context);self.assertIn(block['text'],context)

    def test_compression_retries_empty_results_and_stops_at_first_valid_summary(self):
        w=self.world();backend=FakeBackend();client=LLMClient({'ctx_full_turns':1,'ctx_compact':'llm'},backend=backend)
        summary='持续发展经济，记住已生效条约与待办事项。'
        notices=[]
        with patch.object(backend,'complete_text',side_effect=[('',{'hit':8,'miss':1}),('  ',{'hit':8,'miss':1}),(summary,{'hit':8,'miss':1})]) as mocked:
            for _ in range(6):client.play(w.runtime.player(w,Q),emit=notices.append);w.resolve_turn();w.phase='行动'
        self.assertEqual(mocked.call_count,3)
        self.assertTrue(all(call.kwargs['tools']==backend.tool_tables[5] for call in mocked.call_args_list))
        self.assertEqual(mocked.call_args_list[0],mocked.call_args_list[2])
        self.assertEqual(client.state.long_memory,summary);self.assertEqual(client.state.blocks[0]['text'],summary)
        self.assertEqual(client.state.usage,{'hit':84,'miss':15})
        self.assertEqual([text for text in notices if '正在压缩记忆' in text],
                         [f'🧠 {Q} 正在压缩记忆，第 {n}/10 次尝试' for n in range(1,4)])
        self.assertFalse(any('记忆压缩失败' in text for text in notices))

    def test_compression_retries_truncated_summary_before_replacing_long_memory(self):
        w=self.world();backend=FakeBackend();client=LLMClient({'ctx_full_turns':1,'ctx_compact':'llm'},backend=backend)
        client.state.long_memory='原有盟约与长期规划'
        summary='完整摘要：持续发展经济，保留已生效条约与长期规划。'
        with patch.object(backend,'complete_text',side_effect=[
            ('超过二十字但被截断的摘要不能覆盖原记忆，后面还未写完',{'stop_reason':'max_tokens'}),
            (summary,{'stop_reason':'stop'})]) as mocked:
            for _ in range(6):client.play(w.runtime.player(w,Q));w.resolve_turn();w.phase='行动'
        self.assertEqual(mocked.call_count,2)
        self.assertEqual(client.state.long_memory,summary)
        self.assertEqual(client.state.blocks[-1]['text'],summary)

    def test_rule_runs_and_persists_target_state_without_global_cross_game_memory(self):
        cfg={'map_size':12,'seed':73,'nations':[{'name':'秦','id':Q}]};host=GameHost.new(cfg)
        for _ in range(7):host.cycle()
        self.assertTrue(host.audit)
        self.assertEqual(V13State.from_save(host.clients[Q].state.to_save()).targets,host.clients[Q].state.targets)
        fresh=GameHost.new(cfg);self.assertEqual(fresh.clients[Q].state.targets,{})
        # Military timing depends on actual market and production conditions.
        self.assertTrue(any(row['receipt'].get('action')=='plan' for row in host.audit))

    def test_rules_and_llm_import_only_api_and_client_dependencies(self):
        import ast
        for base in (ROOT/'ruleai/v11plus',ROOT/'ruleai/v13',ROOT/'ruleai/v14',ROOT/'clients'):
            for path in base.glob('*.py'):
                tree=ast.parse(path.read_text(encoding='utf-8'))
                for node in ast.walk(tree):
                    names=[a.name for a in node.names] if isinstance(node,ast.Import) else [node.module or ''] if isinstance(node,ast.ImportFrom) else []
                    self.assertFalse(any(name=='mp' or name=='game' or name.startswith('mods.') for name in names),path)
        for path in (ROOT/'engine').glob('*.py'):
            text=path.read_text(encoding='utf-8')
            self.assertNotIn('from ruleai',text);self.assertNotIn('from clients',text)
            self.assertNotIn('from ui',text);self.assertNotIn('import ui',text)

    def test_ui_mod_does_not_import_client_code(self):
        for path in (ROOT/'mods/ui').glob('*.py'):
            text=path.read_text(encoding='utf-8')
            self.assertNotIn('from clients',text);self.assertNotIn('import clients',text)


class TestSessionHost(unittest.TestCase):
    def cfg(self):return {'map_size':12,'seed':73,'nations':[{'name':'秦','id':Q},{'name':'楚','id':C}]}

    def test_whole_cycle_save_reload_and_client_targets_continue_identically(self):
        cfg=self.cfg();h=GameHost.new(cfg)
        for _ in range(5):h.cycle()
        with TemporaryDirectory() as d:
            path=Path(d)/'session.json';h.save(path);loaded=GameHost.load(path,cfg)
            self.assertEqual(h.to_save(),loaded.to_save())
            for _ in range(3):h.cycle();loaded.cycle();self.assertEqual(h.to_save(),loaded.to_save())

    def test_single_monarch_gets_policy_outline_and_may_publish_short_text(self):
        for edition in ('mods.toml', 'mods.experimental.toml'):
            with self.subTest(edition=edition):
                cfg = {**self.cfg(), 'mods': edition}
                cfg['nations'][0]['client'] = 'llm'
                if edition == 'mods.experimental.toml':
                    cfg['experimental_features'] = {'council': False, 'scripts': False, 'combat_research': False}
                host = GameHost.new(cfg)
                client = host.clients[Q]
                plan = next(row['function'] for row in client._schemas(host.player(Q)) if row['function']['name'] == 'plan')
                self.assertEqual(plan['parameters']['required'], ['text'])
                client._backend = FakeBackend([{'tool_calls': [
                    call('plan', 'plan', text='发展'),
                    call('trade', 'economy', action='buy', resource='wood', quantity=1),
                    call('end', 'end_turn', summary='完成本期经营与备料'),
                ]}])
                receipts = [row for row in host.cycle() if row['actor'] == Q]
                self.assertEqual([row['ok'] for row in receipts], [True, True, True])
                prompt = client._backend.requests[0][0]['content']
                for subject in ('总路线', '经济写', '外交写', '军事写', '情报写', '十回合增长目标'):
                    self.assertIn(subject, prompt)
                self.assertEqual(host.player(Q).query('government')['plan']['text'], '发展')

    def test_hybrid_llm_rule_roundtrip_never_persists_api_keys(self):
        cfg=self.cfg();cfg['nations'][0].update(client='llm',api_key='synthetic-secret')
        h=GameHost.new(cfg);h.clients[Q]._backend=FakeBackend();h.cycle()
        self.assertNotIn('synthetic-secret',json.dumps(h.to_save()))
        with TemporaryDirectory() as d:
            path=Path(d)/'session.json';h.save(path);loaded=GameHost.load(path,cfg)
            loaded.clients[Q]._backend=FakeBackend();h.cycle();loaded.cycle()
            self.assertEqual(h.to_save(),loaded.to_save())

    def test_provider_failure_and_step_limit_leave_boundary_file_untouched(self):
        cfg=self.cfg();cfg['nations'][0].update(client='llm',api_key='synthetic-secret')
        for fault in (RuntimeError('provider unavailable'),'max_steps'):
            h=GameHost.new(cfg)
            with TemporaryDirectory() as d:
                path=Path(d)/'session.json';h.save(path);before=path.read_bytes()
                if fault=='max_steps':h.clients[Q]=LLMClient({'max_steps':1},backend=FakeBackend([{'content':'只回复正文'}]))
                else:
                    backend=FakeBackend();backend.chat_turn=lambda *a,**k:(_ for _ in ()).throw(fault)
                    h.clients[Q]._backend=backend
                with self.assertRaises(RuntimeError):h.cycle()
                self.assertEqual(path.read_bytes(),before)
                with self.assertRaises(SaveFormatError):h.save(path)

    def test_old_save_invalid_dependencies_retired_config_never_overwrite(self):
        cfg=self.cfg()
        with TemporaryDirectory() as d:
            path=Path(d)/'session.json';path.write_text('{"nations": ["秦"]}', encoding='utf-8');before=path.read_bytes()
            with self.assertRaises(SaveFormatError):GameHost.load(path,cfg)
            self.assertEqual(path.read_bytes(),before)
            h=GameHost.new(cfg);h.save(path);bad=json.loads(path.read_text(encoding='utf-8'));bad['dependencies']['api']=0
            path.write_text(json.dumps(bad), encoding='utf-8');before=path.read_bytes()
            with self.assertRaises(SaveFormatError):GameHost.load(path,cfg)
            self.assertEqual(path.read_bytes(),before)
        cfg['rule_ai']='v10'
        with self.assertRaises(ValueError):GameHost.new(cfg)

    def test_scheduled_appearance_after_load_matches_continuous_and_can_be_manual(self):
        cfg=self.cfg();cfg['nations'].append({'id':'scenario:huns','name':'林胡','polity':'huns','enable_turn':1,'start_cavalry':8,'start_gold':2000})
        h=GameHost.new(cfg);h.cycle()
        with TemporaryDirectory() as d:
            path=Path(d)/'session.json';h.save(path);loaded=GameHost.load(path,cfg)
            h.cycle();loaded.cycle();self.assertEqual(h.to_save(),loaded.to_save())
        self.assertIn('scenario:huns',h.world.nation_actors)
        self.assertEqual(h.roster['scenario:huns']['joined_at'],1)

    def test_failed_appearance_is_atomic_and_partial_player_actions_cannot_be_saved(self):
        cfg=self.cfg();cfg['nations'].append({'name':'林胡','polity':'huns','appearance':'manual','position':[8,6],'start_cavalry':-1})
        with self.assertRaises(ValueError):GameHost.prepare(cfg)
        cfg['nations'][-1]['start_cavalry']=1
        h=GameHost.new(cfg);before=h.to_save()
        # A runtime fault still rolls back a partially assembled arrival.
        h.cfg['nations'][-1]['start_cavalry']=-1
        with self.assertRaises(ValueError):h.add('林胡')
        self.assertEqual(h.to_save(),before)
        h.player(Q).submit('plan',{'text':'修改了当前回合'})
        with self.assertRaises(SaveFormatError):h.to_save()

    def test_real_cli_new_resume_and_observer_announcement_use_disposable_paths(self):
        with TemporaryDirectory() as d:
            p=Path(d);cfg=self.cfg();cfg.update(save=str(p/'session.json'),journal=str(p/'journal.md'))
            config=p/'config.json';config.write_text(json.dumps(cfg), encoding='utf-8')
            command=[sys.executable,str(ROOT/'mp_run.py'),'--config',str(config),'--turns']
            env={**os.environ,'PYTHONUTF8':'1','PYTHONIOENCODING':'utf-8'}
            first=subprocess.run(command+['2'],input='公告\n第一条\n第二条\nEND\n',text=True,encoding='utf-8',capture_output=True,cwd=ROOT,timeout=60,env=env)
            self.assertEqual(first.returncode,0,first.stderr);self.assertIn('终局',first.stdout)
            second=subprocess.run(command+['3'],input='',text=True,encoding='utf-8',capture_output=True,cwd=ROOT,timeout=60,env=env)
            self.assertEqual(second.returncode,0,second.stderr);self.assertIn('读档续局',second.stdout)
            saved=json.loads((p/'session.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['modules']['native:government']['period'],3)
            self.assertTrue(any(e['text']=='第一条\n第二条' for e in saved['modules']['native:intelligence']['events']))


if __name__=='__main__':unittest.main()
