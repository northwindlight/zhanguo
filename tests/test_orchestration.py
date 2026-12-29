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
POLICY = {
    'direction': '先发展后择机',
    'economy': '依据本国报告，先补电力与矿石',
    'gdp_growth_pct': 15.5,
    'diplomacy': '争取十回合边境缓冲',
    'military': '扩军前先锁定补给，保持当前防御兵力',
    'intelligence': '先核实对方是否集结，确认后再决定动员',
    'authority': '遇宣战可就地防守并举债不超过200金，普通议案自行表决，主动宣战与割地须请示',
    'control_conditions': '敌军逼近国都且需多线指挥时建议亲政',
    'wake_conditions': '总路线前提失效或面临超出授权底线的战和抉择时请示',
}


def reply(*calls, content='', reasoning=''):
    return {'content': content, 'reasoning_content': reasoning, 'tool_calls': list(calls)}


def policy_calls(prefix='policy', **overrides):
    values = {**POLICY, **overrides}
    result = []
    for key in ('direction', 'victory_route', 'economy', 'diplomacy', 'military',
                'intelligence', 'authority', 'wake_conditions', 'control_conditions', 'details'):
        if key not in values:
            continue
        if key == 'economy':
            result.append(call(f'{prefix}-{key}', 'set_economy',
                               text=values['economy'], gdp_growth_pct=values['gdp_growth_pct']))
        else:
            result.append(call(f'{prefix}-{key}', f'set_{key}', text=values[key]))
    return tuple(result)


def cfg(*, experimental=False):
    return {'mods': 'mods.experimental.toml' if experimental else 'mods.toml', 'map_size': 12, 'seed': 73,
            'ctx_window': 120000, 'dlc': [ORCHESTRATION],
            'nations': [{'id': QIN, 'name': '秦', 'client': 'llm', 'provider': 'openai',
                         'model': 'minister-a', 'base_url': 'https://minister.example/v1', 'api_key': 'local-test',
                         'monarch': {'provider': 'anthropic', 'model': 'monarch-b',
                                     'base_url': 'https://monarch.example', 'api_key': 'mock-key'}},
                        {'id': CHU, 'name': '楚', 'client': 'rule'}]}


class RecordingBackend(FakeBackend):
    def __init__(self, responses=None):
        super().__init__(responses)
        self.tools = []

    def chat_turn(self, messages, tools, cfg, on_retry=None):
        self.tools.append({tool['function']['name']: tool['function'] for tool in tools})
        return super().chat_turn(messages, tools, cfg, on_retry=on_retry)


class TestOrchestration(unittest.TestCase):
    def setUp(self):
        self.minister = RecordingBackend()
        self.monarch = RecordingBackend()
        self.connections = []

        def backend(settings):
            self.connections.append((settings['model'], settings.get('provider')))
            return self.monarch if settings['model'] == 'monarch-b' else self.minister

        self.addCleanup(patch.stopall)
        patch('clients.llm.make_backend', side_effect=backend).start()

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
                self.minister.responses = [reply(call('ask', 'ask_monarch', reason='Request first policy')),
                                           reply(call('end', 'end_turn', summary='Ready to begin'))]
                self.monarch.responses = [reply(*policy_calls(), call('delegate', 'hand_back', summary='请按国策执行'))]
                host.cycle()
                first_prompt = self.minister.requests[-2][0]['content']
                for phrase in (*expected, 'query(panel=manual, doc=basics)', 'ask_monarch'):
                    self.assertIn(phrase, first_prompt)
                self.assertNotIn(expected[-1], self.monarch.requests[-1][0]['content'])

    def test_private_ruler_update_is_delivered_once_across_reload(self):
        options = cfg()
        nation = options['nations'][0]
        nation['extra_prompt'] = 'MINISTER_HANDOVER'
        nation['monarch']['extra_prompt'] = 'RULER_UPDATE'
        host = GameHost.new(options)
        with TemporaryDirectory() as folder:
            for i, expected in enumerate((1, 0, 1)):
                if i:
                    if i == 2:
                        nation['monarch']['extra_prompt'] = 'REVISED_INSTRUCTIONS'
                    host = GameHost.load(path, options)
                self.minister.responses = [reply(call('ask', 'ask_monarch', reason='请定国策')),
                                           reply(call('end', 'end_turn', summary='已落实'))]
                self.monarch.responses = [reply(*policy_calls(), call('return', 'hand_back', summary='交还'))]
                host.cycle()
                seat = host.clients[QIN]
                first = seat.monarch.state.replay[-1]['messages'][0]['content']
                self.assertEqual(first.count(nation['monarch']['extra_prompt']), expected)
                self.assertNotIn('MINISTER_HANDOVER', first)
                self.assertNotIn(nation['monarch']['extra_prompt'], seat.state.replay[-1]['messages'][0]['content'])
                path = Path(folder) / 'saved.json'
                host.save(path)
        # Sliding all history out of a minister's window must not revive an expired notice.
        seat.state.replay.clear()
        obs = host.player(QIN).observe()
        obs['period'] = 20
        self.assertNotIn('MINISTER_HANDOVER', seat._tail(obs, {'items': []}, 0)[0])

    def test_observer_shows_deliberation_receipts_and_switches_model_protocol(self):
        host = GameHost.new(cfg())
        self.minister.responses = [
            reply(call('buy', 'economy', action='buy', resource='wood', quantity=1),
                  call('ask', 'ask_monarch', reason='请确定本国路线')),
            reply(call('end', 'end_turn', summary='本期市场交易已经完成')),
            reply(call('ask2', 'ask_monarch', reason='本期请亲政')),
        ]
        self.monarch.responses = [
            reply(call('army', 'query', panel='army'), call('bad', 'query', panel='missing')),
            reply(*policy_calls(), call('delegate', 'hand_back', summary='请按国策执行')),
            reply(call('direct', 'request_control', reason='本期主持建设')),
            reply(call('buy', 'economy', action='buy', resource='wood', quantity=2),
                  call('end', 'end_turn', summary='任内已实施采购')),
        ]

        class Panel:
            panel_on = True
            queue = Queue()
            def __init__(self): self.heads = []; self.notes = []; self.screen = []
            def set_panel(self, *, head=None, note=None):
                if head: self.heads.append(head)
                if note: self.notes.append(note)
            def clear_panel(self): pass
            def write(self, text): self.screen.append(text)

        panel = Panel()
        with TemporaryDirectory() as directory, patch('mp_run.CONSOLE', panel):
            observer = Observer(host, Path(directory) / 'journal.md')
            for _ in range(2):
                host.cycle(on_model=observer.model_event, on_call=observer.on_call,
                           on_result=observer.result, emit=observer.model_output)
            journal = observer.path.read_text(encoding='utf-8')
        self.assertIn('[首辅] 秦 · 模型 minister-a · 协议 OpenAI Chat Completions', panel.heads[0])
        self.assertIn('[君主] 秦 · 模型 monarch-b · 协议 Anthropic Messages', panel.heads[1])
        self.assertEqual(panel.heads[0], panel.heads[2])
        self.assertTrue(any('[君主] 秦 议事中，第 2/20 次调用' in note for note in panel.notes))
        self.assertIn('◈ [君主] 秦 第 1 次调用', journal)
        self.assertIn('[君主] [0·行动] 秦 ◇ 军队', journal)
        self.assertIn('[君主] [0·行动] 秦 ◇ query panel=missing', journal)
        self.assertIn('[首辅] [0·行动] 秦 ◇ 购入 木头×1', journal)
        self.assertIn('[君主] [1·行动] 秦 ◇ 购入 木头×2', journal)
        self.assertEqual(journal.count('先发展后择机'), 2)
        traces = [json.loads(line) for line in journal.splitlines()
                  if line.startswith(('{"event":"model_usage"', '{"event":"tool_rejected"'))]
        king = [row for row in traces if row.get('model') == 'monarch-b' and row['period'] == 0]
        self.assertEqual([(row['phase'], row['step'], row['hit'], row['miss']) for row in king],
                         [('opening', 1, 10, 2), ('followup', 2, 10, 2)])
        failures = [row for row in traces if row['event'] == 'tool_rejected']
        self.assertTrue(any(row['action'] == 'query' and row['code'] == 'domain_rejected' for row in failures))

    def test_roles_share_a_view_and_audit_receipts_without_crossing_conversations(self):
        host = GameHost.new(cfg()); player = host.player(QIN)
        host.player(CHU).submit('plan', {'text': '外国私有国策'})
        self.minister.responses = [
            reply(call('end-early', 'end_turn', summary='尝试结束但国策尚未颁布'),
                  call('forged', 'plan', text='首辅私自改国策'),
                  call('buy', 'economy', action='buy', resource='wood', quantity=5),
                  content='首辅的私有正文', reasoning='首辅的私有思考'),
            reply(call('ask', 'ask_monarch', reason='请决定总路线')),
            reply(call('end', 'end_turn', summary='购入五单位木头并按新国策筹划')),
        ]
        self.monarch.responses = [
            reply(call('read', 'query', panel='econ'), call('log', 'action_log', limit=2),
                  call('badwrite', 'economy', action='buy', resource='wood', quantity=100),
                  call('partial', 'set_direction', text='只写了一段'),
                  call('premature-back', 'hand_back', summary='尚未补齐必填段')),
            reply(*policy_calls(), call('return', 'hand_back', summary='请按国策执行'),
                  content='君主的私有正文', reasoning='君主的私有思考'),
        ]
        client = host.clients[QIN]
        seen = []
        receipts = client.play(player, on_result=lambda action, args, receipt: seen.append((action, receipt)))
        self.assertEqual(self.connections, [('minister-a', 'openai'), ('monarch-b', 'anthropic')])
        self.assertEqual(client.cfg['ctx_window'], client.monarch.cfg['ctx_window'])
        self.assertEqual(receipts[0]['code'], 'domain_rejected')
        self.assertEqual(receipts[1]['code'], 'tool_not_exposed')
        self.assertTrue(receipts[-1]['ok'])
        help_receipt = next(receipt for action, receipt in seen if action == 'ask_monarch')
        policy = help_receipt['data']['plan']
        self.assertEqual(policy, player.query('government')['plan'])
        self.assertNotIn('valid_until', policy)
        for text in ('【总路线】（第 0 回合）', '【经济定调】（第 0 回合）', '【外交定调】（第 0 回合）',
                     '【军事定调】（第 0 回合）', '【情报定调】（第 0 回合）', '【授权与底线】（第 0 回合）',
                     '【唤醒条件】（第 0 回合）', '【亲政条件】（第 0 回合）', '15.5%'):
            self.assertIn(text, policy['text'])
        self.assertNotIn('【具体计划】', policy['text'])
        self.assertNotIn('【胜利路线】', policy['text'])
        self.assertIn('ask_monarch', self.minister.tools[0])
        self.assertNotIn('plan', self.minister.tools[0])
        self.assertNotIn('plan', self.monarch.tools[0])
        for tool_name in ('set_direction', 'set_economy', 'set_diplomacy', 'set_military',
                          'set_intelligence', 'set_authority', 'set_wake_conditions', 'set_control_conditions', 'set_details'):
            self.assertIn(tool_name, self.monarch.tools[0])
        self.assertNotIn('set_victory_route', self.monarch.tools[0])
        self.assertEqual(set(self.monarch.tools[0]['set_economy']['parameters']['required']),
                         {'text', 'gdp_growth_pct'})
        self.assertIn('economy', self.monarch.tools[0])
        self.assertNotIn('end_turn', self.monarch.tools[0])
        self.assertNotIn('memory_search', self.monarch.tools[0])
        brief = self.monarch.requests[0][-1]['content']
        self.assertIn('共享看板', self.monarch.requests[0][0]['content'])
        self.assertIn('君主唤醒机会余 2/3', brief)
        self.assertIn('第 50 回合才解锁', self.monarch.tools[0]['set_direction']['description'])
        self.assertIn('任何事由', self.minister.requests[0][0]['content'])
        self.assertIn('任何事由', self.minister.tools[0]['ask_monarch']['description'])
        self.assertIn('明确建议君主亲政', self.minister.requests[0][0]['content'])
        self.assertIn('明确建议君主亲政', self.minister.tools[0]['ask_monarch']['description'])
        self.assertIn('reason', self.minister.tools[0]['ask_monarch']['parameters']['properties'])
        self.assertIn('description', self.minister.tools[0]['ask_monarch']['parameters']['properties']['reason'])
        self.assertIn('description', self.monarch.tools[0]['hand_back']['parameters']['properties']['summary'])
        self.assertIn('木头×5', brief)
        self.assertNotIn('"quantity":5', brief)
        self.assertIn('【国策规划】', brief)
        log_reply = next(message['content'] for message in self.monarch.requests[1] if message.get('tool_call_id') == 'log')
        self.assertIn('木头×5', log_reply)
        self.assertIn('这次查到 2 条行动。', log_reply)
        for secret in ('外国私有国策', '首辅的私有正文', '首辅的私有思考'):
            self.assertNotIn(secret, str(self.monarch.requests))
        for secret in ('君主的私有正文', '君主的私有思考'):
            self.assertNotIn(secret, str(self.minister.requests))
        self.assertIn('先发展后择机', str(self.minister.requests[-1]))
        self.assertEqual([row['model'] for row in host.audit if row['actor'] == QIN and row['action'] == 'plan'], ['monarch-b'])
        for state in (client.state, client.monarch.state):
            assert_paired(state.replay[-1]['messages'])

    def test_partial_section_amendment_and_direct_handback_without_auto_expiry(self):
        host = GameHost.new(cfg())
        # Turn 0: adopt full policy with optional details.
        self.minister.responses = [reply(call('ask0', 'ask_monarch', reason='开局定策')),
                                   reply(call('end0', 'end_turn', summary='完成开局部署'))]
        self.monarch.responses = [reply(*policy_calls(details='T1建矿场'),
                                        call('back0', 'hand_back', summary='按国策推进'))]
        host.cycle()
        self.assertIn('【具体计划】（第 0 回合）\nT1建矿场', host.player(QIN).query('government')['plan']['text'])

        # Run 12 turns without waking the monarch: policy never auto-expires.
        self.minister.responses = [reply(call('end', 'end_turn', summary='按现行国策与授权推进')) for _ in range(12)]
        for _ in range(12):
            host.cycle()
        self.assertEqual(host.clock(), 13)
        self.assertEqual(host.clients[QIN]._budget(13)['remaining'], 3)

        # Turn 13: wake monarch to revise ONLY diplomacy and clear details.
        self.minister.responses = [reply(call('ask1', 'ask_monarch', reason='邻国遣使求盟')),
                                   reply(call('end1', 'end_turn', summary='按新外交定调回应'))]
        self.monarch.responses = [reply(call('dip', 'set_diplomacy', text='与楚缔结共同防御，稳住南线'),
                                        call('clr', 'set_details', text=''),
                                        call('back1', 'hand_back', summary='仅调整外交并撤除旧细目'))]
        host.cycle()
        updated = host.player(QIN).query('government')['plan']['text']
        self.assertIn('【总路线】（第 0 回合）\n先发展后择机', updated)
        self.assertIn('【外交定调】（第 13 回合）\n与楚缔结共同防御，稳住南线', updated)
        self.assertNotIn('【具体计划】', updated)

        # Turn 14: wake monarch for a quick decision; existing valid policy allows direct hand_back without set_*.
        self.minister.responses = [reply(call('ask2', 'ask_monarch', reason='请问例行汇报要不要附上木材库存？')),
                                   reply(call('end2', 'end_turn', summary='按君主批答办结'))]
        self.monarch.responses = [reply(call('back2', 'hand_back', summary='国策无须改动，照授权拒绝即可'))]
        host.cycle()
        self.assertEqual(host.player(QIN).query('government')['plan']['text'], updated)

    def test_victory_route_waits_for_a_wake_slot_and_survives_reload(self):
        host = GameHost.new(cfg())
        client = host.clients[QIN]
        player = host.player(QIN)
        while host.clock() < 49:
            host.world.government.advance()
        self.monarch.responses = [reply(*policy_calls(), call('back49', 'hand_back', summary='沿用本期国策'))]
        self.assertTrue(client.consult(player, '第49回合定策')['ok'])
        self.assertNotIn('set_victory_route', self.monarch.tools[-1])
        client.requests = [41, 43, 49]
        host.world.government.advance()
        self.minister.responses = [reply(call('wait', 'end_turn', summary='唤醒机会冷却中'))]
        self.assertTrue(any(r['actor'] == QIN and r['action'] == 'end_turn' and r['ok'] for r in host.cycle()))
        self.assertEqual(client.requests, [41, 43, 49])
        self.assertEqual(host.clock(), 51)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'route.json'
            host.save(path)
            host = GameHost.load(path, cfg())
            self.minister.responses = [
                reply(call('ask51', 'ask_monarch', reason='机会已恢复，请定胜利路线')),
                reply(call('approve', 'accept_handback')),
                reply(call('end51', 'end_turn', summary='按路线行动')),
            ]
            self.monarch.responses = [reply(call('route51', 'set_victory_route', text='先联合楚国，再夺取东部要地'),
                                            call('back51', 'hand_back', summary='联楚东进'))]
            self.assertTrue(any(r['actor'] == QIN and r['action'] == 'end_turn' and r['ok'] for r in host.cycle()))
            self.assertEqual(host.clients[QIN].requests, [51, 43, 49])
            host.save(path)
            host = GameHost.load(path, cfg())
        self.assertIn('【胜利路线】（第 51 回合）', host.player(QIN).query('government')['plan']['text'])

    def test_victory_route_required_at_end_of_direct_rule(self):
        host = GameHost.new(cfg())
        client = host.clients[QIN]
        player = host.player(QIN)
        while host.clock() < 46:
            host.world.government.advance()
        self.monarch.responses = [reply(*policy_calls(), call('rule', 'request_control', reason='亲自调度'))]
        self.assertTrue(client.consult(player, '请亲政')['ok'])
        while host.clock() < 50:
            host.world.government.advance()
        self.monarch.responses = [
            reply(call('early-end', 'end_turn', summary='任满交权')),
            reply(call('route', 'set_victory_route', text='联楚制强，确保粮道后再攻东线'),
                  call('end', 'end_turn', summary='依联楚路线交权')),
        ]
        self.minister.responses = [reply(call('review', 'accept_handback'))]
        receipts = client.play(player)
        self.assertFalse(receipts[0]['ok'])
        self.assertIn('【胜利路线】', receipts[0]['message'])
        self.assertTrue(receipts[-1]['ok'])

    def test_victory_route_review_on_consultation_limit(self):
        host = GameHost.new(cfg())
        client = host.clients[QIN]
        player = host.player(QIN)
        while host.clock() < 50:
            host.world.government.advance()
        self.monarch.responses = [reply(*policy_calls(victory_route='联楚保粮，待强敌分兵后再夺东境'))]
        self.minister.responses = [reply(call('veto', 'reject_victory_route', reason='楚国已经亡国'))]
        with patch('mods.dlc.orchestration.MONARCH_STEPS', 1):
            with self.assertRaisesRegex(RuntimeError, '楚国已经亡国'):
                client.consult(player, '请定国策')

    def test_victory_route_unlocks_at_turn_fifty_and_minister_can_reject_infeasible_handback(self):
        host = GameHost.new(cfg())
        player = host.player(QIN)
        client = host.clients[QIN]

        # Turn 0: attempting raw set_victory_route before turn 50 is rejected.
        self.monarch.responses = [
            reply(call('early-vr', 'set_victory_route', text='过早锁死兼并天下'),
                  *policy_calls(), call('back0', 'hand_back', summary='开局先定基础国策')),
        ]
        self.assertTrue(client.consult(player, '开局定策')['ok'])
        early_reply = next(m['content'] for m in client.monarch.state.replay[-1]['messages']
                           if m.get('tool_call_id') == 'early-vr')
        self.assertIn('第 50 回合才解锁', early_reply)
        self.assertNotIn('【胜利路线】', player.query('government')['plan']['text'])

        # Advance world clock to turn 50.
        while host.clock() < 50:
            host.world.government.advance()
        self.assertEqual(host.clock(), 50)

        # Turn 50 consultation: monarch proposes an unrealistic slogan victory route;
        # minister rejects it with reason -> hand_back fails -> monarch tries hand_back without fixing (fails)
        # and tries submitting identical route (fails) -> monarch revises to a concrete route -> minister accepts!
        self.minister.responses = [
            reply(call('skip50', 'end_turn', summary='照旧执行')),
            reply(call('ask50', 'ask_monarch', reason='第50回合天下大势初明，请议远期路线')),
            reply(call('veto', 'reject_victory_route',
                       reason='本国仅一厅且无盟友，空喊单挑七国兼并天下毫无路径；应先借联盟作跳板或审慎评估周天下保全')),
            reply(call('approve', 'accept_handback')),
            reply(call('end50', 'end_turn', summary='已确立可执行的联楚抗强路线并落实本期防务')),
        ]
        bad_route = '独力向列国宣战，一举兼并天下'
        good_route = ('据当前国土与产能实证：先与楚结盟互保南翼作跳板（如孙刘联盟能屈能伸，但只结平等同盟、绝不称普通附庸丧失外交主动权），'
                      '集中兵力向东蚕食无盟邻格；绝不效齐王建坐视观望。若三期后主力受损无力争霸，则主动转入周天下尊王保全。')
        self.monarch.responses = [
            reply(call('skip-route', 'hand_back', summary='旧国策继续有效')),
            reply(call('vr-bad', 'set_victory_route', text=bad_route),
                  call('hb-fail-1', 'hand_back', summary='请照此独力灭七国')),
            reply(call('hb-fail-2', 'hand_back', summary='不改路线强行再交还'),
                  call('vr-same', 'set_victory_route', text=bad_route)),
            reply(call('vr-good', 'set_victory_route', text=good_route),
                  call('hb-ok', 'hand_back', summary='已改定联楚跳板与周天下备选路线，请即派使')),
        ]
        receipts = client.play(player)
        self.assertFalse(receipts[0]['ok'])
        self.assertIn('ask_monarch', receipts[0]['message'])
        self.assertTrue(receipts[-1]['ok'])
        self.assertIn('set_victory_route', self.monarch.tools[-1])
        monarch_msgs = client.monarch.state.replay[-1]['messages']
        skipped = next(m['content'] for m in monarch_msgs if m.get('tool_call_id') == 'skip-route')
        self.assertIn('【胜利路线】', skipped)
        hb1_reply = next(m['content'] for m in monarch_msgs if m.get('tool_call_id') == 'hb-fail-1')
        hb2_reply = next(m['content'] for m in monarch_msgs if m.get('tool_call_id') == 'hb-fail-2')
        same_reply = next(m['content'] for m in monarch_msgs if m.get('tool_call_id') == 'vr-same')
        self.assertIn('交还失败', hb1_reply)
        self.assertIn('单挑七国', hb1_reply)
        self.assertIn('交还失败', hb2_reply)
        self.assertIn('刚被首辅驳回', same_reply)
        final_plan = player.query('government')['plan']['text']
        self.assertIn('【胜利路线】（第 50 回合）', final_plan)
        self.assertIn('孙刘联盟', final_plan)
        for state in (client.state, client.monarch.state):
            assert_paired(state.replay[-1]['messages'])

    def test_monarch_receives_all_new_actions_without_manually_paging(self):
        options = cfg()
        host = GameHost.new(options)
        player = host.player(QIN)
        client = host.clients[QIN]
        self.monarch.responses = [reply(*policy_calls('initial'), call('delegate', 'hand_back', summary='请按国策执行'))]
        self.assertTrue(client.consult(player, '开局定策')['ok'])
        receipt = player.submit('economy', {'action': 'auto_trade', 'resource': 'wood',
                                            'buy_below': 60, 'buy_limit': 20, 'reserve_gold': 30, 'max_buy_price': 3.5})
        self.assertTrue(receipt['ok'])
        first = len(client.action_log)
        for reserve in range(7):
            sale = player.submit('economy', {'action': 'auto_trade', 'resource': 'food', 'sell_above': 0,
                                             'sell_limit': 2, 'reserve_gold': reserve})
            self.assertTrue(sale['ok'])
        self.minister.responses = [reply(call('end', 'end_turn', summary='设置自动交易并结算'))]
        host.cycle()
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'session.json'
            host.save(path)
            host = GameHost.load(path, options)
        client = host.clients[QIN]
        player = host.player(QIN)
        self.assertEqual(client.action_log[first - 1]['receipt'], receipt)
        settlement = next(row for row in client.action_log if row['receipt'].get('automatic') == 'auto_trades')
        self.monarch.responses = [
            reply(call('page', 'action_log', after=first - 1)),
            reply(call('update', 'set_economy', text=POLICY['economy'], gdp_growth_pct=POLICY['gdp_growth_pct']),
                  call('delegate', 'hand_back', summary='请按国策执行')),
            reply(call('delegate', 'hand_back', summary='无新变动，继续执行')),
        ]
        self.assertTrue(client.consult(player, '根据已执行行动复核经济路线')['ok'])
        opening = self.monarch.requests[1][-1]['content']
        self.assertIn('【本国现行自动交易】', opening)
        actions = opening.split(ACTION_SNAPSHOT, 1)[1]
        configured = f'第 {first} 条，第 0 回合。木头自动交易已启用'
        executed = f'第 {settlement["id"]} 条，第 0 回合。回合末自动交易'
        self.assertIn(configured, actions)
        self.assertIn('库存不足60时补货，每回合最多买20，整单均价最高3.5金；保留30金', actions)
        self.assertIn(executed, actions)
        self.assertIn('粮食自动卖出2/2', actions)
        self.assertNotIn('第 1 条，第 0 回合。', actions)
        self.assertNotIn('action_log(after=', opening)
        history = next(m['content'] for m in self.monarch.requests[2] if m.get('tool_call_id') == 'page')
        for prose in (actions, history):
            self.assertIn(configured, prose)
            self.assertIn(executed, prose)
            for field in ('buy_below：', 'reserve_gold：', 'orders：', 'trade：'):
                self.assertNotIn(field, prose)
        self.assertTrue(client.consult(player, '再议，无新首辅行动')['ok'])
        self.assertNotIn(ACTION_SNAPSHOT, self.monarch.requests[3][-1]['content'])
        self.assertEqual(str(self.monarch.requests[3]).count(configured), 2)

    def test_resume_cleans_embedded_logs_without_losing_replay_or_pagination(self):
        options = cfg(); options['ctx_window'] = 600000
        host = GameHost.new(options)
        client = host.clients[QIN]
        receipt = {'actor': QIN, 'period': 0, 'ok': True, 'message': '回执正文' + '木' * 2000}
        for _ in range(60):
            client.record_action('economy', {'action': 'buy', 'resource': 'wood'}, receipt, None)
        rows = [json.dumps(row, ensure_ascii=False, separators=(',', ':')) for row in client.action_log]
        heads = ('Actions and receipts from the term: 60 latest shown out of 60. Use control_history to page through the entire term.',
                 '【本国行动日志】共 60 条，以下附最近 60 条。用 action_log 分页查阅全部。')
        for state, heading in zip((client.state, client.monarch.state), heads):
            content = '\n'.join(['保留原看板', heading, *rows, '保留后续消息'])
            state.replay.append({'turn': 0, 'messages': [{'role': 'user', 'content': content},
                                                         {'role': 'assistant', 'content': '保留回答'}]})

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'session.json'; host.save(path); host = GameHost.load(path, options)
        client = host.clients[QIN]
        self.assertGreater(client.monarch.state.replay[0]['_tokens'], 100000)
        self.assertTrue(host.player(QIN).submit('economy', {'action': 'auto_trade', 'resource': 'wood',
                                                            'buy_below': 60, 'buy_limit': 20, 'reserve_gold': 30, 'max_buy_price': 3.5})['ok'])
        self.minister.responses = [reply(call('ask', 'ask_monarch', reason='开局定调')),
                                   reply(call('end', 'end_turn', summary='按新国策完成行动'))]
        self.monarch.responses = [reply(call('audit', 'action_log', after=59, limit=1)),
                                  reply(*policy_calls(), call('delegate', 'hand_back', summary='请按国策执行'))]
        host.cycle()
        self.assertEqual(client.action_log[59]['receipt'], receipt)
        for state in (client.state, client.monarch.state):
            replay = state.replay[0]
            self.assertEqual(replay['messages'][0]['content'], '保留原看板\n保留后续消息')
            self.assertEqual(replay['messages'][1]['content'], '保留回答')
            self.assertEqual(replay['_tokens'], ctx.messages_tokens(replay['messages']))
        initial_request = self.monarch.requests[0]
        self.assertLess(ctx.est_tokens(initial_request[-1]['content']), 15000)
        self.assertNotIn('action_log(after=', initial_request[-1]['content'])
        self.assertIn('第 61 条，第 0 回合。木头自动交易已启用', initial_request[-1]['content'])
        self.assertNotIn('第 60 条，第 0 回合。', initial_request[-1]['content'])
        self.assertNotIn('回执正文', str(initial_request))
        self.assertIn('回执正文', str(self.monarch.requests[1]))
        for request in self.monarch.requests:
            self.assertEqual(str(request).count(ACTION_SNAPSHOT), 1)
        self.assertIn(ACTION_SNAPSHOT, str(client.monarch.state.replay[-1]))

    def test_monarch_keeps_full_replay_at_window_limit_and_after_resume(self):
        options = cfg()
        options.update(ctx_full_turns=1, ctx_old_reasoning='strip', ctx_trim_tool_chars=40)
        host = GameHost.new(options)
        raw_panel = '旧面板正文。' + '完整的旧账目。' * 700
        raw_decision = '未删改的旧推理。' + '判断依据。' * 400
        old_query = '完整旧查询结果。' + '供给与前线。' * 700
        state = host.clients[QIN].monarch.state
        state.replay.extend({'turn': 0, 'messages': [
            {'role': 'user', 'content': raw_panel if i == 0 else f'第 {i} 次议事'},
            {'role': 'assistant', 'content': '旧决定', 'reasoning_content': raw_decision if i == 0 else f'推理 {i}',
             'tool_calls': [call(f'query-{i}', 'query', panel='econ')]},
            {'role': 'tool', 'tool_call_id': f'query-{i}', 'content': old_query if i == 0 else f'结果 {i}'},
        ]} for i in range(6))
        original = deepcopy(state.replay[0]['messages'])
        self.minister.responses = [reply(call('ask', 'ask_monarch', reason='查证后定策')),
                                   reply(call('end', 'end_turn', summary='按国策推进'))]
        self.monarch.responses = [reply(call('history', 'monarch_history', period=0)),
                                  reply(*policy_calls(), call('delegate', 'hand_back', summary='请按国策执行'))]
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
        history_result = next(row['content'] for row in self.monarch.requests[1] if row.get('tool_call_id') == 'history')
        self.assertIn('旧面板正文', history_result)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'session.json'
            host.save(path)
            king = GameHost.load(path, options).clients[QIN].monarch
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
            reply(*policy_calls('first'), call('delegate', 'hand_back', summary='请按国策执行'),
                  content='先发展', reasoning='下次也保留的推理'),
            reply(call('second-dir', 'set_direction', text=POLICY['direction']),
                  call('delegate', 'hand_back', summary='请按国策执行'),
                  content='维持路线', reasoning='本次推理'),
            reply(call('delegate', 'hand_back', summary='继续按国策执行')),
        ]
        for reason in ('首次议事', '核实边境', '复核进度'):
            if host.clock() == 1:
                host.clients[QIN].monarch._remember_thought(1, '密谈', '会谈产生的私有推理')
            self.minister.responses = [reply(call('ask', 'ask_monarch', reason=reason)),
                                       reply(call('end', 'end_turn', summary='执行本期国策'))]
            host.cycle()
        self.assertEqual([r['turn'] for r in host.clients[QIN].monarch.state.replay], [0, 1, 2])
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
        opening = [{'role': 'system', 'content': '私有指示'}, {'role': 'user', 'content': '私有议题'}]
        followup = [*opening, {'role': 'user', 'content': '第二个私有议题'}]

        def respond(messages, tools, config):
            body = _openai_chat_body(messages, tools, config, stream=True)
            config['_trace_request_body'](body, 'messages')
            return reply(content='已读'), {'hit': 512, 'miss': 128}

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
            reply(*policy_calls(), call('delegate', 'hand_back', summary='请按国策执行')),
            reply(call('rule', 'request_control', reason='亲自执行外交战略')),
        ]
        self.assertTrue(client.consult(player, '制定开局路线')['ok'])
        self.assertTrue(client.consult(player, '接见后复核路线', meeting=lambda: '')['ok'])
        self.assertEqual(self.monarch.tools[0], self.monarch.tools[1])
        self.assertEqual(client.control_term.start, 0)

    def test_wake_opportunities_have_independent_ten_twelve_fifteen_cooldowns(self):
        options = cfg(); host = GameHost.new(options); client = host.clients[QIN]
        self.assertEqual(client._budget(0)['remaining'], 3)
        client.requests = [0, 0, 0]
        self.assertEqual(client._budget(9)['remaining'], 0)
        self.assertEqual(client._budget(10)['remaining'], 1)
        self.assertEqual(client._budget(10)['restore_periods'], [12, 15])
        self.assertEqual(client._budget(12)['remaining'], 2)
        self.assertEqual(client._budget(14)['remaining'], 2)
        self.assertEqual(client._budget(15)['remaining'], 3)
        client.requests = [5, 6, 7]
        self.assertEqual(client._budget(14)['remaining'], 0)
        self.assertEqual(client._budget(14)['restore_periods'], [15, 18, 22])
        self.assertEqual(client._budget(15)['remaining'], 1)
        self.assertEqual(client._budget(18)['remaining'], 2)
        self.assertEqual(client._budget(22)['remaining'], 3)
        from mods.dlc.orchestration import migrate_requests
        self.assertEqual(migrate_requests([0, 1]), [0, 1, None])
        self.assertEqual(migrate_requests([0, 0, 0]), [0, 0, 0])
        self.assertEqual(migrate_requests([]), [None, None, None])

    def test_twenty_rounds_quota_and_gate_survive_save_and_reload(self):
        options = cfg(); host = GameHost.new(options)
        client = host.clients[QIN]
        self.monarch.responses = ([reply(call('query', 'query', panel='bank')) for _ in range(19)]
                                  + [reply(*policy_calls(), call('delegate', 'hand_back', summary='请按国策执行'))])
        self.monarch.responses += [
            reply(call('delegate', 'hand_back', summary='沿原国策继续')),
            reply(call('delegate', 'hand_back', summary='无需再改国策')),
        ]
        for _ in range(4):
            self.minister.responses.append(reply(call('ask', 'ask_monarch', reason='请求定调')))
        delay = '第0回合唤醒机会耗尽，错过购粮报价。建议战时亲政，放权首辅采购百金以内军粮。'
        self.minister.responses.append(reply(call('delay', 'record_wake_delay', text=delay)))
        self.minister.responses.append(reply(call('end', 'end_turn', summary='执行国策并记录实际进展')))
        with patch('engine.session.AUDIT_LIMIT', 2), TemporaryDirectory() as tmp:
            result = host.cycle()
            self.assertEqual([r['ok'] for r in result if r['action'] == 'ask_monarch'], [True, True, True, False])
            blocked = next(r for r in result if r.get('code') == 'help_limit')
            self.assertIn('record_wake_delay', blocked['message'])
            self.assertEqual(len(self.monarch.requests), 22)
            self.assertEqual(len(client.monarch.state.replay), 3)
            for request in self.monarch.requests[20:]:
                self.assertNotIn(ACTION_SNAPSHOT, request[-1]['content'])
            path = Path(tmp) / 'session.json'; host.save(path); host = GameHost.load(path, options)
            client = host.clients[QIN]
            self.assertEqual(client.requests, [0, 0, 0])
            self.assertEqual(len(client.monarch.state.replay), 3)
            self.assertEqual(client.action_log[0]['action'], 'plan')
            self.assertEqual(client._budget(9)['remaining'], 0)
            self.minister.responses = [reply(call('end', 'end_turn', summary='沿原国策继续执行')) for _ in range(10)]
            for _ in range(10):
                host.cycle()
            self.assertEqual(host.clock(), 11)
            self.assertEqual(client._budget(11)['remaining'], 1)
            self.assertEqual(client._budget(11)['restore_periods'], [12, 15])
            current_policy = host.player(QIN).query('government')['plan']['text']
            self.assertIn(POLICY['control_conditions'], current_policy)
            advice = '敌军已逼近国都，需多线指挥，符合亲政条件，建议君主亲政。'
            self.minister.responses = [reply(call('ask', 'ask_monarch', reason=advice)),
                                       reply(call('end', 'end_turn', summary='按新总路线继续实施'))]
            self.monarch.responses = [reply(call('d', 'set_direction', text='巩固东境并伺机结盟'),
                                            call('delegate', 'hand_back', summary='请按新路线执行'))]
            host.cycle()
            self.assertEqual(client.requests, [11, 0, 0])
            brief = self.monarch.requests[-1][-1]['content'].split(ACTION_SNAPSHOT, 1)[0]
            self.assertIn('【国策规划】', brief)
            self.assertIn('第 0 回合记录：' + delay, brief)
            self.assertIn('考虑亲政五回合', brief)
            self.assertIn('set_authority', brief)
            self.assertNotIn('record_wake_delay', self.monarch.tools[-1])
            self.assertNotIn(delay, client.monarch._opening_actions())
            self.assertIn(advice, brief)
            # The briefing may point to the full policy in the previous replay.
            self.assertTrue(any(current_policy in (m.get('content') or '') for m in self.monarch.requests[-1]))
            self.assertIn(POLICY['control_conditions'], host.player(QIN).query('government')['plan']['text'])

    def test_planner_failure_and_exhaustion_raise_without_creating_a_policy_or_ending_turn(self):
        host = GameHost.new(cfg()); player = host.player(QIN); client = host.clients[QIN]
        self.minister.responses = [reply(call('ask', 'ask_monarch', reason='国策尚未制定')),
                                   reply(call('end', 'end_turn', summary='试图完成回合'))]
        self.monarch.responses = [reply() for _ in range(20)]
        seen = []
        with self.assertRaisesRegex(RuntimeError, '君主在本次议事的 20 轮内未完成有效国策颁布'):
            client.play(player, max_steps=2, on_result=lambda _, __, receipt: seen.append(receipt))
        self.assertEqual(len(self.monarch.requests), 20)
        self.assertFalse(seen)
        self.assertEqual(client.requests, [0, None, None])
        self.assertTrue(player.action_state()['can_act'])
        self.assertIsNone(player.query('government')['plan'])
        self.minister.responses = [reply(call('ask', 'ask_monarch', reason='再次请求定调'))]
        with patch.object(self.monarch, 'chat_turn', side_effect=EndpointError('私有错误正文', status_code=429)):
            with self.assertRaises(RuntimeError):
                client.play(player, max_steps=1, on_result=lambda _, __, receipt: seen.append(receipt))
        self.assertEqual(seen[-1]['code'], 'monarch_endpoint')
        self.assertNotIn('私有错误正文', str(seen))
        self.assertEqual(client.requests, [0, 0, None])

    def test_interrupted_consultation_rolls_back_quota_and_policy_together(self):
        options = cfg(); host = GameHost.new(options)
        first = '已完整提交的国策'
        changed = '中断回合发布的国策'

        def plan_reply(text):
            return reply(*policy_calls(direction=text), call('return', 'hand_back', summary='请按国策执行'))

        def prepare_request(*, finish):
            self.minister.responses = [reply(call('ask', 'ask_monarch', reason='请定国策'))]
            if finish:
                self.minister.responses.append(reply(call('end', 'end_turn', summary='首辅完成本回合')))

        def interrupt(actor, step, receipts):
            if actor == QIN and any(r['action'] == 'ask_monarch' and r['ok'] for r in receipts):
                raise KeyboardInterrupt

        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'session.json'
            prepare_request(finish=True); self.monarch.responses = [plan_reply(first)]
            host.cycle(); host.save(path)
            original = path.read_bytes()
            self.assertEqual(set(Path(tmp).iterdir()), {path})
            prior_policy = host.player(QIN).query('government')['plan']
            self.assertEqual(host.clients[QIN].requests, [0, None, None])

            prepare_request(finish=False)
            self.monarch.responses = [reply(call('dir', 'set_direction', text=changed),
                                            call('return', 'hand_back', summary='请按国策执行'))]
            with self.assertRaises(KeyboardInterrupt):
                host.cycle(on_call=interrupt)
            self.assertEqual(host.clients[QIN].requests, [0, 1, None])
            self.assertNotEqual(host.player(QIN).query('government')['plan'], prior_policy)
            with self.assertRaises(SaveFormatError):
                host.save(path)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(set(Path(tmp).iterdir()), {path})

            stale = path.with_suffix('.json.audit') / host._audit_stream / 'monarch' / (
                hashlib.sha256(QIN.encode('utf-8')).hexdigest() + '.json')
            stale.parent.mkdir(parents=True)
            stale.write_text('[0,1,1]')
            restored = GameHost.load(path, options)
            self.assertEqual(restored.clock(), 1)
            self.assertEqual(restored.player(QIN).query('government')['plan'], prior_policy)
            self.assertEqual(restored.clients[QIN].requests, [0, None, None])

            prepare_request(finish=True)
            self.monarch.responses = [reply(call('dir', 'set_direction', text=changed),
                                            call('return', 'hand_back', summary='请按国策执行'))]
            results = restored.cycle(); restored.save(path)
            receipt = next(r for r in results if r['action'] == 'ask_monarch')
            self.assertEqual(receipt['data']['used_periods'], [0, 1])
            self.assertEqual(receipt['data']['restore_periods'], [10, 13])
            self.assertEqual(receipt['data']['remaining'], 1)
            self.assertEqual(GameHost.load(path, options).clients[QIN].requests, [0, 1, None])
            self.assertEqual(stale.read_text(), '[0,1,1]')

    def test_immediate_control_lasts_five_including_summons_and_returns_history(self):
        options = cfg()
        host = GameHost.new(options)
        self.minister.responses = [reply(call('ask', 'ask_monarch', reason='请决定如何优先扩产'),
                                         call('veto', 'decide_control', accept=False),
                                         call('buy', 'economy', action='buy', resource='wood', quantity=50))]
        self.monarch.responses = [reply(call('request', 'request_control', reason='亲自推进建设和采购')),
                                  reply(*policy_calls())]
        for period in range(5):
            calls = [call('buy', 'economy', action='buy', resource='wood', quantity=period + 1),
                     call('end', 'end_turn', summary=f'君主任内第 {period} 回合买木')]
            self.monarch.responses.append(reply(*calls,
                                                content='只给君主重播的正文', reasoning='只给君主重播的思考'))
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'session.json'
            for period in range(5):
                self.assertEqual(host.clock(), period)
                receipts = host.cycle()
                self.assertTrue(any(r['actor'] == QIN and r['action'] == 'end_turn' and r['ok'] for r in receipts))
                if period == 0:
                    self.assertNotIn('decide_control', self.minister.tools[0])
                    self.assertFalse(next(r for r in receipts if r['action'] == 'decide_control')['ok'])
                    term = next(r for r in receipts if r['action'] == 'ask_monarch')['data']['control_term']
                    self.assertEqual((term['start'], term['end']), (0, 4))
                if period == 2:
                    host.save(path)
                    host = GameHost.load(path, options)
                    self.assertTrue(host.clients[QIN].monarch_in_control(3))
            host.save(path)
            host = GameHost.load(path, options)
        self.assertEqual(host.clock(), 5)
        self.assertEqual(len(self.minister.requests), 1)
        self.assertEqual(len(self.monarch.requests), 7)
        self.assertIn('economy', self.monarch.tools[-1]); self.assertNotIn('decide_control', self.monarch.tools[-1])
        self.assertNotIn('request_control', self.monarch.tools[-1]); self.assertNotIn('ask_monarch', self.monarch.tools[-1])
        self.assertEqual(host.clients[QIN].requests, [0, None, None])
        self.assertEqual([row['model'] for row in host.audit if row['actor'] == QIN and row['action'] == 'economy'],
                         ['monarch-b'] * 5)

        self.minister.responses = [reply(call('history', 'control_history', after=0, limit=2)),
                                   reply(call('end', 'end_turn', summary='首辅接手并核实任内回执'))]
        resumed = host.cycle()
        handover = self.minister.requests[-2][-1]['content']
        self.assertIn('【首辅接手】', handover)
        self.assertIn('control_history', handover)
        self.assertIn('第 4 回合：君主任内第 4 回合买木', handover)
        self.assertNotIn('"quantity":5', handover)
        for private in ('只给君主重播的正文', '只给君主重播的思考'):
            self.assertNotIn(private, handover)
        history = next(r['data'] for r in resumed if r['action'] == 'control_history')
        self.assertEqual([row['period'] for row in history['records']], [0, 0])
        self.assertEqual(history['next_after'], 2)
        self.assertTrue(history['has_more'])
        self.assertEqual(next(row['model'] for row in reversed(host.audit) if row['actor'] == QIN), 'minister-a')

    def test_plan_does_not_end_control_and_handoff_is_final(self):
        host = GameHost.new(cfg())
        self.minister.responses = [reply(call('ask', 'ask_monarch', reason='请亲自落实')),
                                   reply(call('end', 'end_turn', summary='已接手并完成其余国事'))]
        partial_calls = [c for c in policy_calls('missing') if c['function']['name'] not in ('set_wake_conditions', 'set_control_conditions')]
        self.monarch.responses = [
            reply(*partial_calls, call('early-back', 'hand_back', summary='缺唤醒条件')),
            reply(call('wake', 'set_wake_conditions', text=POLICY['wake_conditions']),
                  call('still-early', 'hand_back', summary='缺亲政条件')),
            reply(call('control', 'set_control_conditions', text=POLICY['control_conditions'])),
            reply(call('early', 'end_turn', summary='不能越权结束'),
                  call('buy', 'economy', action='buy', resource='wood', quantity=2)),
            reply(call('return', 'hand_back', summary='已买木头，安排建设'),
                  call('late', 'economy', action='buy', resource='wood', quantity=10)),
        ]
        host.cycle()
        self.assertEqual(len(self.monarch.requests), 5)
        self.assertIn('已买木头，安排建设', str(self.minister.requests[-1]))
        self.assertIn('木头×2', str(self.minister.requests[-1]))
        self.assertIn(POLICY['wake_conditions'], str(self.minister.requests[-1]))
        self.assertIn(POLICY['control_conditions'], str(self.minister.requests[-1]))
        self.assertEqual([(r['action'], r['model']) for r in host.audit
                          if r['actor'] == QIN and r['action'] in ('plan', 'economy', 'end_turn')],
                         [('plan', 'monarch-b'), ('economy', 'monarch-b'), ('end_turn', 'minister-a')])
        self.assertIsNone(host.clients[QIN].control_term)

    def test_exhausting_twenty_exchanges_without_handoff_or_update_raises_even_with_valid_policy(self):
        host = GameHost.new(cfg())
        self.minister.responses = [reply(call('ask0', 'ask_monarch', reason='首次定策')),
                                   reply(call('end0', 'end_turn', summary='完成开局'))]
        self.monarch.responses = [reply(*policy_calls(),
                                        call('back0', 'hand_back', summary='请按国策执行'))]
        host.cycle()
        self.assertEqual(host.player(QIN).query('government')['plan']['period'], 0)
        # Exhausting 20 exchanges without hand_back, request_control, or policy revision fails loudly.
        self.minister.responses = [reply(call('ask1', 'ask_monarch', reason='再次议事')),
                                   reply(call('end1', 'end_turn', summary='继续'))]
        self.monarch.responses = [reply() for _ in range(20)]
        with self.assertRaisesRegex(RuntimeError, '20 轮内既未交还首辅'):
            host.cycle()

    def test_previous_orchestration_saves_migrate_cleanly_without_requiring_authority(self):
        options = cfg(); host = GameHost.new(options)
        legacy_text = (
            '【总路线】\n旧档总路线\n\n'
            '【经济定调】\n十回合累计 GDP 增长率目标：12%\n旧档经济\n\n'
            '【外交定调】\n旧档外交\n\n'
            '【军事定调】\n旧档军事\n\n'
            '【情报定调】\n旧档情报\n\n'
            '【唤醒条件】\n旧档唤醒'
        )
        host.world.government.plan(QIN, legacy_text)
        host.clients[QIN].record_action('plan', {'text': legacy_text},
                                        {'actor': QIN, 'period': 0, 'ok': True,
                                         'data': {'text': legacy_text, 'valid_until': 9}}, None)
        data = host.to_save()
        # Simulate legacy government save with valid_until and orchestration/4 client save without policy.
        data['modules']['native:government']['plans'][0]['valid_until'] = 9
        old = data['clients'][QIN]
        old['version'] = 'orchestration/4'
        old['state'].pop('policy')
        restored = GameHost(GameHost.prepare(options))
        restored.session.restore(data)
        client = restored.clients[QIN]
        self.assertTrue(client.policy['legacy_without_authority'])
        self.assertEqual(client.policy['sections']['economy']['gdp_growth_pct'], 12)
        # Migrated legacy policy can amend a single section and hand_back without forcing set_authority.
        self.monarch.responses = [reply(call('dip', 'set_diplomacy', text='旧档局部修订外交'),
                                        call('back', 'hand_back', summary='已局部修订'))]
        self.assertTrue(client.consult(restored.player(QIN), '旧档续局议事')['ok'])
        self.assertIn('旧档局部修订外交', restored.player(QIN).query('government')['plan']['text'])

        # A seven-section policy remains valid on reload and can gain direct rule conditions later.
        self.monarch.responses = [reply(call('authority', 'set_authority', text=POLICY['authority']),
                                        call('back', 'hand_back', summary='补充授权'))]
        self.assertTrue(client.consult(restored.player(QIN), '补充授权')['ok'])
        self.minister.responses = [reply(call('end', 'end_turn', summary='按新授权执行'))]
        restored.cycle()
        resumed = GameHost(GameHost.prepare(options))
        resumed.session.restore(restored.to_save())
        self.monarch.responses = [reply(call('control', 'set_control_conditions', text=POLICY['control_conditions']),
                                        call('back', 'hand_back', summary='补充亲政条件'))]
        self.assertTrue(resumed.clients[QIN].consult(resumed.player(QIN), '补充亲政条件')['ok'])
        policy = resumed.player(QIN).query('government')['plan']['text']
        self.assertIn(POLICY['control_conditions'], policy)
        self.assertIn('旧档局部修订外交', policy)

        # Also check orchestration/1 migration without control_term or policy.
        v1 = GameHost.new(options).to_save()
        v1_client = v1['clients'][QIN]
        v1_client['version'] = 'orchestration/1'
        v1_client['state'].pop('control_term')
        v1_client['state'].pop('policy')
        v1_client['state']['requests'] = []
        restored_v1 = GameHost(GameHost.prepare(options))
        restored_v1.session.restore(v1)
        self.assertIsNone(restored_v1.clients[QIN].control_term)

    def test_removing_monarch_config_loads_orchestrated_save_as_single_monarch(self):
        from mods.dlc.orchestration import OrchestratedClient
        host = GameHost.new(cfg())
        host.clients[QIN].monarch.state.long_memory = '君上亲笔记忆'
        data = host.to_save()
        options = cfg(); monarch = options['nations'][0].pop('monarch')
        options['nations'][0].update(monarch)
        restored = GameHost(GameHost.prepare(options))
        restored.session.restore(data)
        client = restored.clients[QIN]
        self.assertNotIsInstance(client, OrchestratedClient)
        self.assertEqual(client.state.long_memory, '君上亲笔记忆')
        saved = restored.to_save()['clients'][QIN]
        self.assertEqual(saved['version'], '2')
        self.assertNotIn('monarch', saved['state'])
        plan = next(row['function'] for row in client._schemas(restored.player(QIN)) if row['function']['name'] == 'plan')
        self.assertEqual(plan['parameters']['required'], ['text'])

    def test_single_monarch_migration_rewrites_structured_plan_and_set_tools_memory(self):
        from mods.dlc.orchestration import single_monarch_state
        state = {'replay': [
            {'turn': 0, 'messages': [{'role': 'assistant', 'tool_calls': [{
                'id': 'p1', 'type': 'function', 'function': {'name': 'plan', 'arguments': json.dumps({
                    'direction': '总路线正文', 'economy': '经济正文', 'diplomacy': '外交正文', 'military': '军事正文',
                    'intelligence': '情报正文', 'wake_conditions': '唤醒正文', 'gdp_growth_pct': 10}, ensure_ascii=False)}}]}]},
            {'turn': 5, 'messages': [{'role': 'assistant', 'tool_calls': [{
                'id': 'p2', 'type': 'function', 'function': {'name': 'set_diplomacy', 'arguments': json.dumps({
                    'text': '新外交结盟'}, ensure_ascii=False)}}, {
                'id': 'p3', 'type': 'function', 'function': {'name': 'set_authority', 'arguments': json.dumps({
                    'text': '边界自决底线'}, ensure_ascii=False)}}]}]},
        ]}
        migrated = single_monarch_state(state)
        first_call = migrated['replay'][0]['messages'][0]['tool_calls'][0]
        arguments = json.loads(first_call['function']['arguments'])
        self.assertEqual(set(arguments), {'text'})
        self.assertIn('【总路线】（第 0 回合）\n总路线正文', arguments['text'])
        self.assertIn('十回合累计 GDP 增长率目标：10%', arguments['text'])

        second_calls = migrated['replay'][1]['messages'][0]['tool_calls']
        self.assertEqual([c['function']['name'] for c in second_calls], ['plan', 'plan'])
        merged_args = json.loads(second_calls[1]['function']['arguments'])
        self.assertIn('【总路线】（第 0 回合）\n总路线正文', merged_args['text'])
        self.assertIn('【外交定调】（第 5 回合）\n新外交结盟', merged_args['text'])
        self.assertIn('【授权与底线】（第 5 回合）\n边界自决底线', merged_args['text'])

    def test_council_stays_active_for_other_seats_and_executor_cannot_write_policy_by_api(self):
        options = cfg(experimental=True); host = GameHost.new(options)
        self.assertNotIn('council', host.services[QIN])
        self.assertIn('council', host.services[CHU])
        player = host.player(QIN)
        self.assertEqual(player.submit('plan', {'text': '伪造'})['code'], 'monarch_required')
        denied = player.call_api('native:government', 'plan', {'text': '伪造'}, action_label='script_plan')
        self.assertEqual((denied['code'], denied['action']), ('monarch_required', 'script_plan'))
        self.minister.responses = [reply(call('ask', 'ask_monarch', reason='请颁布国策')),
                                   reply(call('end', 'end_turn', summary='按国策完成当前准备'))]
        self.monarch.responses = [reply(*policy_calls(), call('delegate', 'hand_back', summary='请按国策执行'))]
        self.assertTrue(host.clients[QIN].play(player)[-1]['ok'])
        self.assertTrue(host.player(CHU).submit('plan', {'text': '保障国内补给'})['data']['approved'])

    def test_opt_in_and_independent_endpoint_preflight(self):
        options = cfg(); require_ready(GameHost.prepare(options))
        del options['nations'][0]['monarch']['api_key']
        with self.assertRaisesRegex(ConfigError, r'nations\[0\]\.monarch'):
            require_ready(GameHost.prepare(options))
        options['dlc'] = []
        with self.assertRaisesRegex(ConfigError, '君臣编排'):
            GameHost.prepare(options)
        del options['nations'][0]['monarch']
        distribution = GameHost.prepare(options).runtime.dependency_manifest()['distribution']
        self.assertNotIn('DLC', distribution)
        self.assertNotIn(ORCHESTRATION, distribution['Features'])

    def test_dlc_selection_is_strict_and_can_coexist_with_experimental_features(self):
        for raw in (None, ORCHESTRATION, {ORCHESTRATION: True}, ['unknown'], [ORCHESTRATION, ORCHESTRATION], [True]):
            with self.subTest(dlc=raw), self.assertRaisesRegex(ConfigError, r'config\.dlc'):
                GameHost.prepare({**cfg(), 'dlc': raw})
        for mods in ('mods.stock.toml', 'mods.minigame.toml'):
            with self.subTest(mods=mods), self.assertRaisesRegex(ConfigError, r'config\.dlc'):
                GameHost.prepare({**cfg(), 'mods': mods})
        with self.assertRaisesRegex(ConfigError, r'config\.dlc'):
            GameHost.prepare(cfg(), runtime=Runtime.load(ROOT / 'mods.toml'))
        flags = {ORCHESTRATION: True, 'construction_queue': True, 'council': False}
        options = {**cfg(experimental=True), 'experimental_features': flags}
        prepared = GameHost.prepare(options)
        manifest = prepared.runtime.dependency_manifest()['distribution']
        self.assertEqual(manifest['DLC'], {ORCHESTRATION: ORCHESTRATION_VERSION})
        self.assertNotIn(ORCHESTRATION, prepared.data['experimental_features'])
        self.assertTrue(manifest['Features']['construction_queue'])
        self.assertFalse(manifest['Features']['council'])
        with self.assertRaisesRegex(ConfigError, '冲突'):
            GameHost.prepare({**options, 'dlc': []})

    def test_desktop_start_resume_and_previous_dependency_rejected(self):
        from mods.ui.desktop_setup import validate
        for experimental in (False, True):
            options = cfg(experimental=experimental)
            if experimental:
                options['parliament'] = {'reviewer': {'model':'synthetic','api_key':'mock-key','base_url':'https://example.test/v1'}}
            self.assertTrue(validate(options)['dlc'][ORCHESTRATION]['enabled'])
            with TemporaryDirectory() as tmp:
                path = Path(tmp) / 'session.json'
                host = GameHost.new(options)
                host.save(path)
                self.assertTrue(validate(options, path)['dlc'][ORCHESTRATION]['enabled'])
                data = host.to_save()
                data['dependencies']['distribution']['DLC'][ORCHESTRATION] = '1.0.0'
                path = Path(tmp) / 'session.json'
                path.write_text(json.dumps(data))
                with self.assertRaises(SaveFormatError):
                    GameHost.load(path, options)


if __name__ == '__main__':
    unittest.main()
