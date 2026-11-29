"""Offline careers and court audiences through the released host entry points."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from engine.config import ConfigError, require_ready
from engine.session import SaveFormatError
from host import GameHost
from mods.dlc.diplomats.client import DiplomatTurn, TOOLS
from mods.dlc.diplomats.office import letter_fee, town_centers
from tests.test_orchestration import POLICY, reply
from tests.test_player_clients import call

ZHOU = 'scenario:zhou'
QIN = 'scenario:qin'
SU = 'diplomat:su'
ZHANG = 'diplomat:zhang'


def profile(model):
    return {'provider': 'openai', 'model': model, 'base_url': 'https://mock.example/v1', 'api_key': 'offline'}


def config(*, ministers=False):
    zhou = {'id': ZHOU, 'name': '周', 'client': 'llm', **profile('zhou')}
    dlc = ['diplomats']
    if ministers:
        zhou['monarch'] = {**profile('king'), 'provider': 'anthropic'}
        dlc.append('model_orchestration')
    return {'dlc': dlc, 'map_size': 12, 'seed': 73,
            'nations': [zhou, {'id': QIN, 'name': '秦', 'client': 'rule'}],
            'diplomats': [{'id': SU, 'name': '苏秦', **profile('su')},
                          {'id': ZHANG, 'name': '张仪', **profile('zhang')}]}


class Backend:
    def __init__(self, handler):
        self.handler = handler

    def chat_turn(self, messages, tools, cfg, **kwargs):
        action = self.handler(messages, [row['function']['name'] for row in tools])
        return action, {}


class TestDiplomats(TestCase):
    def start(self, cfg, handlers):
        def factory(profile):
            return Backend(handlers[profile['model']])
        patcher = patch('clients.llm.make_backend', side_effect=factory)
        patcher.start()
        self.addCleanup(patcher.stop)
        return GameHost.new(cfg)

    def test_costs_use_completed_town_halls_and_character_blocks(self):
        sites = [SimpleNamespace(id=i, owner=actor, position=point)
                 for i, actor, point in ((1, ZHOU, (0, 0)), (2, ZHOU, (2, 4)), (3, QIN, (8, 8)), (4, QIN, (20, 20)))]
        buildings = [SimpleNamespace(site=i, kind='native:town-hall', remaining=4 if i == 4 else 0)
                     for i in range(1, 5)]
        self.assertEqual(town_centers(SimpleNamespace(sites=sites, instances=buildings)),
                         {ZHOU: (1, 2), QIN: (8, 8)})
        self.assertEqual([letter_fee('字' * count) for count in (1, 9, 10, 19, 20, 21)], [5, 5, 6, 6, 7, 7])

    def test_config_checks_zhou_individual_models_and_dlc_toggle(self):
        cfg = config()
        self.assertNotIn('court', GameHost.prepare({'nations': cfg['nations']}).runtime.tools)
        with self.assertRaisesRegex(ConfigError, '周王室'):
            GameHost.prepare({**cfg, 'nations': cfg['nations'][1:]})
        with self.assertRaisesRegex(ConfigError, '启用'):
            GameHost.prepare({**cfg, 'dlc': []})
        del cfg['diplomats'][1]['api_key']
        with self.assertRaisesRegex(ConfigError, r'diplomats\[1\]'):
            require_ready(GameHost.prepare(cfg))
        cfg['diplomats'] = [{'name': f'谋士 {i}', **profile(str(i))} for i in range(55)]
        self.assertEqual(len(GameHost.prepare(cfg).data['diplomats']), 55)

    def test_travel_letters_funds_and_reform_stay_private_and_conserve_gold(self):
        cfg = config()
        def plan(*_):
            return reply(call('plan', 'plan', text='先通商发展，再筹防务。'), call('end', 'end_turn', summary='朝廷结束当前国事。'))
        host = self.start(cfg, {name: plan for name in ('zhou', 'su', 'zhang')})
        self.assertEqual(host.actors(), (ZHOU, QIN))
        self.assertEqual(len(host.world.nations.sites(ZHOU)), 5)
        self.assertEqual(host.diplomat_call('read', SU)['host'], ZHOU)
        turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
        self.assertEqual(set(TOOLS),
                         {'query', 'write_letter', 'request_funds', 'request_audience', 'donate', 'travel', 'propose_reform', 'end_turn'})
        stock = host.world.resources.balance(ZHOU, 'native:gold')
        self.assertTrue(turn.submit('donate', {'amount': 6})['ok'])
        self.assertEqual(host.world.resources.balance(ZHOU, 'native:gold'), stock + 6)
        self.assertTrue(turn.submit('request_funds', {'amount': 12, 'text': '协助筹粮'})['ok'])
        self.assertFalse(turn.submit('request_funds', {'amount': 13, 'text': '重复'})['ok'])
        self.assertTrue(turn.submit('propose_reform', {'text': '先核对电力再投产'})['ok'])
        self.assertTrue(turn.submit('write_letter', {'target': QIN, 'text': '十' * 10})['ok'])
        self.assertEqual(host.player(QIN).query('intel')[-1]['payload']['sender'], '苏秦')
        self.assertFalse(any(e['kind'] == 'diplomat-funds' for e in host.player(QIN).query('news')))
        self.assertTrue(any(e['kind'] == 'diplomat-reform' for e in host.player(ZHOU).query('news')))
        self.assertFalse(host.player(QIN).submit('court', {'action': 'pay', 'diplomat': SU, 'amount': 12})['ok'])
        self.assertFalse(host.player(ZHOU).submit('court', {'action': 'pay', 'diplomat': SU, 'amount': stock + 7})['ok'])
        self.assertTrue(host.player(ZHOU).submit('court', {'action': 'pay', 'diplomat': SU, 'amount': 12})['ok'])
        self.assertEqual(host.world.resources.balance(ZHOU, 'native:gold'), stock - 6)
        self.assertFalse(turn.submit('query', {'panel': 'memory_search', 'arguments': {'query': 'secret'}})['ok'])
        self.assertFalse(turn.submit('military', {'action': 'move'})['ok'])
        snapshot = turn.submit('query', {'panel': 'host'})['data']
        self.assertEqual(snapshot, {'country': ZHOU, 'sampled': 0, **host.world.intelligence.spy_snapshot(ZHOU)})
        self.assertEqual(set(snapshot), {'country', 'sampled', 'inventory', 'unit_counts', 'tiles', 'alliances', 'wars', 'buildings_total'})
        for panel in ('government', 'intel', 'player_state', 'report', 'map_knowledge'):
            self.assertFalse(turn.submit('query', {'panel': panel})['ok'])
        self.assertFalse(turn.submit('query', {'panel': 'host', 'arguments': {'target': QIN}})['ok'])
        quote = turn.submit('query', {'panel': 'travel_quote', 'arguments': {'target': QIN}})['data']
        self.assertEqual(quote['gold'], 200 - 6 - 6 + 12)
        self.assertEqual({key: quote[key] for key in ('distance', 'fee', 'walk_turns')},
                         {'distance': 7, 'fee': 21, 'walk_turns': 4})
        self.assertEqual(turn.observe()['facts']['routes'][QIN],
                         {'name': '秦', 'distance': 7, 'fee': 21, 'walk_turns': 4})
        self.assertTrue(turn.submit('travel', {'target': QIN})['ok'])
        self.assertEqual(host.diplomat_call('read', SU)['gold'], quote['gold'] - quote['fee'])
        self.assertFalse(turn.submit('donate', {'amount': 1})['ok'])
        self.assertEqual(host.diplomat_call('read', SU)['host'], QIN)

    def test_invited_audience_runs_after_national_turn_caps_both_sides_and_persists(self):
        cfg = config(ministers=True)
        trace = []
        policy_written = False
        su_calls = zhang_calls = king_audiences = 0

        def minister(messages, tools):
            trace.append('minister')
            if not policy_written:
                return reply(call('ask', 'ask_monarch', reason='先定开局国策'))
            return reply(call('invite', 'court', action='invite', diplomat=SU, role='monarch', text='商量国策'),
                         call('end', 'end_turn', summary='已经完成本期政务，现在安排接见。'))

        def king(messages, tools):
            nonlocal policy_written, king_audiences
            if 'audience_reply' not in tools:
                policy_written = True
                return reply(call('policy', 'plan', **POLICY))
            trace.append('king-audience')
            king_audiences += 1
            facts = json.loads(messages[-1]['content'])['facts']
            self.assertIn(POLICY['direction'], facts['policy']['text'])
            return reply(call('answer', 'audience_reply', text='这一项确有收益。', award=3 if king_audiences == 1 else 0))

        def su(messages, tools):
            nonlocal su_calls
            su_calls += 1
            trace.append('su-audience')
            self.assertEqual(tools, ['audience_reply'])
            facts = json.loads(messages[-1]['content'])['facts']
            self.assertIn(POLICY['direction'], facts['policy']['text'])
            return reply(call('suggest', 'audience_reply', text='把预算收拢到一项可查验的改革。'))

        def zhang(messages, tools):
            nonlocal zhang_calls
            zhang_calls += 1
            trace.append('zhang-turn')
            self.assertEqual(set(tools), set(TOOLS))
            return reply(call('letter', 'write_letter', target=QIN, text='核对边情'),
                         call('end', 'end_turn', summary='另约秦国'))

        host = self.start(cfg, {'zhou': minister, 'king': king, 'su': su, 'zhang': zhang})
        self.assertIsNot(host.diplomat_clients[SU].state, host.diplomat_clients[ZHANG].state)
        results = host.cycle()
        self.assertTrue(any(r['actor'] == ZHOU and r['action'] == 'end_turn' and r['ok'] for r in results))
        self.assertEqual((su_calls, king_audiences, zhang_calls), (8, 8, 1))
        self.assertEqual(trace[:3], ['minister', 'minister', 'su-audience'])
        self.assertEqual(trace[-1], 'zhang-turn')
        su_row = host.diplomat_call('read', SU)
        self.assertEqual(su_row['gold'], 203)
        self.assertEqual(len(su_row['history'][-1]['turns']), 16)
        self.assertTrue(any(e['kind'] == 'diplomat-audience-ended' for e in host.player(ZHOU).query('news')))
        with TemporaryDirectory() as directory:
            save = Path(directory) / 'session.json'
            host.save(save)
            before = json.loads(save.read_text())
            resumed = GameHost.load(save, cfg)
            self.assertEqual(resumed.to_save(), before)
            changed = deepcopy(cfg)
            changed['diplomats'].pop()
            with self.assertRaisesRegex(SaveFormatError, '名单'):
                GameHost.load(save, changed)

    def test_request_acceptance_travel_ends_slot_even_if_destination_acts_later(self):
        cfg = config()
        invocations = []
        def court(messages, tools):
            if 'audience_reply' in tools:
                invocations.append('court-audience')
                return reply(call('reply', 'audience_reply', text='愿闻其详。', done=True))
            return reply(call('policy', 'plan', text='整顿国库'), call('accept', 'court', action='accept', diplomat=SU),
                         call('end', 'end_turn', summary='今日国事已办完。'))
        def su(messages, tools):
            if 'audience_reply' in tools:
                invocations.append('su-audience')
                return reply(call('reply', 'audience_reply', text='可整治荒废市政。'))
            invocations.append('su-normal')
            return reply(call('audience', 'request_audience', role='monarch', text='欲献治国之策'),
                         call('end', 'end_turn'))
        def zhang(messages, tools):
            invocations.append('zhang')
            return reply(call('travel', 'travel', target=QIN))
        host = self.start(cfg, {'zhou': court, 'su': su, 'zhang': zhang})
        host.cycle()
        self.assertEqual(invocations, ['su-normal', 'zhang'])
        self.assertEqual(host.diplomat_call('read', ZHANG)['host'], QIN)
        self.assertEqual(host.diplomat_call('read', SU)['audience']['accepted'], False)
        host.cycle()
        self.assertEqual(invocations.count('su-normal'), 1)
        self.assertEqual(invocations.count('court-audience'), 1)
        self.assertEqual(invocations.count('su-audience'), 1)

    def test_unfunded_walking_loses_slots_and_survives_an_in_transit_save(self):
        cfg = config()
        cfg['diplomats'] = [{**cfg['diplomats'][0], 'start_gold': 1}]
        action_hosts = []
        def court(*_):
            return reply(call('policy', 'plan', text='发展周王室'), call('end', 'end_turn', summary='本期国事全部处理完成。'))
        def diplomat(messages, tools):
            facts = json.loads(messages[-1]['content'])
            action_hosts.append((facts['period'], facts['host']))
            if facts['host'] == ZHOU:
                return reply(call('paid', 'travel', target=QIN),
                             call('walk', 'travel', target=QIN, mode='walk'),
                             call('invalid', 'write_letter', target=QIN, text='出发后不能寄信'))
            return reply(call('end', 'end_turn'))
        host = self.start(cfg, {'zhou': court, 'su': diplomat})
        fare = host.diplomat_call('quote', SU, QIN)['walk_turns']
        self.assertGreater(fare, 1)
        host.cycle()
        traveler = host.diplomat_call('read', SU)
        self.assertIsNone(traveler['host'])
        self.assertEqual(traveler['gold'], 1)
        self.assertEqual(traveler['journey']['arrival'], fare)
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            host = GameHost.load(path, cfg)
            for _ in range(1, fare):
                host.cycle()
            self.assertEqual(action_hosts, [(0, ZHOU)])
            self.assertEqual(host.diplomat_call('read', SU)['host'], QIN)
            self.assertFalse(host.player(QIN).query('intel', {'kind': 'diplomat-letter'}))
            host.save(path)
            host = GameHost.load(path, cfg)
            host.cycle()
            self.assertEqual(action_hosts, [(0, ZHOU), (fare, QIN)])

    def test_foreign_court_can_send_gold_and_invitation_without_revealing_mail_to_host(self):
        cfg = config()
        def rule_reply(*_):
            return reply(call('end', 'end_turn'))
        def court(*_):
            return reply(call('policy', 'plan', text='稳住朝廷'), call('end', 'end_turn', summary='国事均已处理完毕。'))
        host = self.start(cfg, {'zhou': court, 'su': rule_reply, 'zhang': rule_reply})
        qin = host.player(QIN)
        self.assertEqual(qin.query('diplomat_status')['visitors'], [])
        self.assertIn({'id': SU, 'name': '苏秦'}, qin.query('diplomat_status')['contacts'])
        balance = host.world.resources.balance(QIN, 'native:gold')
        self.assertFalse(qin.submit('court', {'action': 'gift', 'diplomat': SU, 'resource': 'wood', 'amount': 7})['ok'])
        self.assertFalse(qin.submit('court', {'action': 'gift', 'diplomat': SU, 'amount': balance + 1})['ok'])
        self.assertTrue(qin.submit('court', {'action': 'gift', 'diplomat': SU, 'amount': 7, 'text': '可充路费'})['ok'])
        self.assertTrue(qin.submit('court', {'action': 'letter', 'diplomat': SU, 'text': '愿足下入秦商讨国策。'})['ok'])
        self.assertEqual(host.world.resources.balance(QIN, 'native:gold'), balance - 7 - letter_fee('愿足下入秦商讨国策。'))
        self.assertEqual(host.diplomat_call('read', SU)['gold'], 207)
        for diplomacy in host.player(ZHOU).query('news'), host.player(ZHOU).query('intel'):
            self.assertNotIn('愿足下入秦商讨国策', json.dumps(diplomacy, ensure_ascii=False))
        self.assertEqual(host.diplomat_call('read', ZHANG)['inbox'], [])
        turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
        inbox = turn.submit('query', {'panel': 'inbox'})['data']
        self.assertEqual([(row['from'], row['kind']) for row in inbox], [(QIN, 'gift'), (QIN, 'letter')])
        self.assertEqual(inbox[0]['amount'], 7)
        self.assertEqual(turn.observe()['facts']['recent_inbox'][1]['text'], '愿足下入秦商讨国策。')
        host.cycle()
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            self.assertEqual(GameHost.load(path, cfg).diplomat_call('read', SU)['inbox'], inbox)

    def test_resident_survives_host_extinction_with_wallet_and_mail(self):
        cfg = config()
        cfg['map_size'] = 16
        cfg['nations'].append({'id': 'scenario:chu', 'name': '楚', 'client': 'rule'})
        def court(*_):
            return reply(call('policy', 'plan', text='整顿仓储'), call('end', 'end_turn', summary='朝廷结束本期行动。'))
        def idle(*_):
            return reply(call('end', 'end_turn', summary='等待朝廷回复。'))
        host = self.start(cfg, {'zhou': court, 'su': idle, 'zhang': idle})
        turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
        self.assertTrue(turn.submit('request_audience', {'text': '愿献策'})['ok'])
        self.assertTrue(turn.submit('request_funds', {'amount': 10, 'text': '愿整顿仓储'})['ok'])
        self.assertTrue(host.player(QIN).submit('court', {'action': 'gift', 'diplomat': SU, 'amount': 13})['ok'])
        self.assertTrue(host.player(QIN).submit('court', {'action': 'letter', 'diplomat': SU, 'text': '欢迎赴秦。'})['ok'])
        snapshot = host.world.buildings.snapshot()
        sites = {site.id: site.owner for site in snapshot.sites}
        for building in snapshot.instances:
            if building.kind == 'native:town-hall' and sites[building.site] == ZHOU:
                host.world.buildings.demolish(ZHOU, building.id)
        host.cycle()
        self.assertNotIn(ZHOU, host.actors())
        person = host.diplomat_call('read', SU)
        self.assertEqual((person['host'], person['gold']), (QIN, 213))
        self.assertIsNone(person['audience'])
        self.assertIsNone(person['funds'])
        self.assertEqual([message['kind'] for message in person['inbox']], ['gift', 'letter'])
        self.assertTrue(any(e['kind'] == 'diplomat-arrival' and '避难' in e['text'] for e in host.player(QIN).query('news')))
        host.cycle()
        self.assertEqual(host.diplomat_call('read', SU)['last_period'], 1)
