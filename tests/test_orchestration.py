"""Opt-in monarch/minister turns over the real session and mock endpoints."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from clients import context as ctx
from clients.llm import assert_paired
from clients.provider import EndpointError, _openai_chat_body
from engine.config import ConfigError, require_ready
from engine.runtime import Runtime
from engine.session import SaveFormatError
from host import GameHost, ROOT
from mods.dlc import ORCHESTRATION, ORCHESTRATION_VERSION
from mp_run import Observer
from tests.test_player_clients import FakeBackend, call


QIN = 'scenario:qin'
CHU = 'scenario:chu'
ACTION_SNAPSHOT = '【本国近期行动与回执】'
POLICY = {'wake_conditions':'盟约破裂或金库不足三百时立即请示','direction':'先发展后择机', 'economy':'依据本国报告，先补电力与矿石',
          'gdp_growth_pct':15.5, 'diplomacy':'争取十回合边境缓冲',
          'military':'扩军前先锁定补给，保持当前防御兵力',
          'intelligence':'先核实对方是否集结，确认后再决定动员'}


def reply(*calls, content='', reasoning=''):
    return {'content':content,'reasoning_content':reasoning,'tool_calls':list(calls)}


def cfg(*, experimental=False):
    return {'mods':'mods.experimental.toml' if experimental else 'mods.toml','map_size':12,'seed':73,
            'ctx_window':120000,'dlc':[ORCHESTRATION],
            'nations':[{'id':QIN,'name':'秦','client':'llm','provider':'openai',
                        'model':'minister-a','base_url':'https://minister.example/v1','api_key':'local-test',
                        'monarch':{'provider':'anthropic','model':'monarch-b',
                                   'base_url':'https://monarch.example','api_key':'mock-key'}},
                       {'id':CHU,'name':'楚','client':'rule'}]}


class RecordingBackend(FakeBackend):
    def __init__(self,responses=None):
        super().__init__(responses)
        self.tools=[]

    def chat_turn(self,messages,tools,cfg,on_retry=None):
        self.tools.append({tool['function']['name']:tool['function'] for tool in tools})
        return super().chat_turn(messages,tools,cfg,on_retry=on_retry)


class TestOrchestration(unittest.TestCase):
    def setUp(self):
        self.minister=RecordingBackend()
        self.monarch=RecordingBackend()
        self.connections=[]

        def backend(settings):
            self.connections.append((settings['model'],settings.get('provider')))
            return self.monarch if settings['model']=='monarch-b' else self.minister

        self.addCleanup(patch.stopall)
        patch('clients.llm.make_backend',side_effect=backend).start()

    def test_minister_receives_game_rules_and_opening_guide_in_first_model_request(self):
        openings = {
            'zh-CN': ('回合制战略游戏', '只有君主有权制定和修订国策', '市政厅会亡国', '从下回合开始生产', '【开局指南】'),
            'en-US': ('turn-based strategy game', 'Only the monarch can issue or revise', 'no completed town hall', 'first produce next turn', 'OPENING GUIDE'),
        }
        for language, expected in openings.items():
            with self.subTest(language=language):
                options = cfg()
                options['language'] = language
                host = GameHost.new(options)
                self.minister.responses = [reply(call('ask','ask_monarch',reason='Request first policy')),
                                           reply(call('end','end_turn',summary='Ready to begin'))]
                self.monarch.responses = [reply(call('policy','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行'))]
                host.cycle()
                first_prompt = self.minister.requests[-2][0]['content']
                for phrase in (*expected,'query(panel=manual, doc=basics)','ask_monarch'):
                    self.assertIn(phrase,first_prompt)
                self.assertNotIn(expected[-1],self.monarch.requests[-1][0]['content'])

    def test_observer_shows_deliberation_receipts_and_switches_model_protocol(self):
        host=GameHost.new(cfg())
        self.minister.responses=[
            reply(call('buy','economy',action='buy',resource='wood',quantity=1),
                  call('ask','ask_monarch',reason='请确定本国路线')),
            reply(call('end','end_turn',summary='本期市场交易已经完成')),
            reply(call('ask2','ask_monarch',reason='本期请亲政')),
        ]
        self.monarch.responses=[
            reply(call('army','query',panel='army'),call('bad','query',panel='missing')),
            reply(call('plan','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行')),
            reply(call('direct','request_control',reason='本期主持建设')),
            reply(call('buy','economy',action='buy',resource='wood',quantity=2),
                  call('end','end_turn',summary='任内已实施采购')),
        ]

        class Panel:
            panel_on = True
            queue = Queue()
            def __init__(self):self.heads=[];self.notes=[];self.screen=[]
            def set_panel(self,*,head=None,note=None):
                if head:self.heads.append(head)
                if note:self.notes.append(note)
            def clear_panel(self):pass
            def write(self,text):self.screen.append(text)

        panel=Panel()
        with TemporaryDirectory() as directory,patch('mp_run.CONSOLE',panel):
            observer=Observer(host,Path(directory)/'journal.md')
            for _ in range(2):
                host.cycle(on_model=observer.model_event,on_call=observer.on_call,
                           on_result=observer.result,emit=observer.model_output)
            journal=observer.path.read_text(encoding='utf-8')
        self.assertIn('[首辅] 秦 · 模型 minister-a · 协议 OpenAI Chat Completions',panel.heads[0])
        self.assertIn('[君主] 秦 · 模型 monarch-b · 协议 Anthropic Messages',panel.heads[1])
        self.assertEqual(panel.heads[0],panel.heads[2])
        self.assertTrue(any('[君主] 秦 议事中，第 2/20 次调用' in note for note in panel.notes))
        self.assertIn('◈ [君主] 秦 第 1 次调用',journal)
        self.assertIn('[君主] [0·行动] 秦 ◇ 军队',journal)
        self.assertIn('[君主] [0·行动] 秦 ◇ query panel=missing',journal)
        self.assertIn('[首辅] [0·行动] 秦 ◇ 购入 木头×1',journal)
        self.assertIn('[君主] [1·行动] 秦 ◇ 购入 木头×2',journal)
        self.assertEqual(journal.count('先发展后择机'),2)  # Published receipt and the separate help result.
        traces=[json.loads(line) for line in journal.splitlines()
                if line.startswith(('{"event":"model_usage"','{"event":"tool_rejected"'))]
        king=[row for row in traces if row.get('model')=='monarch-b' and row['period']==0]
        self.assertEqual([(row['phase'],row['step'],row['hit'],row['miss']) for row in king],
                         [('opening',1,10,2),('followup',2,10,2)])
        failures=[row for row in traces if row['event']=='tool_rejected']
        self.assertTrue(any(row['action']=='query' and row['code']=='domain_rejected' for row in failures))

    def test_roles_share_a_view_and_audit_receipts_without_crossing_conversations(self):
        host=GameHost.new(cfg());player=host.player(QIN)
        host.player(CHU).submit('plan',{'text':'外国私有国策'})
        self.minister.responses=[
            reply(call('end-early','end_turn',summary='尝试结束但国策尚未颁布'),
                  call('forged','plan',text='首辅私自改国策'),
                  call('buy','economy',action='buy',resource='wood',quantity=5),
                  content='首辅的私有正文',reasoning='首辅的私有思考'),
            reply(call('ask','ask_monarch',reason='请决定十回合总路线')),
            reply(call('end','end_turn',summary='购入五单位木头并按新国策筹划')),
        ]
        self.monarch.responses=[
            reply(call('read','query',panel='econ'),call('log','action_log',limit=2),
                  call('badwrite','economy',action='buy',resource='wood',quantity=100),
                  call('partial','plan',direction='少了四项')),  # Must retry.
            reply(call('policy','plan',**POLICY),call('second','plan',**{**POLICY,'direction':'同批不应覆盖'}),call('return','hand_back',summary='请按国策执行'),
                  content='君主的私有正文',reasoning='君主的私有思考'),
        ]
        client=host.clients[QIN]
        seen=[]
        receipts=client.play(player,on_result=lambda action,args,receipt:seen.append((action,receipt)))
        self.assertEqual(self.connections,[('minister-a','openai'),('monarch-b','anthropic')])
        self.assertEqual(client.cfg['ctx_window'],client.monarch.cfg['ctx_window'])
        self.assertEqual(receipts[0]['code'],'domain_rejected')
        self.assertEqual(receipts[1]['code'],'tool_not_exposed')
        self.assertTrue(receipts[-1]['ok'])
        help_receipt=next(receipt for action,receipt in seen if action=='ask_monarch')
        policy=help_receipt['data']['plan']
        self.assertEqual(policy,player.query('government')['plan'])
        self.assertEqual(policy['valid_until'],9)
        for text in ('【总路线】','【经济定调】','【外交定调】','【军事定调】','【情报定调】','15.5%'):
            self.assertIn(text,policy['text'])
        self.assertNotIn('【具体计划】',policy['text'])
        self.assertIn('ask_monarch',self.minister.tools[0])
        self.assertNotIn('plan',self.minister.tools[0])
        self.assertEqual(set(self.monarch.tools[0]['plan']['parameters']['required']),set(POLICY))
        self.assertIn('economy',self.monarch.tools[0])
        self.assertIn('唤醒条件',self.monarch.tools[0]['plan']['description'])
        self.assertNotIn('end_turn',self.monarch.tools[0])
        self.assertNotIn('memory_search',self.monarch.tools[0])
        brief=self.monarch.requests[0][-1]['content']
        self.assertIn('共享看板',self.monarch.requests[0][0]['content'])
        self.assertIn('木头×5',brief)
        self.assertNotIn('"quantity":5',brief)
        self.assertIn('【国策规划】',brief)
        log_reply=next(message['content'] for message in self.monarch.requests[1] if message.get('tool_call_id')=='log')
        self.assertIn('木头×5',log_reply)
        self.assertIn('这次查到 2 条行动。',log_reply)
        for secret in ('外国私有国策','首辅的私有正文','首辅的私有思考'):
            self.assertNotIn(secret,str(self.monarch.requests))
        for secret in ('君主的私有正文','君主的私有思考'):
            self.assertNotIn(secret,str(self.minister.requests))
        self.assertIn('先发展后择机',str(self.minister.requests[-1]))
        self.assertEqual([row['model'] for row in host.audit if row['actor']==QIN and row['action']=='plan'],['monarch-b'])
        for state in (client.state,client.monarch.state):
            assert_paired(state.replay[-1]['messages'])

    def test_monarch_receives_all_new_actions_without_manually_paging(self):
        options = cfg()
        host = GameHost.new(options)
        player = host.player(QIN)
        client = host.clients[QIN]
        self.monarch.responses = [reply(call('initial','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行'))]
        self.assertTrue(client.consult(player,'开局定策')['ok'])
        receipt = player.submit('economy',{'action':'auto_trade','resource':'wood',
                                'buy_below':60,'buy_limit':20,'reserve_gold':30,'max_buy_price':3.5})
        self.assertTrue(receipt['ok'])
        first = len(client.action_log)
        for reserve in range(7):
            sale = player.submit('economy',{'action':'auto_trade','resource':'food','sell_above':0,
                                          'sell_limit':2,'reserve_gold':reserve})
            self.assertTrue(sale['ok'])
        self.minister.responses = [reply(call('end','end_turn',summary='设置自动交易并结算'))]
        host.cycle()
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/'session.json'
            host.save(path)
            host = GameHost.load(path,options)
        client = host.clients[QIN]
        player = host.player(QIN)
        self.assertEqual(client.action_log[first-1]['receipt'],receipt)
        settlement = next(row for row in client.action_log if row['receipt'].get('automatic')=='auto_trades')
        self.monarch.responses = [
            reply(call('page','action_log',after=first-1)),
            reply(call('update','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行')),
            reply(call('follow','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行')),
        ]
        self.assertTrue(client.consult(player,'根据已执行行动复核经济路线')['ok'])
        opening = self.monarch.requests[1][-1]['content']
        self.assertIn('【本国现行自动交易】',opening)
        actions = opening.split(ACTION_SNAPSHOT,1)[1]
        configured = f'第 {first} 条，第 0 回合。木头自动交易已启用'
        executed = f'第 {settlement["id"]} 条，第 0 回合。回合末自动交易'
        self.assertIn(configured,actions)
        self.assertIn('库存不足60时补货，每回合最多买20，整单均价最高3.5金；保留30金',actions)
        self.assertIn(executed,actions)
        self.assertIn('粮食自动卖出2/2',actions)
        self.assertNotIn('第 1 条，第 0 回合。',actions)
        self.assertNotIn('action_log(after=',opening)
        history = next(m['content'] for m in self.monarch.requests[2] if m.get('tool_call_id')=='page')
        for prose in (actions,history):
            self.assertIn(configured,prose)
            self.assertIn(executed,prose)
            for field in ('buy_below：','reserve_gold：','orders：','trade：'):
                self.assertNotIn(field,prose)
        self.assertTrue(client.consult(player,'再议，无新首辅行动')['ok'])
        self.assertNotIn(ACTION_SNAPSHOT,self.monarch.requests[3][-1]['content'])
        self.assertEqual(str(self.monarch.requests[3]).count(configured),2) # Briefing and explicit historical query.

    def test_resume_cleans_embedded_logs_without_losing_replay_or_pagination(self):
        options=cfg();options['ctx_window']=600000
        host=GameHost.new(options)
        client=host.clients[QIN]
        receipt={'actor':QIN,'period':0,'ok':True,'message':'回执正文'+'木'*2000}
        for _ in range(60):client.record_action('economy',{'action':'buy','resource':'wood'},receipt,None)
        rows=[json.dumps(row,ensure_ascii=False,separators=(',',':')) for row in client.action_log]
        heads=('Actions and receipts from the term: 60 latest shown out of 60. Use control_history to page through the entire term.',
               '【本国行动日志】共 60 条，以下附最近 60 条。用 action_log 分页查阅全部。')
        for state, heading in zip((client.state,client.monarch.state),heads):
            content='\n'.join(['保留原看板',heading,*rows,'保留后续消息'])
            state.replay.append({'turn':0,'messages':[{'role':'user','content':content},
                                                     {'role':'assistant','content':'保留回答'}]})

        with TemporaryDirectory() as tmp:
            path=Path(tmp)/'session.json';host.save(path);host=GameHost.load(path,options)
        client=host.clients[QIN]
        self.assertGreater(client.monarch.state.replay[0]['_tokens'],100000)
        self.assertTrue(host.player(QIN).submit('economy',{'action':'auto_trade','resource':'wood',
                             'buy_below':60,'buy_limit':20,'reserve_gold':30,'max_buy_price':3.5})['ok'])
        self.minister.responses=[reply(call('ask','ask_monarch',reason='开局定调')),
                                 reply(call('end','end_turn',summary='按新国策完成行动'))]
        self.monarch.responses=[reply(call('audit','action_log',after=59,limit=1)),reply(call('policy','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行'))]
        host.cycle()
        self.assertEqual(client.action_log[59]['receipt'],receipt)
        for state in (client.state,client.monarch.state):
            replay=state.replay[0]
            self.assertEqual(replay['messages'][0]['content'],'保留原看板\n保留后续消息')
            self.assertEqual(replay['messages'][1]['content'],'保留回答')
            self.assertEqual(replay['_tokens'],ctx.messages_tokens(replay['messages']))
        initial_request=self.monarch.requests[0]
        self.assertLess(ctx.est_tokens(initial_request[-1]['content']),15000)
        self.assertNotIn('action_log(after=',initial_request[-1]['content'])
        self.assertIn('第 61 条，第 0 回合。木头自动交易已启用',initial_request[-1]['content'])
        self.assertNotIn('第 60 条，第 0 回合。',initial_request[-1]['content'])
        self.assertNotIn('回执正文',str(initial_request))
        self.assertIn('回执正文',str(self.monarch.requests[1]))
        for request in self.monarch.requests:
            self.assertEqual(str(request).count(ACTION_SNAPSHOT),1)
        self.assertIn(ACTION_SNAPSHOT,str(client.monarch.state.replay[-1]))

    def test_monarch_keeps_full_replay_at_window_limit_and_after_resume(self):
        options = cfg()
        options.update(ctx_full_turns=1, ctx_old_reasoning='strip', ctx_trim_tool_chars=40)
        host = GameHost.new(options)
        raw_panel = '旧面板正文。' + '完整的旧账目。' * 700
        raw_decision = '未删改的旧推理。' + '判断依据。' * 400
        old_query = '完整旧查询结果。' + '供给与前线。' * 700
        state = host.clients[QIN].monarch.state
        state.replay.extend({'turn':0,'messages':[
            {'role':'user','content':raw_panel if i==0 else f'第 {i} 次议事'},
            {'role':'assistant','content':'旧决定','reasoning_content':raw_decision if i==0 else f'推理 {i}',
             'tool_calls':[call(f'query-{i}','query',panel='econ')]},
            {'role':'tool','tool_call_id':f'query-{i}','content':old_query if i==0 else f'结果 {i}'},
        ]} for i in range(6))
        original = deepcopy(state.replay[0]['messages'])
        self.minister.responses = [reply(call('ask','ask_monarch',reason='查证后定策')),
                                  reply(call('end','end_turn',summary='按国策推进'))]
        self.monarch.responses = [reply(call('history','monarch_history',period=0)),
                                  reply(call('policy','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行'))]
        host.cycle()
        king = host.clients[QIN].monarch
        self.assertEqual(king.state.replay[0]['messages'], original)
        self.assertEqual(len(king.state.replay), 7)
        opening = self.monarch.requests[0][-1]['content']
        self.assertNotIn('【世界市场】', opening)
        self.assertIn('逐军补给用 logistics', opening)
        self.assertIn('【国策规划】', opening)
        self.assertIn('推理 5', str(self.monarch.requests[0]))
        self.assertIn('查证后定策', opening)
        history_result = next(row['content'] for row in self.monarch.requests[1] if row.get('tool_call_id')=='history')
        self.assertIn('旧面板正文', history_result)
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/'session.json'
            host.save(path)
            king = GameHost.load(path,options).clients[QIN].monarch
        pages = []
        after = 0
        while True:
            page = king._history_page(0, after)
            pages.append(page['transcript'])
            if not page['has_more']:
                break
            after = page['next_after']
        self.assertEqual(json.loads(''.join(pages))[0], original)
        self.assertEqual(king.state.replay[0]['messages'], original)

    def test_monarch_prompt_only_changes_after_the_previous_reasoning(self):
        options = cfg()
        options['ctx_old_reasoning'] = 'strip'
        host = GameHost.new(options)
        self.monarch.responses = [
            reply(call('first','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行'),content='先发展',reasoning='下次也保留的推理'),
            reply(call('second','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行'),content='维持路线',reasoning='本次推理'),
            reply(call('third','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行')),
        ]
        for reason in ('首次议事','核实边境','复核进度'):
            if host.clock() == 1:
                host.clients[QIN].monarch._remember_thought(1, '密谈', '会谈产生的私有推理')
            self.minister.responses = [reply(call('ask','ask_monarch',reason=reason)),
                                      reply(call('end','end_turn',summary='执行本期国策'))]
            host.cycle()
        self.assertEqual([r['turn'] for r in host.clients[QIN].monarch.state.replay], [0,1,2])
        previous, following = self.monarch.requests[1:]
        self.assertIn(ACTION_SNAPSHOT, previous[-1]['content'])
        self.assertIn('会谈产生的私有推理', previous[-1]['content'])
        self.assertEqual(previous, following[:len(previous)])
        self.assertEqual(str(following).count('会谈产生的私有推理'), 1)
        self.assertNotIn('会谈产生的私有推理', str(self.minister.requests))
        self.assertIn('下次也保留的推理', str(following))
        self.assertIn('复核进度', following[-1]['content'])

    def test_monarch_cache_trace_compares_outbound_messages_within_each_mode(self):
        host = GameHost.new(cfg())
        monarch = host.clients[QIN].monarch
        opening = [{'role':'system','content':'私有指示'}, {'role':'user','content':'私有议题'}]
        followup = [*opening, {'role':'user','content':'第二个私有议题'}]

        def respond(messages, tools, config):
            body = _openai_chat_body(messages, tools, config, stream=True)
            config['_trace_request_body'](body, 'messages')
            return reply(content='已读'), {'hit':512,'miss':128}

        def trace(messages, phase='行动', **overrides):
            _, stats = monarch._chat_turn(messages, [], period=0, phase=phase, request_overrides=overrides)
            usage = monarch.request_usage(stats, period=0, phase='followup', step=2)
            self.assertEqual(usage['hit'], 512)
            self.assertNotIn('私有', json.dumps(usage, ensure_ascii=False))
            return usage['cache_prefix']

        with patch.object(self.monarch, 'chat_turn', side_effect=respond):
            first = trace(opening)
            self.assertIsNone(first['common_messages'])
            self.assertIsNone(trace(opening, phase='密谈 · 苏秦 · 第 1 轮')['previous_messages'])
            monarch.ui.role = 'governing_monarch'
            self.assertIsNone(trace(opening)['previous_messages'])
            monarch.ui.role = 'monarch'
            second = trace(followup)
            self.assertTrue(second['same_header'])
            self.assertEqual(second['common_messages'], second['previous_messages'])
            self.assertEqual(second['messages'], 3)
            self.assertGreaterEqual(second['seconds_since_previous'], 0)
            self.assertNotEqual(first['fingerprint'], second['fingerprint'])
            changed = trace(followup, reasoning_effort='high')
            self.assertFalse(changed['same_header'])
            self.assertEqual(changed['common_messages'], 0)

    def test_audience_summons_has_the_same_authority(self):
        host = GameHost.new(cfg())
        client = host.clients[QIN]
        player = host.player(QIN)
        self.monarch.responses = [
            reply(call('policy','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行')),
            reply(call('rule','request_control',reason='亲自执行外交战略')),
        ]
        self.assertTrue(client.consult(player,'制定开局路线')['ok'])
        self.assertTrue(client.consult(player,'接见后复核路线',meeting=lambda: '')['ok'])
        self.assertEqual(self.monarch.tools[0], self.monarch.tools[1])
        self.assertEqual(client.control_term.start, 0)

    def test_wake_opportunities_have_independent_ten_twelve_fifteen_cooldowns(self):
        options=cfg();host=GameHost.new(options);client=host.clients[QIN]
        self.assertEqual(client._budget(0)['remaining'],3)
        # Three uses on turn 0 occupy the 10-, 12-, and 15-turn slots in order.
        client.requests=[0,0,0]
        self.assertEqual(client._budget(9)['remaining'],0)
        self.assertEqual(client._budget(10)['remaining'],1)
        self.assertEqual(client._budget(10)['restore_periods'],[12,15])
        self.assertEqual(client._budget(12)['remaining'],2)
        self.assertEqual(client._budget(14)['remaining'],2)
        self.assertEqual(client._budget(15)['remaining'],3)
        # Cooldowns are measured from each use, not from fixed multiples of the round.
        client.requests=[5,6,7]
        self.assertEqual(client._budget(14)['remaining'],0)
        self.assertEqual(client._budget(14)['restore_periods'],[15,18,22])
        self.assertEqual(client._budget(15)['remaining'],1)
        self.assertEqual(client._budget(18)['remaining'],2)
        self.assertEqual(client._budget(22)['remaining'],3)
        # Version-3 saves stored one sorted usage list; migrate it without losing uses.
        from mods.dlc.orchestration import migrate_requests
        self.assertEqual(migrate_requests([0,1]),[0,1,None])
        self.assertEqual(migrate_requests([0,0,0]),[0,0,0])
        self.assertEqual(migrate_requests([]),[None,None,None])

    def test_twenty_rounds_quota_and_gate_survive_save_and_reload(self):
        options=cfg();host=GameHost.new(options)
        client=host.clients[QIN]
        self.monarch.responses=[reply(call('query','query',panel='bank')) for _ in range(19)]+[reply(call('plan','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行'))]
        self.monarch.responses += [reply(call('plan','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行')),reply(call('plan','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行'))]
        for _ in range(4):
            self.minister.responses.append(reply(call('ask','ask_monarch',reason='请求定调')))
        self.minister.responses.append(reply(call('end','end_turn',summary='执行国策并记录实际进展')))
        with patch('engine.session.AUDIT_LIMIT',2),TemporaryDirectory() as tmp:
            result=host.cycle()
            self.assertEqual([r['ok'] for r in result if r['action']=='ask_monarch'],[True,True,True,False])
            self.assertEqual(len(self.monarch.requests),22)
            self.assertEqual(len(client.monarch.state.replay),3)
            for request in self.monarch.requests[20:]:
                self.assertNotIn(ACTION_SNAPSHOT,request[-1]['content'])
            path=Path(tmp)/'session.json';host.save(path);host=GameHost.load(path,options)
            client=host.clients[QIN]
            self.assertEqual(client.requests,[0,0,0])
            self.assertEqual(len(client.monarch.state.replay),3)
            self.assertEqual(len(client.action_log),4)
            self.assertEqual(client.action_log[0]['action'],'plan')
            self.assertEqual(client._budget(9)['remaining'],0)
            self.minister.responses=[reply(call('end','end_turn',summary='沿原国策继续执行')) for _ in range(9)]
            for _ in range(9):host.cycle()
            self.assertEqual(host.clock(),10)
            self.assertEqual(len(self.monarch.requests),22)
            player=host.player(QIN)
            denied=player.submit('end_turn',{'summary':'仍需先获得有效国策'})
            self.assertFalse(denied['ok'])
            self.assertEqual(client._budget(10)['remaining'],1)
            self.assertEqual(client._budget(10)['restore_periods'],[12,15])
            self.minister.responses=[reply(call('ask','ask_monarch',reason='国策已到期')),reply(call('end','end_turn',summary='按新国策继续实施'))]
            self.monarch.responses=[reply(call('p','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行'))]
            host.cycle()
            self.assertEqual(client.requests,[10,0,0])
            self.assertEqual(host.player(QIN).query('government')['plan']['valid_until'],19)
            brief=self.monarch.requests[-1][-1]['content'].split(ACTION_SNAPSHOT,1)[0]
            self.assertIn('【国策规划】',brief)
            self.assertIn('现行国策全文已在上次君主回放', brief)
            request = self.monarch.requests[-1]
            self.assertNotIn(POLICY['direction'], brief)
            self.assertIn(POLICY['direction'], str(request[:-1]))

    def test_planner_failure_and_exhaustion_raise_without_creating_a_policy_or_ending_turn(self):
        host=GameHost.new(cfg());player=host.player(QIN);client=host.clients[QIN]
        self.minister.responses=[reply(call('ask','ask_monarch',reason='国策尚未制定')),reply(call('end','end_turn',summary='试图完成回合'))]
        self.monarch.responses=[reply() for _ in range(20)]
        seen=[]
        with self.assertRaisesRegex(RuntimeError,'君主在本次议事的 20 轮内未颁布新国策'):
            client.play(player,max_steps=2,on_result=lambda _,__,receipt:seen.append(receipt))
        self.assertEqual(len(self.monarch.requests),20)
        self.assertFalse(seen)
        self.assertEqual(client.requests,[0,None,None])
        self.assertTrue(player.action_state()['can_act'])
        self.assertIsNone(player.query('government')['plan'])
        self.minister.responses=[reply(call('ask','ask_monarch',reason='再次请求定调'))]
        with patch.object(self.monarch,'chat_turn',side_effect=EndpointError('私有错误正文',status_code=429)):
            with self.assertRaises(RuntimeError):client.play(player,max_steps=1,on_result=lambda _,__,receipt:seen.append(receipt))
        self.assertEqual(seen[-1]['code'],'monarch_endpoint')
        self.assertNotIn('私有错误正文',str(seen))
        self.assertEqual(client.requests,[0,0,None])

    def test_interrupted_consultation_rolls_back_quota_and_policy_together(self):
        options=cfg();host=GameHost.new(options)
        first='已完整提交的国策'
        changed='中断回合发布的国策'
        def plan(text):
            return reply(call('plan','plan',**{**POLICY,'direction':text}),call('return','hand_back',summary='请按国策执行'))
        def prepare_request(*, finish):
            self.minister.responses=[reply(call('ask','ask_monarch',reason='请定国策'))]
            if finish:self.minister.responses.append(reply(call('end','end_turn',summary='首辅完成本回合')))
        def interrupt(actor, step, receipts):
            if actor==QIN and any(r['action']=='ask_monarch' and r['ok'] for r in receipts):
                raise KeyboardInterrupt
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/'session.json'
            prepare_request(finish=True);self.monarch.responses=[plan(first)]
            host.cycle();host.save(path)
            original=path.read_bytes()
            self.assertEqual(set(Path(tmp).iterdir()),{path})
            prior_policy=host.player(QIN).query('government')['plan']
            self.assertEqual(host.clients[QIN].requests,[0,None,None])

            prepare_request(finish=False);self.monarch.responses=[plan(changed)]
            with self.assertRaises(KeyboardInterrupt):host.cycle(on_call=interrupt)
            self.assertEqual(host.clients[QIN].requests,[0,1,None])
            self.assertNotEqual(host.player(QIN).query('government')['plan'],prior_policy)
            with self.assertRaises(SaveFormatError):host.save(path)
            self.assertEqual(path.read_bytes(),original)
            self.assertEqual(set(Path(tmp).iterdir()),{path})

            stale=path.with_suffix('.json.audit')/host._audit_stream/'monarch'/(
                hashlib.sha256(QIN.encode('utf-8')).hexdigest()+'.json')
            stale.parent.mkdir(parents=True)
            stale.write_text('[0,1,1]')
            restored=GameHost.load(path,options)
            self.assertEqual(restored.clock(),1)
            self.assertEqual(restored.player(QIN).query('government')['plan'],prior_policy)
            self.assertEqual(restored.clients[QIN].requests,[0,None,None])

            prepare_request(finish=True);self.monarch.responses=[plan(changed)]
            results=restored.cycle();restored.save(path)
            receipt=next(r for r in results if r['action']=='ask_monarch')
            self.assertEqual(receipt['data']['used_periods'],[0,1])
            self.assertEqual(receipt['data']['restore_periods'],[10,13])
            self.assertEqual(receipt['data']['remaining'],1)
            self.assertEqual(GameHost.load(path,options).clients[QIN].requests,[0,1,None])
            self.assertEqual(stale.read_text(),'[0,1,1]')

    def test_immediate_control_lasts_five_including_summons_and_returns_history(self):
        options=cfg()
        host=GameHost.new(options)
        self.minister.responses=[reply(call('ask','ask_monarch',reason='请决定如何优先扩产'),
                                       call('veto','decide_control',accept=False),
                                       call('buy','economy',action='buy',resource='wood',quantity=50))]
        self.monarch.responses=[reply(call('request','request_control',reason='亲自推进建设和采购')),
                                reply(call('plan','plan',**dict(POLICY)))]
        for period in range(5):
            if period==4:
                self.monarch.responses.append(reply(call('no-plan','end_turn',summary='未制定新国策不能结束')))
            calls=[call('buy','economy',action='buy',resource='wood',quantity=period+1),
                   call('end','end_turn',summary=f'君主任内第 {period} 回合买木')]
            if period==4: calls.insert(0,call('renew','plan',**dict(POLICY)))
            self.monarch.responses.append(reply(*calls,
                                               content='只给君主重播的正文',reasoning='只给君主重播的思考'))
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/'session.json'
            for period in range(5):
                self.assertEqual(host.clock(),period)
                receipts=host.cycle()
                self.assertTrue(any(r['actor']==QIN and r['action']=='end_turn' and r['ok'] for r in receipts))
                if period==4:
                    rejected=next(r for r in receipts if r['action']=='end_turn' and not r['ok'])
                    self.assertIn('亲政最后一回合',rejected['message'])
                if period==0:
                    self.assertNotIn('decide_control',self.minister.tools[0])
                    self.assertFalse(next(r for r in receipts if r['action']=='decide_control')['ok'])
                    term=next(r for r in receipts if r['action']=='ask_monarch')['data']['control_term']
                    self.assertEqual((term['start'],term['end']), (0,4))
                if period==2:
                    host.save(path)
                    host=GameHost.load(path,options)
                    self.assertTrue(host.clients[QIN].monarch_in_control(3))
            host.save(path)
            host=GameHost.load(path,options)
        self.assertEqual(host.clock(),5)
        self.assertEqual(len(self.minister.requests),1)
        self.assertEqual(len(self.monarch.requests),8)
        self.assertIn('economy',self.monarch.tools[-1]);self.assertNotIn('decide_control',self.monarch.tools[-1])
        self.assertNotIn('request_control',self.monarch.tools[-1]);self.assertNotIn('ask_monarch',self.monarch.tools[-1])
        self.assertEqual(host.clients[QIN].requests,[0,None,None])
        self.assertEqual([row['model'] for row in host.audit if row['actor']==QIN and row['action']=='economy'],
                         ['monarch-b']*5)

        self.minister.responses=[reply(call('history','control_history',after=0,limit=2)),
                                 reply(call('end','end_turn',summary='首辅接手并核实任内回执'))]
        resumed=host.cycle()
        handover=self.minister.requests[-2][-1]['content']
        self.assertIn('【首辅接手】',handover)
        self.assertIn('control_history',handover)
        self.assertIn('第 4 回合：君主任内第 4 回合买木',handover)
        self.assertNotIn('"quantity":5',handover)
        for private in ('只给君主重播的正文','只给君主重播的思考'):
            self.assertNotIn(private,handover)
        history=next(r['data'] for r in resumed if r['action']=='control_history')
        self.assertEqual([row['period'] for row in history['records']],[0,0])
        self.assertEqual(history['next_after'],2)
        self.assertTrue(history['has_more'])
        self.assertEqual(next(row['model'] for row in reversed(host.audit) if row['actor']==QIN),'minister-a')

    def test_plan_does_not_end_control_and_handoff_is_final(self):
        host=GameHost.new(cfg())
        self.minister.responses=[reply(call('ask','ask_monarch',reason='请亲自落实')),
                                 reply(call('end','end_turn',summary='已接手并完成其余国事'))]
        self.monarch.responses=[
            reply(call('missing','plan',**{k:v for k,v in POLICY.items() if k!='wake_conditions'})),
            reply(call('policy','plan',**dict(POLICY))),
            reply(call('early','end_turn',summary='不能越权结束'),
                  call('buy','economy',action='buy',resource='wood',quantity=2)),
            reply(call('return','hand_back',summary='已买木头，安排建设'),
                  call('late','economy',action='buy',resource='wood',quantity=10))]
        host.cycle()
        self.assertEqual(len(self.monarch.requests),4)
        self.assertIn('已买木头，安排建设',str(self.minister.requests[-1]))
        self.assertIn('木头×2', str(self.minister.requests[-1]))
        self.assertIn(POLICY['wake_conditions'],str(self.minister.requests[-1]))
        self.assertEqual([(r['action'],r['model']) for r in host.audit
                          if r['actor']==QIN and r['action'] in ('plan','economy','end_turn')],
                         [('plan','monarch-b'),('economy','monarch-b'),('end_turn','minister-a')])
        self.assertIsNone(host.clients[QIN].control_term)

    def test_handback_requires_new_policy_even_with_valid_old_policy_and_after_exhaustion(self):
        host=GameHost.new(cfg())
        # First consultation establishes a policy valid through turn 9.
        self.minister.responses=[reply(call('ask0','ask_monarch',reason='首次定策')),
                                 reply(call('end0','end_turn',summary='完成开局'))]
        self.monarch.responses=[reply(call('plan0','plan',**POLICY),
                                       call('back0','hand_back',summary='请按国策执行'))]
        host.cycle()
        self.assertEqual(host.player(QIN).query('government')['plan']['period'],0)
        # On turn 1 the old policy is still valid, but a fresh handback needs a new policy.
        self.minister.responses=[reply(call('ask1','ask_monarch',reason='阶段复盘')),
                                 reply(call('end1','end_turn',summary='继续执行'))]
        self.monarch.responses=[reply(call('tryback','hand_back',summary='只想交还，没有新国策')),
                                reply(call('newplan','plan',**{**POLICY,'direction':'新路线'}),
                                      call('back1','hand_back',summary='已颁布新国策'))]
        host.cycle()
        refusal=next(m['content'] for m in self.monarch.requests[-1] if m.get('tool_call_id')=='tryback')
        self.assertIn('须先在本次议事中制定并颁布新国策',refusal)
        plan=host.player(QIN).query('government')['plan']
        self.assertEqual((plan['period'],plan['valid_until']),(1,10))
        self.assertIn('新路线',plan['text'])
        # Exhausting 20 exchanges without a new policy is a hard failure, not a handback,
        # even though the old policy is still valid.
        self.minister.responses=[reply(call('ask2','ask_monarch',reason='再次议事')),
                                 reply(call('end2','end_turn',summary='按新国策继续'))]
        self.monarch.responses=[reply() for _ in range(20)]
        with self.assertRaisesRegex(RuntimeError,'君主在本次议事的 20 轮内未颁布新国策'):
            host.cycle()

    def test_previous_orchestration_save_loads_without_a_control_term(self):
        options=cfg();data=GameHost.new(options).to_save()
        old=data['clients'][QIN]
        old['version']='orchestration/1'
        old['state'].pop('control_term')
        old['state']['requests']=[]
        restored=GameHost(GameHost.prepare(options))
        restored.session.restore(data)
        self.assertIsNone(restored.clients[QIN].control_term)

    def test_removing_monarch_config_loads_orchestrated_save_as_single_monarch(self):
        from mods.dlc.orchestration import OrchestratedClient
        host=GameHost.new(cfg())
        host.clients[QIN].monarch.state.long_memory='君上亲笔记忆'
        data=host.to_save()
        options=cfg();monarch=options['nations'][0].pop('monarch')
        options['nations'][0].update(monarch)
        restored=GameHost(GameHost.prepare(options))
        restored.session.restore(data)
        client=restored.clients[QIN]
        self.assertNotIsInstance(client,OrchestratedClient)
        self.assertEqual(client.state.long_memory,'君上亲笔记忆')
        saved=restored.to_save()['clients'][QIN]
        self.assertEqual(saved['version'],'2')
        self.assertNotIn('monarch',saved['state'])
        plan=next(row['function'] for row in client._schemas(restored.player(QIN)) if row['function']['name']=='plan')
        self.assertEqual(plan['parameters']['required'],['text'])

    def test_single_monarch_migration_rewrites_structured_plan_memory(self):
        from mods.dlc.orchestration import single_monarch_state
        state={'replay':[{'turn':0,'messages':[{'role':'assistant','tool_calls':[{
            'id':'p1','type':'function','function':{'name':'plan','arguments':json.dumps({
                'direction':'总路线正文','economy':'经济正文','diplomacy':'外交正文','military':'军事正文',
                'intelligence':'情报正文','wake_conditions':'唤醒正文','gdp_growth_pct':10},ensure_ascii=False)}}]}]}]}
        call=single_monarch_state(state)['replay'][0]['messages'][0]['tool_calls'][0]
        arguments=json.loads(call['function']['arguments'])
        self.assertEqual(set(arguments),{'text'})
        self.assertIn('【总路线】\n总路线正文',arguments['text'])
        self.assertIn('十回合累计 GDP 增长率目标：10%',arguments['text'])

    def test_governing_monarch_renews_expired_policy_before_ending_turn(self):
        host=GameHost.new(cfg())
        self.minister.responses=[reply(call('ask','ask_monarch',reason='首次定策'))]
        self.minister.responses.extend(reply(call('end','end_turn',summary='继续按当前国策发展')) for _ in range(9))
        self.monarch.responses=[reply(call('plan','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行'))]
        for _ in range(9):host.cycle()
        self.minister.responses=[reply(call('ask','ask_monarch',reason='国策将到期，请调整')),
                                 reply(call('consent','decide_control',accept=True),call('end','end_turn',summary='首辅完成最后一期'))]
        self.monarch.responses=[reply(call('offer','request_control',reason='亲自落实下阶段投资')), reply(call('direct','end_turn',summary='核实完毕，下期更新国策'))]
        host.cycle()
        self.assertEqual(host.clock(),10)
        self.monarch.responses=[reply(call('early','end_turn',summary='尝试用到期国策结束')),
                                reply(call('plan','plan',**dict(POLICY))),
                                reply(call('end','end_turn',summary='颁布新国策并完成本回合'))]
        receipts=[r for r in host.cycle() if r['actor']==QIN]
        self.assertEqual([(r['action'],r['ok']) for r in receipts],[('end_turn',False),('plan',True),('end_turn',True)])
        self.assertEqual(host.player(QIN).query('government')['plan']['valid_until'],19)

    def test_council_stays_active_for_other_seats_and_executor_cannot_write_policy_by_api(self):
        options=cfg(experimental=True);host=GameHost.new(options)
        self.assertNotIn('council',host.services[QIN])
        self.assertIn('council',host.services[CHU])
        player=host.player(QIN)
        self.assertEqual(player.submit('plan',{'text':'伪造'})['code'],'monarch_required')
        denied=player.call_api('native:government','plan',{'text':'伪造'},action_label='script_plan')
        self.assertEqual((denied['code'],denied['action']),('monarch_required','script_plan'))
        self.minister.responses=[reply(call('ask','ask_monarch',reason='请颁布国策')),reply(call('end','end_turn',summary='按国策完成当前准备'))]
        self.monarch.responses=[reply(call('plan','plan',**POLICY),call('delegate','hand_back',summary='请按国策执行'))]
        self.assertTrue(host.clients[QIN].play(player)[-1]['ok'])
        self.assertTrue(host.player(CHU).submit('plan',{'text':'保障国内补给'})['data']['approved'])

    def test_opt_in_and_independent_endpoint_preflight(self):
        options=cfg();require_ready(GameHost.prepare(options))
        del options['nations'][0]['monarch']['api_key']
        with self.assertRaisesRegex(ConfigError,r'nations\[0\]\.monarch'):
            require_ready(GameHost.prepare(options))
        options['dlc']=[]
        with self.assertRaisesRegex(ConfigError,'君臣编排'):
            GameHost.prepare(options)
        del options['nations'][0]['monarch']
        distribution=GameHost.prepare(options).runtime.dependency_manifest()['distribution']
        self.assertNotIn('DLC',distribution)
        self.assertNotIn(ORCHESTRATION,distribution['Features'])

    def test_dlc_selection_is_strict_and_can_coexist_with_experimental_features(self):
        for raw in (None, ORCHESTRATION, {ORCHESTRATION:True}, ['unknown'], [ORCHESTRATION,ORCHESTRATION], [True]):
            with self.subTest(dlc=raw),self.assertRaisesRegex(ConfigError,r'config\.dlc'):
                GameHost.prepare({**cfg(),'dlc':raw})
        for mods in ('mods.stock.toml','mods.minigame.toml'):
            with self.subTest(mods=mods),self.assertRaisesRegex(ConfigError,r'config\.dlc'):
                GameHost.prepare({**cfg(),'mods':mods})
        with self.assertRaisesRegex(ConfigError,r'config\.dlc'):
            GameHost.prepare(cfg(),runtime=Runtime.load(ROOT/'mods.toml'))
        flags={ORCHESTRATION:True,'construction_queue':True,'council':False}
        options={**cfg(experimental=True),'experimental_features':flags}
        prepared=GameHost.prepare(options)
        manifest=prepared.runtime.dependency_manifest()['distribution']
        self.assertEqual(manifest['DLC'],{ORCHESTRATION:ORCHESTRATION_VERSION})
        self.assertNotIn(ORCHESTRATION,prepared.data['experimental_features'])
        self.assertTrue(manifest['Features']['construction_queue'])
        self.assertFalse(manifest['Features']['council'])
        with self.assertRaisesRegex(ConfigError,'冲突'):
            GameHost.prepare({**options,'dlc':[]})

    def test_cli_only_and_previous_dependency_rejected(self):
        from mods.ui.desktop_setup import validate
        for experimental in (False, True):
            options=cfg(experimental=experimental)
            with self.assertRaisesRegex(ValueError,'CLI'):
                validate(options)
            with TemporaryDirectory() as tmp:
                data=GameHost.new(options).to_save()
                data['dependencies']['distribution']['DLC'][ORCHESTRATION]='1.0.0'
                path=Path(tmp)/'session.json'
                path.write_text(json.dumps(data))
                with self.assertRaises(SaveFormatError):
                    GameHost.load(path,options)


if __name__=='__main__':unittest.main()
