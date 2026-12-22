"""Offline transport-to-view checks: no API keys, network or real games."""
import json
from pathlib import Path
import tempfile
import unittest

from clients import provider
from host import GameHost
from ui.desktop import Controller
from tests.sdk_fakes import fake_endpoint
from tests.test_llm_provider import _FakeResp
from tests.test_llm_provider_anthropic import _Transport, _cfg, _msg_start, _thinking_block, _text_block, _stop
from tests.test_orchestration import POLICY, QIN, cfg as orchestration_config, reply
from tests.test_player_clients import FakeBackend, call


class TestLiveDialogue(unittest.TestCase):
    def test_observer_switches_between_minister_and_monarch_during_consultation(self):
        host=GameHost.new(orchestration_config());rows=[]

        class StreamingBackend(FakeBackend):
            def chat_turn(self,messages,tools,cfg,on_retry=None,on_delta=None):
                response,stats=super().chat_turn(messages,tools,cfg,on_retry)
                if response.get('reasoning_content'):on_delta('thinking',response['reasoning_content'])
                return response,stats

        client=host.clients[QIN]
        client._backend=StreamingBackend([
            reply(call('ask','ask_monarch',reason='请确认本国发展路线'),reasoning='首辅准备请示'),
            reply(call('end','end_turn',summary='按国策完成本回合')),
        ])
        client.monarch._backend=StreamingBackend([
            reply(call('query','query',panel='army'),reasoning='君主先查军力'),
            reply(call('policy','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行')),
        ])
        with tempfile.TemporaryDirectory() as d:
            def output(row):
                rows.append(row)
                if row['type']=='timeline' and row['stage']=='action':
                    control.commands.put({'command':'playback_ack','generation':row['generation'],'sequence':row['sequence']})
            control=Controller(host,Path(d)/'session.json',output,playback=True)
            control.advance()

        activity=[' '.join((r.get('model_identity',''),r['text'])) for r in rows if r['type']=='activity' and r['actor']==QIN]
        first=next(i for i,text in enumerate(activity) if '[首辅] minister-a · OpenAI Chat Completions' in text)
        consult=next(i for i,text in enumerate(activity) if '[君主] monarch-b · Anthropic Messages' in text)
        self.assertLess(first,consult)
        self.assertTrue(any('第 2/20' in text for text in activity[consult:]))
        self.assertTrue(any('[首辅] minister-a' in text for text in activity[consult+1:]))
        self.assertTrue(any(r['type']=='stream' and r.get('event')=='complete' and r.get('thinking')=='君主先查军力' for r in rows))
        beats=[b for r in rows if r['type']=='timeline' and r['stage']=='action' for b in r['beats']]
        self.assertTrue(any(b['phase']=='plan' and b['text'].startswith('[君主]') for b in beats))
        self.assertTrue(any(b['phase']=='turn-end' and b['text'].startswith('[首辅]') for b in beats))

    def test_openai_deltas_arrive_before_stream_exhaustion_and_exclude_tools(self):
        seen=[]
        def lines():
            def data(chunk):
                return 'data: '+json.dumps(chunk,ensure_ascii=False)
            yield data({'choices':[{'delta':{'reasoning_content':'先看粮仓。'}}]}); yield ''
            self.assertEqual(seen[-1],('thinking','先看粮仓。'))
            yield data({'choices':[{'delta':{'content':'诸位，'}}]}); yield ''
            self.assertEqual(seen[-1],('body','诸位，'))
            tool={'index':0,'id':'a','type':'function','function':{'name':'build','arguments':'{"x":2}'}}
            yield data({'choices':[{'delta':{'tool_calls':[tool]}}]}); yield ''
            yield data({'choices':[{'delta':{'content':'先修粮道。'}}]}); yield ''
            yield 'data: [DONE]'; yield ''
        with fake_endpoint(lambda *a,**k:_FakeResp(lines=lines())):
            backend=provider.OpenAICompat({'base_url':'http://offline','api_key':'unused'})
            msg,_=backend.chat_turn([],[],{'base_url':'http://offline','api_key':'unused','model':'offline','api_retries':1},on_delta=lambda *args:seen.append(args))
        self.assertEqual(seen,[('reset',''),('thinking','先看粮仓。'),('body','诸位，'),('body','先修粮道。')])
        self.assertEqual(msg['content'],'诸位，先修粮道。')
        self.assertEqual(msg['tool_calls'][0]['function']['arguments'],'{"x":2}')

    def test_retry_resets_the_aborted_attempt(self):
        seen=[];attempts=[]
        backend=provider.OpenAICompat({'base_url':'http://offline','api_key':'unused'})
        def once(*args,on_delta=None):
            attempts.append(1)
            provider._stream_notify(on_delta,'body','残片' if len(attempts)==1 else '最终正文')
            if len(attempts)==1:raise TimeoutError('offline interruption')
            return {'content':'最终正文'},{}
        backend._stream_once=once
        backend.chat_turn([],[],{'api_retries':2,'api_retry_wait':0},on_delta=lambda *args:seen.append(args))
        self.assertEqual(seen,[('reset',''),('body','残片'),('reset',''),('body','最终正文')])

    def test_anthropic_text_and_thought_exclude_signature_and_tool_input(self):
        seen=[]
        events=[_msg_start(),*_thinking_block(0,'实际思考','SECRET-SIGNATURE'),*_text_block(1,'实际发言'),*_stop('end_turn')]
        with _Transport(events):
            msg,_=provider.AnthropicCompat(_cfg()).chat_turn([],None,_cfg(),on_delta=lambda *args:seen.append(args))
        self.assertEqual(''.join(t for k,t in seen if k=='thinking'),msg['reasoning_content'])
        self.assertEqual(''.join(t for k,t in seen if k=='body'),msg['content'])
        self.assertNotIn('SECRET-SIGNATURE',str(seen))

    def test_display_callback_failure_does_not_break_the_request(self):
        def broken(*args):raise RuntimeError('display only')
        with _Transport([_msg_start(),*_text_block(0,'完整正文'),*_stop('end_turn')]):
            msg,_=provider.AnthropicCompat(_cfg()).chat_turn([],None,_cfg(),on_delta=broken)
        self.assertEqual(msg['content'],'完整正文')

    def test_session_controller_streams_real_model_text_once_and_summary_separately(self):
        cfg={'mods':'mods.toml','map_size':12,'seed':3,
             'nations':[{'id':'scenario:qin','name':'秦','client':'llm','model':'DeepSeek-Offline'}]}
        host=GameHost.new(cfg);rows=[]
        class Backend:
            def chat_turn(self,messages,tools,cfg,on_retry=None,on_delta=None):
                on_delta('reset','');on_delta('thinking','先核实');on_delta('thinking','库存。')
                on_delta('body','本期休整。')
                # Deltas must already have been sent while chat_turn is running.
                self_check=[r for r in rows if r['type']=='stream' and r.get('event')=='delta']
                if not self_check:raise AssertionError('buffered until whole response')
                return {'content':'本期休整。','reasoning_content':'先核实库存。','tool_calls':[
                    {'id':'plan','type':'function','function':{'name':'plan','arguments':json.dumps({'text':'本期核实粮食库存并休整，下期继续核对补给。'})}},
                    {'id':'end','type':'function','function':{'name':'end_turn','arguments':json.dumps({'summary':'完成休整。'})}}]}, {'out_tokens':12,'wall':.1}
        host.clients['scenario:qin']._backend=Backend()
        with tempfile.TemporaryDirectory() as d:
            def output(row):
                rows.append(row)
                if row['type']=='timeline' and row['stage']=='action':
                    control.commands.put({'command':'playback_ack','generation':row['generation'],'sequence':row['sequence']})
            control=Controller(host,Path(d)/'session.json',output,playback=True)
            control.advance()
        streams=[r for r in rows if r['type']=='stream']
        self.assertEqual(sum(r.get('event')=='complete' for r in streams),1)
        self.assertFalse(any(r.get('event')=='message' for r in streams))
        complete=next(r for r in streams if r.get('event')=='complete')
        self.assertEqual(complete['thinking'],'先核实库存。')
        self.assertEqual(complete['body'],'本期休整。')
        self.assertEqual(next(r['text'] for r in streams if r.get('event')=='summary'),'完成休整。')
        self.assertEqual(rows[-2]['frame']['clients'][0]['model'],'DeepSeek-Offline')
        self.assertEqual(host.clock(),1)
        beats=[b for r in rows if r['type']=='timeline' for b in r['beats']]
        self.assertTrue(all(b['client_kind']=='llm' and b['playback_scope']=='actor'
                            for r in rows if r['type']=='timeline' and r['stage']=='action' for b in r['beats']))
        self.assertTrue(all(b['playback_scope']=='settlement'
                            for r in rows if r['type']=='timeline' and r['stage']=='settlement' for b in r['beats']))
        self.assertTrue(any(b['actor']=='scenario:qin' and b['phase']=='production' and 'ledger' in b for b in beats))
