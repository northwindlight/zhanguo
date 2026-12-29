"""Private-industry franchises for diplomats."""
from math import ceil, floor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from host import GameHost
from tests.test_diplomats import Backend, config, call, idle_court, reply, SU, ZHANG, ZHOU, QIN


def franchise_end(*_):
    return reply(call('end', 'end_turn'))


class TestDiplomatFranchise(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict('os.environ', {'ZHANGUO_DIPLOMAT_LIBRARY': str(Path(directory) / 'books.sqlite3')}))

    def start(self, *, ministers=False):
        self.enterContext(patch('mods.dlc.diplomats.office.COURT_OPENS', 0))
        self.enterContext(patch('mods.dlc.diplomats.office.DEBUT_TURN', 0))
        handlers = {'zhou': idle_court, 'king': idle_court, 'su': franchise_end, 'zhang': franchise_end}

        def factory(profile):
            return Backend(handlers[profile['model']])
        self.enterContext(patch('clients.llm.make_backend', side_effect=factory))
        cfg = config(ministers=ministers)
        cfg['dlc'].append('franchise')
        return GameHost.new(cfg)

    def turn(self, host, ident=SU, host_id=ZHOU):
        from mods.dlc.diplomats.client import DiplomatTurn
        return DiplomatTurn(host.session, host.diplomat_clients[ident], ident, host_id)

    def grant(self, host, ident=SU, host_id=ZHOU, deposit=0, text=''):
        self.assertEqual(host.diplomat_call('request_franchise', ident, deposit, text)['status'], 'pending')
        result = host.player(host_id).submit('court', {'action': 'accept_franchise', 'diplomat': ident})
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['data']['status'], 'active')

    @staticmethod
    def zhou_sites(host, resource=None, *, penalty=None):
        sites = [site for site in host.world.buildings.snapshot().sites if site.owner == ZHOU]
        if resource is not None:
            sites = [site for site in sites if dict(site.resources).get(resource, 0) > 0]
        if penalty is not None:
            sites = [site for site in sites if site.penalty == penalty]
        return sites

    @staticmethod
    def empty(site, host):
        return not any(b.site == site.id for b in host.world.buildings.snapshot().instances)

    def test_minister_court_help_and_rejections_follow_enabled_dlc(self):
        from clients.model_view import ModelView
        from mods.dlc.franchise.office import COURT_ACTIONS

        host = self.start(ministers=True)
        base = GameHost.new(config(ministers=True))
        host.diplomat_call('request_franchise', SU, 10, '拟建林场')
        for game, enabled in ((host, True), (base, False)):
            player = game.player(ZHOU)
            minister = game.clients[ZHOU]
            for view in (minister.ui, ModelView({'language': 'en-US'}, role='minister')):
                tools = view.actions(minister._schemas(player))
                court = next(row['function'] for row in tools if row['function']['name'] == 'court')
                for verb in (*COURT_ACTIONS, 'private_industry', 'building'):
                    self.assertEqual(verb in court['description'], enabled, (view.text.language, verb))
                self.assertIn('decline_funds', court['description'])
            wrong = player.submit('court', {'action': 'approve', 'diplomat': SU})
            self.assertFalse(wrong['ok'])
            self.assertIn('decline_funds', wrong['message'])
            for verb in COURT_ACTIONS:
                self.assertEqual(verb in wrong['message'], enabled, wrong)
            audience = player.submit('court', {'action': 'accept', 'diplomat': SU})
            self.assertFalse(audience['ok'])
            self.assertEqual('accept_franchise' in audience['message'], enabled, audience)
        self.assertTrue(host.player(ZHOU).submit('court', {'action': 'accept_franchise', 'diplomat': SU})['ok'])

    def test_request_franchise_deposit_pending_accept_decline_revoke_and_withdraw(self):
        host = self.start()
        turn = self.turn(host)
        self.assertIn('request_franchise', turn.tools)
        for deposit in (-1, 1.5, True, 201):
            bad = turn.submit('request_franchise', {'deposit': deposit, 'text': '想开办产业'})
            self.assertFalse(bad['ok'])
            self.assertEqual(host.diplomat_call('read', SU)['gold'], 200)
        request = turn.submit('request_franchise', {'deposit': 30, 'text': '想开办农场'})
        self.assertTrue(request['ok'], request)
        self.assertEqual(request['data']['status'], 'pending')
        self.assertEqual(host.diplomat_call('read', SU)['gold'], 170)
        self.assertFalse(turn.submit('request_franchise', {'deposit': 20})['ok'])
        visitors = host.player(ZHOU).query('diplomat_status')['visitors']
        su = next(row for row in visitors if row['id'] == SU)
        self.assertEqual((su['franchise']['status'], su['franchise']['deposit']), ('pending', 30))
        self.assertIn('待答复特许经营申请', host.runtime.tool_layer.panel(
            'diplomat_status', host.player(ZHOU).query('diplomat_status'), {}, ZHOU, host.ui.console))
        self.assertTrue(host.player(ZHOU).submit('court', {'action': 'decline_franchise', 'diplomat': SU})['ok'])
        self.assertEqual(host.diplomat_call('read', SU)['gold'], 200)
        self.assertNotIn(ZHOU, host.diplomat_call('read', SU)['industry']['franchises'])

        self.assertTrue(turn.submit('request_franchise', {'deposit': 25, 'text': '第二次申请'})['ok'])
        granted = host.player(ZHOU).submit('court', {'action': 'accept_franchise', 'diplomat': SU})
        self.assertTrue(granted['ok'], granted)
        self.assertEqual(host.diplomat_call('read', SU)['gold'], 175)
        active = host.diplomat_call('read', SU)['industry']['franchises'][ZHOU]
        self.assertEqual((active['status'], active['deposit']), ('active', 25))
        revoked = host.player(ZHOU).submit('court', {'action': 'revoke_franchise', 'diplomat': SU})
        self.assertTrue(revoked['ok'], revoked)
        self.assertEqual(host.diplomat_call('read', SU)['gold'], 200)
        self.assertEqual(host.diplomat_call('read', SU)['industry']['franchises'], {})
        self.assertFalse(host.player(ZHOU).submit('court', {'action': 'revoke_franchise', 'diplomat': SU})['ok'])

        self.assertTrue(turn.submit('request_franchise', {'deposit': 15, 'text': '准备离境'})['ok'])
        self.assertEqual(host.diplomat_call('read', SU)['gold'], 185)
        self.assertTrue(turn.submit('travel', {'target': QIN, 'mode': 'walk'})['ok'])
        self.assertEqual(host.diplomat_call('read', SU)['gold'], 200)
        self.assertEqual(host.diplomat_call('read', SU)['industry']['franchises'], {})

    def test_build_private_industry_costs_only_gold_with_terrain_and_academy(self):
        from mods.native.buildings.types import Farm
        host = self.start()
        self.grant(host)
        site = next(site for site in self.zhou_sites(host, 'native:farmland') if site.penalty > 0 and self.empty(site, host))
        host.world.buildings.seed(site.id, 'native:academy', completed=True)
        quote = host.world.buildings.private_quote(SU, site.id, 'native:farm')
        costs = Farm.construction_cost(1, penalty=site.penalty, discount=25, policy_pct=100)
        expected = ceil(costs['native:gold'] + costs.get('native:wood', 0) * host.world.market.unit_price('native:wood', 'buy') - 1e-9)
        self.assertEqual(quote['price'], expected)
        self.assertEqual((quote['penalty'], quote['discount']), (site.penalty, 25))
        self.assertEqual(quote['components'], costs)
        before_gold = host.diplomat_call('read', SU)['gold']
        before_wood = host.world.resources.balance(ZHOU, 'native:wood')
        turn = self.turn(host)
        built = turn.submit('build_industry', {'kind': '农场', 'x': site.position[0], 'y': site.position[1]})
        self.assertTrue(built['ok'], built)
        self.assertEqual(host.diplomat_call('read', SU)['gold'], before_gold - expected)
        self.assertEqual(host.world.resources.balance(ZHOU, 'native:wood'), before_wood)
        holding = host.world.buildings.private_holdings(SU)[0]
        self.assertEqual((holding['kind'], holding['completed'], holding['host']), ('native:farm', False, ZHOU))
        self.assertEqual(host.world.buildings.site_capacity(ZHOU, site.id)['occupied'], 2)

        other = next(s for s in self.zhou_sites(host) if s.id != site.id)
        for kind in ('native:town-hall', 'native:wood-power-plant', 'native:academy', 'native:castle'):
            bad = turn.submit('build_industry', {'kind': kind, 'x': other.position[0], 'y': other.position[1]})
            self.assertFalse(bad['ok'], kind)
            self.assertIn('经济建筑', bad['message'])
        foreign = next(site for site in host.world.buildings.snapshot().sites if site.owner == QIN)
        bad = turn.submit('build_industry', {'kind': 'native:farm', 'x': foreign.position[0], 'y': foreign.position[1]})
        self.assertFalse(bad['ok'])
        self.assertIn('特许经营', bad['message'])
        self.assertEqual(host.world.buildings.private_holdings(SU)[0]['id'], holding['id'])

        host.cycle()
        self.assertTrue(host.world.buildings.private_holdings(SU)[0]['completed'])
        turn = self.turn(host)
        panel = host.runtime.tool_layer.panel('industry', turn.query('industry'), {}, SU, host.ui.console)
        self.assertIn('产业面板', panel)
        self.assertIn('折价出售', panel)
        hall_site = next(s for s in self.zhou_sites(host, 'native:farmland')
                         if any(b.site == s.id and b.kind == 'native:town-hall' for b in host.world.buildings.snapshot().instances))
        gold_before_private_on_hall = host.world.buildings.demand_preview(ZHOU)['outputs'].get('native:gold', 0)
        second = turn.submit('build_industry', {'kind': 'native:farm', 'x': hall_site.position[0], 'y': hall_site.position[1]})
        self.assertTrue(second['ok'], second)
        host.cycle()
        self.assertEqual(host.world.buildings.demand_preview(ZHOU)['outputs']['native:gold'], gold_before_private_on_hall + 1)

    def test_primary_industry_sells_at_market_pays_tax_and_counts_in_gdp(self):
        host = self.start()
        self.grant(host)
        site = next(s for s in self.zhou_sites(host, 'native:gold') if self.empty(s, host))
        turn = self.turn(host)
        built = turn.submit('build_industry', {'kind': '黄金矿场', 'x': site.position[0], 'y': site.position[1]})
        self.assertTrue(built['ok'], built)
        building = built['data']['id']
        host.cycle()
        self.assertTrue(host.world.buildings.private_holdings(SU)[0]['completed'])
        gold_before = host.diplomat_call('read', SU)['gold']
        treasury_before = host.world.resources.balance(ZHOU, 'native:gold')
        host.cycle()
        self.assertEqual(host.diplomat_call('read', SU)['gold'], gold_before)
        self.assertEqual(host.diplomat_call('industry_status', SU)['accounts'][ZHOU], 7)
        self.assertEqual(host.world.resources.balance(ZHOU, 'native:gold'), treasury_before + 3)
        status = host.diplomat_call('industry_status', SU)
        last = status['buildings'][0]['last']
        self.assertEqual((last['building'], last['income'], last['tax'], last['gross']), (building, 7, 3, 10.0))
        self.assertEqual(status['totals']['income'], 7)
        self.assertEqual(status['totals']['tax'], 3)
        report = host.world.economy.turns(ZHOU)[-1]
        self.assertAlmostEqual(report.gdp.total, 10.0)
        self.assertAlmostEqual(report.investment.total, 0.0)
        private = host.player(ZHOU).query('private_industry')
        row = next(row for row in private['investors'] if row['diplomat'] == SU)
        self.assertEqual((row['totals']['income'], row['totals']['tax'], row['totals']['output_value']), (7, 3, 10.0))
        text = host.runtime.tool_layer.panel('private_industry', private, {}, ZHOU, host.ui.console)
        self.assertIn('私人产业收入', text)
        self.assertIn('黄金矿场', text)
        self.assertIn('税 3金', text)

    def test_private_factory_buys_materials_uses_host_power_and_splits_output(self):
        host = self.start()
        sites = [s for s in self.zhou_sites(host) if self.empty(s, host)]
        factory_site, power_site = sites[0], sites[1]
        host.world.buildings.seed(power_site.id, 'native:wood-power-plant', completed=True)
        self.grant(host)
        turn = self.turn(host)
        quote = host.world.buildings.private_quote(SU, factory_site.id, 'native:supply-factory')
        built = turn.submit('build_industry', {'kind': '补给厂', 'x': factory_site.position[0], 'y': factory_site.position[1]})
        self.assertTrue(built['ok'], built)
        self.assertEqual(host.diplomat_call('read', SU)['gold'], 200 - quote['price'])
        host.cycle()
        self.assertTrue(host.world.buildings.private_holdings(SU)[0]['completed'])
        host.diplomat_call('fund_industry', SU, 10)
        inventory = host.world.market.inventory
        before = {row.id: row.amount for row in host.world.resources.snapshot(ZHOU)}
        gold_before = host.diplomat_call('read', SU)['gold']
        host.cycle()
        after = {row.id: row.amount for row in host.world.resources.snapshot(ZHOU)}
        self.assertEqual(after['native:food'], before['native:food'])
        self.assertEqual(after['native:ore'], before['native:ore'])
        self.assertEqual(after['native:supply'], before['native:supply'] + 1)
        self.assertEqual(after['native:wood'], before['native:wood'] - 1)
        self.assertEqual(after['native:gold'], before['native:gold'] + 5)
        self.assertEqual(host.diplomat_call('read', SU)['gold'], gold_before)
        trades = [t for t in host.world.market.snapshot().trades if t.period == 1]
        personal = [t for t in trades if t.owner == f'{SU}@{ZHOU}']
        self.assertEqual([(t.side, t.resource, t.quantity) for t in personal],
                         [('buy', 'native:food', 2), ('buy', 'native:ore', 1), ('sell', 'native:supply', 1)])
        for key, opening in inventory.items():
            flow = sum(t.quantity if t.side == 'sell' else -t.quantity for t in trades if t.resource == key)
            self.assertEqual(host.world.market.inventory[key], opening + flow)
        last = host.diplomat_call('industry_status', SU)['buildings'][0]['last']
        self.assertEqual((last['status'], last['phase']), ('running', 'industry'))
        self.assertEqual([tuple(row) for row in last['state_outputs']], [('native:supply', 1)])
        self.assertEqual([tuple(row) for row in last['sold_outputs']], [('native:supply', 1)])
        cost, income = sum(t.gold for t in personal[:2]), personal[2].gold
        self.assertEqual((last['income'], last['tax'], last['cost'], last['profit']), (income, 0, cost, income-cost))
        self.assertEqual(host.diplomat_call('industry_status', SU)['accounts'][ZHOU], 10+income-cost)
        report = host.world.economy.turns(ZHOU)[-1]
        facts = host.world.economy.facts(report.period)
        private_fact = next(row for row in facts if row.fact.id == f'native:building-production/{report.period}/{last["building"]}')
        self.assertEqual(dict(private_fact.fact.outputs)['native:supply'], 2)
        self.assertEqual((report.private_purchases, report.imports, report.exports), (cost, cost, income))
        self.assertEqual(report.gdp.total, report.production.total - report.inputs.total)

    def test_revoke_keeps_estate_blocks_new_build_then_confiscation_takes_it(self):
        host = self.start()
        self.grant(host, deposit=10)
        site = next(s for s in self.zhou_sites(host, 'native:gold') if self.empty(s, host))
        turn = self.turn(host)
        built = turn.submit('build_industry', {'kind': 'native:gold-mine', 'x': site.position[0], 'y': site.position[1]})
        self.assertTrue(built['ok'], built)
        building = built['data']['id']
        host.cycle()
        active = host.diplomat_call('read', SU)['industry']['franchises'][ZHOU]
        self.assertEqual(active['status'], 'active')
        blocked = host.player(ZHOU).submit('court', {'action': 'confiscate_industry', 'diplomat': SU})
        self.assertFalse(blocked['ok'])
        self.assertIn('必须先废除特许经营', blocked['message'])
        gold_before_revoke = host.diplomat_call('read', SU)['gold']
        self.assertTrue(host.player(ZHOU).submit('court', {'action': 'revoke_franchise', 'diplomat': SU})['ok'])
        self.assertEqual(host.diplomat_call('read', SU)['gold'], gold_before_revoke + 10)
        self.assertEqual([row['id'] for row in host.world.buildings.private_holdings(SU)], [building])
        with self.assertRaises(ValueError):
            host.diplomat_call('build_industry', SU, 'native:gold-mine', None, site.position[0], site.position[1])
        before_confiscate = host.diplomat_call('read', SU)['gold']
        result = host.player(ZHOU).submit('court', {'action': 'confiscate_industry', 'diplomat': SU})
        self.assertTrue(result['ok'], result)
        self.assertEqual((result['data']['count'], result['data']['buildings']), (1, [building]))
        self.assertEqual(host.world.buildings.private_holdings(SU), ())
        self.assertIsNone(host.world.buildings.investor_of(building))
        self.assertEqual(host.diplomat_call('read', SU)['gold'], before_confiscate)
        self.assertEqual(host.diplomat_call('read', SU)['industry']['capital'], {})
        self.assertTrue(host.world.buildings.demolition_quote(ZHOU, building)['available'])

    def test_sale_offer_accept_and_decline(self):
        host = self.start()
        self.grant(host)
        site = next(s for s in self.zhou_sites(host, 'native:farmland') if self.empty(s, host))
        turn = self.turn(host)
        first = turn.submit('build_industry', {'kind': 'native:farm', 'x': site.position[0], 'y': site.position[1]})
        self.assertTrue(first['ok'], first)
        building = first['data']['id']
        early = turn.submit('request_industry_sale', {'building': building})
        self.assertFalse(early['ok'])
        host.cycle()
        turn = self.turn(host)
        status = turn.query('industry')
        view = next(row for row in status['buildings'] if row['id'] == building)
        costs = host.world.buildings.private_replacement(building)
        value = sum(row.value for row in host.world.runtime.object_call(host.world, 'economy:valuation', 'quote', costs, 'mid'))
        self.assertEqual(view['sale_price'], floor(value / 2 + 1e-9))
        self.assertEqual(view['capital'], first['data']['price'])
        offered = turn.submit('request_industry_sale', {'building': building})
        self.assertTrue(offered['ok'], offered)
        self.assertEqual(offered['data']['price'], view['sale_price'])
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            self.assertEqual(GameHost.load(path, host.cfg).diplomat_call('industry_status', SU),
                             host.diplomat_call('industry_status', SU))
        gold_before, treasury_before = host.diplomat_call('read', SU)['gold'], host.world.resources.balance(ZHOU, 'native:gold')
        accepted = host.player(ZHOU).submit('court', {'action': 'accept_sale', 'diplomat': SU, 'building': building})
        self.assertTrue(accepted['ok'], accepted)
        self.assertEqual(host.diplomat_call('read', SU)['gold'], gold_before)
        self.assertEqual(host.diplomat_call('industry_status', SU)['accounts'][ZHOU], view['sale_price'])
        self.assertEqual(host.world.resources.balance(ZHOU, 'native:gold'), treasury_before - view['sale_price'])
        self.assertEqual(host.world.buildings.private_holdings(SU), ())
        self.assertIsNone(host.world.buildings.investor_of(building))
        self.assertTrue(any(key == 'native:gold' and amount >= 20 for key, amount in host.world.buildings.replacement_costs(ZHOU)))
        self.assertTrue(any(instance.id == building for instance in host.world.buildings.instances()))

        host.cycle()
        turn = self.turn(host)
        second_site = next(s for s in self.zhou_sites(host, 'native:farmland') if s.id != site.id and self.empty(s, host))
        second = turn.submit('build_industry', {'kind': 'native:farm', 'x': second_site.position[0], 'y': second_site.position[1]})
        self.assertTrue(second['ok'], second)
        building2 = second['data']['id']
        host.cycle()
        turn = self.turn(host)
        offer2 = turn.submit('request_industry_sale', {'building': building2})
        self.assertTrue(offer2['ok'], offer2)
        declined = host.player(ZHOU).submit('court', {'action': 'decline_sale', 'diplomat': SU, 'building': building2})
        self.assertTrue(declined['ok'], declined)
        self.assertEqual([row['id'] for row in host.world.buildings.private_holdings(SU)], [building2])
        self.assertEqual(host.diplomat_call('industry_status', SU)['pending_sales'], [])

    def test_demolish_private_industry_refunds_only_unfinished_half(self):
        host = self.start()
        self.grant(host)
        site = next(s for s in self.zhou_sites(host, 'native:farmland') if self.empty(s, host))
        turn = self.turn(host)
        built = turn.submit('build_industry', {'kind': 'native:farm', 'x': site.position[0], 'y': site.position[1]})
        self.assertTrue(built['ok'], built)
        building, price = built['data']['id'], built['data']['price']
        gold_before = host.diplomat_call('read', SU)['gold']
        demolished = turn.submit('demolish_industry', {'id': building})
        self.assertTrue(demolished['ok'], demolished)
        self.assertEqual(demolished['data']['refund'], price // 2)
        self.assertEqual(host.diplomat_call('read', SU)['gold'], gold_before)
        self.assertEqual(host.diplomat_call('industry_status', SU)['accounts'][ZHOU], price // 2)
        self.assertEqual(host.world.buildings.private_holdings(SU), ())
        self.assertEqual(host.diplomat_call('read', SU)['industry']['capital'], {})
        host.cycle()
        turn = self.turn(host)
        built = turn.submit('build_industry', {'kind': 'native:farm', 'x': site.position[0], 'y': site.position[1]})
        self.assertTrue(built['ok'], built)
        building = built['data']['id']
        host.cycle()
        turn = self.turn(host)
        gold_before = host.diplomat_call('read', SU)['gold']
        demolished = turn.submit('demolish_industry', {'id': building})
        self.assertTrue(demolished['ok'], demolished)
        self.assertEqual(demolished['data']['refund'], 0)
        self.assertEqual(host.diplomat_call('read', SU)['gold'], gold_before)
        self.assertEqual(host.world.buildings.private_holdings(SU), ())

    def test_territory_transfer_confiscates_without_franchise_but_keeps_with_franchise(self):
        host = self.start()
        self.grant(host)
        site = next(s for s in self.zhou_sites(host, 'native:gold') if self.empty(s, host))
        turn = self.turn(host)
        built = turn.submit('build_industry', {'kind': 'native:gold-mine', 'x': site.position[0], 'y': site.position[1]})
        self.assertTrue(built['ok'], built)
        building = built['data']['id']
        host.cycle()
        host.world.territory.transfer(site.id, QIN)
        host.diplomat_call('reconcile_industry')
        self.assertEqual(host.world.buildings.private_holdings(SU), ())
        self.assertIsNone(host.world.buildings.investor_of(building))
        self.assertEqual(host.world.buildings.site(site.id).owner, QIN)

        host2 = self.start()
        self.grant(host2)
        site2 = next(s for s in self.zhou_sites(host2, 'native:gold') if self.empty(s, host2))
        turn2 = self.turn(host2)
        built2 = turn2.submit('build_industry', {'kind': 'native:gold-mine', 'x': site2.position[0], 'y': site2.position[1]})
        self.assertTrue(built2['ok'], built2)
        building2 = built2['data']['id']
        host2.cycle()
        host2.world.diplomats.people[SU]['host'] = QIN
        self.assertEqual(host2.diplomat_call('request_franchise', SU, 0, '秦国的特许')['status'], 'pending')
        self.assertEqual(host2.diplomat_call('accept_franchise', QIN, SU)['status'], 'active')
        host2.world.territory.transfer(site2.id, QIN)
        host2.diplomat_call('reconcile_industry')
        self.assertEqual([row['id'] for row in host2.world.buildings.private_holdings(SU)], [building2])
        self.assertEqual(host2.world.buildings.private_holdings(SU)[0]['host'], QIN)

    def test_active_franchise_grants_host_tile_and_roi_query_same_view(self):
        host = self.start()
        turn = self.turn(host)
        site = next(s for s in self.zhou_sites(host, 'native:wood') if self.empty(s, host))
        x, y = site.position
        args = {'x': x, 'y': y}
        self.assertNotIn('tile', turn.query('panels'))
        self.assertNotIn('building_economics', turn.query('panels'))
        with self.assertRaisesRegex(ValueError, '有效特许经营'):
            turn.query('tile', args)
        with self.assertRaisesRegex(ValueError, '有效特许经营'):
            turn.query('building_economics', {})
        self.assertTrue(turn.submit('request_franchise', {'deposit': 0})['ok'])
        self.assertNotIn('tile', turn.query('panels'))
        self.assertNotIn('building_economics', turn.query('panels'))
        with self.assertRaisesRegex(ValueError, '有效特许经营'):
            turn.query('tile', args)
        granted = host.player(ZHOU).submit('court', {'action': 'accept_franchise', 'diplomat': SU})
        self.assertTrue(granted['ok'], granted)
        self.assertIn('tile', turn.query('panels'))
        self.assertIn('building_economics', turn.query('panels'))
        expected = host.player(ZHOU).query('tile', args)
        got = turn.query('tile', args)
        self.assertEqual(got, expected)
        self.assertIn('resources', got)
        self.assertIn('capacity', got)
        receipt = turn.submit('query', {'panel': 'tile', 'arguments': args})
        self.assertTrue(receipt['ok'], receipt)
        self.assertEqual(receipt['data'], expected)
        rendered = host.runtime.tool_layer.panel('tile', got, args, SU, host.ui.console)
        self.assertIn('资源容量', rendered)
        roi_args = {'kind': 'farm'}
        expected_roi = host.player(ZHOU).query('building_economics', roi_args)
        self.assertEqual(turn.query('building_economics', roi_args), expected_roi)
        roi_receipt = turn.submit('query', {'panel': 'building_economics', 'arguments': roi_args})
        self.assertTrue(roi_receipt['ok'], roi_receipt)
        self.assertEqual(roi_receipt['data'], expected_roi)
        rendered_roi = host.runtime.tool_layer.receipt('building_economics', roi_args, roi_receipt, SU, host.ui.console)
        self.assertIn('回本', rendered_roi)
        revoked = host.player(ZHOU).submit('court', {'action': 'revoke_franchise', 'diplomat': SU})
        self.assertTrue(revoked['ok'], revoked)
        self.assertNotIn('tile', turn.query('panels'))
        self.assertNotIn('building_economics', turn.query('panels'))
        with self.assertRaisesRegex(ValueError, '有效特许经营'):
            turn.query('tile', args)
        with self.assertRaisesRegex(ValueError, '有效特许经营'):
            turn.query('building_economics', roi_args)

    def build(self, host, kind, resource=None, ident=SU):
        site = next(s for s in self.zhou_sites(host, resource) if self.empty(s, host))
        return host.diplomat_call('build_industry', ident, 'native:' + kind, site.id)

    def test_opt_in_schema_guide_rules_and_strict_dependencies(self):
        from engine.config import ConfigError
        from engine.runtime import ModError
        import json
        host = self.start()
        with self.assertRaises(ConfigError):
            GameHost.prepare({**config(), 'dlc':['franchise']})
        base = GameHost.new(config())
        turn = self.turn(base)
        self.assertNotIn('request_franchise', turn.tools)
        self.assertNotIn('industry', turn.query('panels'))
        with self.assertRaises(ValueError):
            turn.query('industry')
        for obj in (base.runtime.schemas(), turn.query('manual'), turn.query('guide'),
                    base.runtime.rule_sections(), turn.observe()['facts']):
            self.assertNotRegex(json.dumps(obj, ensure_ascii=False, default=str), '特许经营|私人产业|private_industry|request_franchise')
        self.assertNotIn('private_industry', base.runtime.tool_layer._panels)
        self.assertNotIn('industry', base.runtime.tool_layer._panels)
        self.assertIn('特许经营', self.turn(host).query('guide'))
        self.assertIn('private_industry', host.runtime.panel_map)
        manifest = host.runtime.dependency_manifest()
        self.assertIn('native:diplomats', next(m for m in manifest['mods'] if m['id']=='native:franchise')['requires'])
        with self.assertRaises(ModError):
            base.session.restore(host.to_save())
        saved = host.to_save()
        saved['dependencies']['mods'][0]['version'] = 'unknown'
        with self.assertRaises(ModError):
            GameHost(GameHost.prepare(host.cfg)).session.restore(saved)

    def test_deposit_as_liability_and_overdraft_refund(self):
        host = self.start()
        res = host.world.resources
        start = res.balance(ZHOU,'native:gold')
        host.diplomat_call('request_franchise', SU, 40)
        self.assertEqual(res.balance(ZHOU,'native:gold'), start)
        host.diplomat_call('accept_franchise', ZHOU, SU)
        self.assertEqual(res.balance(ZHOU,'native:gold'), start + 40)
        host.cycle()
        row = host.world.economy.turns(ZHOU)[-1]
        self.assertEqual((row.liabilities, row.franchise_deposits, row.industry_tax, row.gdp.total), (40,40,0,0))
        self.assertEqual(row.total_assets.total - row.net_assets.total, 40)
        res.consume(ZHOU,'native:gold',start + 37)
        host.diplomat_call('revoke_franchise', ZHOU, SU)
        self.assertEqual(res.balance(ZHOU,'native:gold'), -37)
        self.assertEqual(host.diplomat_call('read',SU)['gold'], 200)
        host.cycle()
        self.assertEqual(host.world.economy.turns(ZHOU)[-1].liabilities, 0)

    def test_remote_management_blocked_local_reinvestment_and_collection(self):
        host = self.start()
        self.grant(host)
        turn = self.turn(host)
        self.assertTrue(turn.submit('fund_industry', {'amount': 80})['ok'])
        built = self.build(host,'farm','native:farmland')
        self.assertEqual(built['gold'],120)
        host.cycle()
        ident = built['id']
        self.assertTrue(self.turn(host).submit('collect_industry', {'amount': 1})['ok'])
        before = host.diplomat_call('industry_status', SU)
        self.assertEqual(before['gold'],121)
        self.assertEqual(before['accounts'][ZHOU],79-built['price'])
        host.diplomat_call('request_industry_sale', SU, ident)
        host.diplomat_call('travel', SU, QIN, 'walk')
        self.assertFalse(host.diplomat_call('industry_status', SU)['pending_sales'])
        for method, args in [('request_franchise',(0,)), ('fund_industry',(1,)), ('collect_industry',(1,)),
                             ('demolish_industry',(ident,)), ('request_industry_sale',(ident,)),
                             ('build_industry',('native:farm',built['site']))]:
            with self.subTest(method=method), self.assertRaises(ValueError):
                host.diplomat_call(method, SU, *args)
        host.cycle()
        self.assertTrue(any(t.owner==f'{SU}@{ZHOU}' for t in host.world.market.snapshot().trades))
        self.assertEqual(host.diplomat_call('read',SU)['gold'],121)
        self.assertEqual(host.diplomat_call('industry_status',SU)['buildings'][0]['last']['status'],'running')

    def test_factory_power_and_complete_recipe_are_required(self):
        host = self.start()
        self.grant(host)
        self.build(host,'supply-factory')
        host.diplomat_call('fund_industry',SU,4)
        host.cycle()
        before = host.world.resources.balance(ZHOU,'native:supply')
        host.cycle()
        def verify(status):
            panel = host.diplomat_call('industry_status',SU)
            self.assertEqual(panel['buildings'][0]['last']['status'],status)
            self.assertEqual(panel['accounts'][ZHOU],4)
            self.assertFalse(any(t.owner==f'{SU}@{ZHOU}' for t in host.world.market.snapshot().trades))
            self.assertEqual(host.world.resources.balance(ZHOU,'native:supply'),before)
        verify('energy-shortage')
        power = next(s for s in self.zhou_sites(host) if self.empty(s,host))
        host.world.buildings.seed(power.id,'native:wood-power-plant')
        host.cycle()
        verify('insufficient-funds')
        real = host.world.market._quote
        def reject_ore(resource, quantity, side, owner, *rest):
            if resource == 'native:ore' and owner == f'{SU}@{ZHOU}':
                raise ValueError('second leg unavailable')
            return real(resource,quantity,side,owner,*rest)
        with patch.object(host.world.market,'_quote',side_effect=reject_ore):
            host.cycle()
        verify('market-unavailable')

    def test_revocation_survives_settlements_and_transfer_is_building_specific(self):
        host = self.start()
        self.grant(host)
        built = self.build(host,'gold-mine','native:gold')
        host.cycle()
        host.diplomat_call('revoke_franchise',ZHOU,SU)
        host.cycle()
        self.assertEqual(host.diplomat_call('industry_status',SU)['accounts'][ZHOU],7)
        host.world.diplomats.people[SU]['host'] = QIN
        self.grant(host,host_id=QIN)
        site = next(s for s in self.zhou_sites(host) if self.empty(s,host))
        host.world.territory.transfer(site.id,QIN)
        host.world.diplomats.people[SU]['gold'] += 300
        second = host.diplomat_call('build_industry',SU,'native:supply-factory',site.id)
        host.world.territory.transfer(site.id,ZHOU)
        host.diplomat_call('reconcile_industry')
        self.assertIsNone(host.world.buildings.investor_of(second['id']))
        self.assertEqual(host.world.buildings.investor_of(built['id']),SU)

    def test_extinction_escrow_accounts_and_private_loot_notice(self):
        host = self.start()
        self.grant(host,deposit=25)
        host.diplomat_call('fund_industry',SU,40)
        host.diplomat_call('fund_industry',ZHANG,17)
        host.diplomat_call('request_franchise',ZHANG,15)
        host.world.diplomats.people[SU]['host'] = QIN
        self.grant(host,host_id=QIN)
        for site in self.zhou_sites(host):
            if host.world.buildings.has_role(site.id,'capital'):
                host.world.territory.transfer(site.id,QIN)
        # Settle the complete world without scheduling the now-displaced court.
        result = host.world.resolve_turn()
        self.assertEqual(result['captors'][ZHOU],QIN)
        su = host.diplomat_call('industry_status', SU)
        self.assertEqual((su['gold'],su['accounts'][QIN],su['deposit_losses'][ZHOU]),(135,40,25))
        zhang = host.diplomat_call('industry_status',ZHANG)
        self.assertEqual((zhang['gold'],zhang['accounts']), (183,{}))
        loot = [e for e in host.world.intelligence.events(QIN) if e.kind=='conquest-loot']
        self.assertEqual((len(loot),loot[0].period,loot[0].details['seized_cash']),(1,1,17))
        self.assertEqual(loot[0].details['resources']['native:gold'],1525)
        self.assertIn('没收属地余额 17 金',loot[0].text)
        self.assertEqual(host.world.resources.balance(ZHOU,'native:gold'),0)

    def test_investment_and_publication_survive_full_turns_and_reload(self):
        host = self.start()
        self.grant(host,deposit=10)
        before = host.world.buildings.replacement_costs(ZHOU)
        price = self.build(host,'gold-mine','native:gold')['price']
        host.cycle()
        first = host.world.economy.turns(ZHOU)[-1]
        self.assertEqual((first.private_investment.total,first.spending.total,first.investment.total),(price,0,0))
        self.assertEqual(host.world.buildings.replacement_costs(ZHOU),before)
        for _ in range(9):host.cycle()
        report = host.world.economy.reports(ZHOU)[-1]
        self.assertEqual((report.private_investment.total,report.franchise_deposits,report.industry_tax),(price,10,27))
        self.assertAlmostEqual(report.domestic_assets.total,report.net_assets.total+report.private_assets.total+63)
        self.assertEqual(report.private_cash,63)
        self.assertEqual(host.diplomat_call('industry_status',SU)['cumulative']['profit'],63)
        loaded = GameHost(GameHost.prepare(host.cfg))
        loaded.session.restore(host.to_save())
        self.assertEqual(loaded.to_save(),host.to_save())
