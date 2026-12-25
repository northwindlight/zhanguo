"""Restore legacy design constraints through public facts, without real saves/models."""
from copy import deepcopy
from dataclasses import replace
from clients.model_view import model_view_for
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from host import GameHost
from presentation.console import ConsoleUI
from tests import test_world_domains as fixtures
Q,C,Z=fixtures.Q,fixtures.C,fixtures.Z


class TestUIRegressions(unittest.TestCase):
    def host(self):
        return GameHost.new({'map_size':12,'seed':17,'nations':[{'id':Q,'name':'秦'},{'id':C,'name':'楚'}]})

    def present(self,h,action,args=None):
        player=h.player(Q);h.ui.console.remember(player.observe())
        if action=='countries':
            # 组合工具 foreign 已接管国家列表，面板成文仍按 countries 渲染。
            receipt={'ok':True,'status':'effective','code':None,'message':'','action':action,
                     'data':player.call_api('native:intelligence','countries')}
        else:
            receipt=player.submit(action,args or {})
        return h.ui.console.action(h.clock(),Q,action,args or {},receipt,{Q:'秦',C:'楚'})

    def test_market_receipt_gives_equilibrium_tone_and_large_order_trial(self):
        """旧版行情行：现价/均衡/贵贱 + 大单试算；只给现价，模型只能猜贵贱。"""
        h=self.host();text=self.present(h,'market')
        self.assertIn('均衡',text)
        self.assertIn('卖50≈',text)
        self.assertTrue(any(word in text for word in ('贵','贱','平')))

    def test_bank_receipt_states_the_credit_formula_rates_and_term(self):
        """借贷欲望低不是模型笨：状态里只有一个额度数字，没有 GDP×5、利率和期限。"""
        h=self.host();text=self.present(h,'bank')
        self.assertIn('信用额度',text)
        self.assertIn('期限5回合',text)
        self.assertIn('贷款',text)

    def test_army_line_reports_per_unit_reach(self):
        h=self.host();x,y=h.player(Q).query('land')[0]['tile']['position']
        h.world.units.spawn(Q,'native:infantry',x,y)
        self.assertIn('本回合可及',self.present(h,'army'))

    def test_state_facts_carry_flows_reach_and_bank_terms(self):
        h=self.host();x,y=h.player(Q).query('land')[0]['tile']['position']
        h.world.units.spawn(Q,'native:infantry',x,y)
        for _ in range(2):h.cycle()
        facts=h.player(Q).observe()['facts']
        self.assertTrue(facts['frontier']['units'])
        self.assertIn('outputs',facts['econ']['latest_flows'])
        self.assertIn('gdp',facts['bank'])
        self.assertIn('loan_rate',facts['bank'])

    def test_model_briefing_shows_published_report_with_window_and_growth(self):
        h=self.host();player=h.player(Q);view=model_view_for(h.ui, {})
        observation=player.observe()
        self.assertIsNone(observation['facts']['econ']['latest_report'])
        text,_=view.state(observation,[])
        self.assertIn('尚无已发布报表',text)
        for _ in range(21):h.world.resolve_turn()
        observation=player.observe()
        report=observation['facts']['econ']['latest_report']
        self.assertEqual((report['start'],report['end']),(10,19))
        self.assertEqual(observation['facts']['econ']['latest_turn']['period'],20)
        receipt=player.submit('query',{'panel':'report'})
        self.assertEqual(receipt['data'],[report])
        full_report=view.receipt(receipt,{'panel':'report'})
        text,_=view.state(observation,[])
        self.assertIn(full_report,text)
        self.assertIn('GDP增长',text)
        self.assertIn('投资增长',text)
        # 即使其他章节超预算，正式财政报告也不能被整节裁掉。
        constrained=view.briefing_text(observation,[],view.dashboard(observation),lambda text:False)
        self.assertIn(full_report,constrained)

    def test_evaluation_ranking_is_absent_from_player_rules_and_manual(self):
        h=self.host();player=h.player(Q)
        rules=player.rules('all')
        manual=player.submit('query',{'panel':'manual','doc':'manual'})
        self.assertTrue(manual['ok'],manual)
        text=json.dumps([rules,manual],ensure_ascii=False)
        for phrase in ('消费指标与终局','总消费降序排名','settlement.py'):
            self.assertNotIn(phrase,text)

    def test_same_plan_text_does_not_renew_itself(self):
        """同一份国策再交一遍不该重置「制定于」（模型常为保险重复提交）。"""
        h=self.host();text='经济：先铺采集与能源；军事：守土；情报：按需；外交：中立。'
        first=h.world.government.plan(Q,text)
        h.world.government.advance()
        second=h.world.government.plan(Q,text)
        self.assertEqual(first.period,second.period)
        self.assertNotIn('valid_until',h.world.government.to_save()['plans'][0])

    def test_news_does_not_replay_this_turns_own_action_receipts(self):
        """模型手里已有本回合回执；news 再抄一遍国策全文就是白付一次长文。"""
        ui=self.host().ui.console;ui._period=5
        rows=[{'id':1,'period':5,'kind':'action','position':None,'text':'提交国策：全文','details':{'source':'action_receipt'}},
              {'id':2,'period':4,'kind':'action','position':None,'text':'售出 木头×1','details':{'source':'action_receipt'}}]
        text=ui.receipt_body('news',{}, {'ok':True,'data':rows,'message':'','action':'news'}, None)
        self.assertNotIn('提交国策',text);self.assertIn('售出 木头×1',text)

    def test_news_receipt_keeps_latest_and_counts_the_rest(self):
        """十期近讯一次七十多条——旧版只给最近十条，多的收成一行计数。"""
        ui=self.host().ui.console
        rows=[{'id':i,'period':i,'kind':'action','position':None,'text':f'事件{i}'} for i in range(30)]
        text=ui.receipt_body('news',{}, {'ok':True,'data':rows,'message':'','action':'news'}, None)
        self.assertIn('事件29',text)
        self.assertNotIn('事件0',text)
        self.assertIn('更早 18 条',text)

    def test_public_queries_use_prose_without_changing_public_data(self):
        h=self.host();before=h.runtime.save_mod_state(h.world)
        for action in ('view','nation','nations','government','terrain_catalog','frontier','dispatches'):
            text=self.present(h,action)
            for field in ('visible_unowned：','build_penalty：','extinction_reason：','summaries：','nation：'):
                self.assertNotIn(field,text)
            self.assertNotIn('· ·',text)
        self.assertEqual(before,h.runtime.save_mod_state(h.world))

    def test_army_puts_own_units_before_foreign_and_summarizes_guards(self):
        h=self.host();tile=h.player(Q).query('land')[0]['tile'];x,y=tile['position']
        for _ in range(15):h.world.units.spawn(C,'native:infantry',x,y)
        h.world.units.spawn(Q,'native:infantry',x,y,turn=h.clock(),newborn=True)
        full=self.present(h,'army');preview=h.ui.console.preview(full)
        self.assertIn('秦 步兵#1',preview);self.assertIn('新兵，本回合不可行动',preview)
        self.assertLess(full.index('秦 步兵#1'),full.index('楚 步兵#1'))
        self.assertNotIn('野人 步兵#',full)
        self.assertIn('另有野人守军',full)
        self.assertIn('位置：',full)
        self.assertNotIn('位置见文字地图',full)

    def test_army_ready_and_moved_are_distinct(self):
        h=self.host();x,y=h.player(Q).query('land')[0]['tile']['position']
        unit=h.world.units.spawn(Q,'native:infantry',x,y)
        self.assertIn('可行动',self.present(h,'army'))
        unit.update(moved_turn=h.clock())
        self.assertIn('本回合已行动',self.present(h,'army'))

    def test_map_contains_coordinates_owner_hall_and_army_and_no_fog_leak(self):
        h=self.host();obs=h.player(Q).observe();x,y=obs['facts']['land'][0]['tile']['position']
        h.world.units.spawn(Q,'native:infantry',x,y);obs=h.player(Q).observe()
        obs['facts']['army'].append({'owner':'secret:owner','id':888,'kind':'secret:unit','x':999,'y':999,'hp':100})
        before=deepcopy(obs);text=h.ui.map_text(obs)
        for value in ('y\\x','A=秦','厅×1','步1',f'({x},{y})'):self.assertIn(value,text)
        self.assertNotIn('secret:',text);self.assertNotIn('888',text)
        self.assertEqual(before,obs)
        ui=model_view_for(h.ui, {'vision':True});_,image=ui.map_context(obs)
        self.assertIn('步1',image['fallback'])
        self.assertIn('y\\x',image['fallback'])

    def test_real_castle_levels_visible_in_tile_and_land(self):
        h=self.host();tile=h.player(Q).query('land')[0]['tile'];x,y=tile['position']
        h.world.buildings.seed(tile['id'],'native:castle',count=3)
        for action,args in (('tile',{'x':x,'y':y}),('land',{}),('building_sites',{})):
            text=self.present(h,action,args)
            self.assertIn('城堡 L3',text)
            self.assertNotIn('城堡×3',text)

    def test_land_order_core_garrison_and_pagination(self):
        h=self.host();p=h.player(Q);tile=next(t['tile'] for t in p.query('land') if dict(t['resources']).get('native:wood',0)>0)
        x,y=tile['position'];h.world.units.spawn(Q,'native:infantry',x,y)
        self.assertTrue(p.submit('build',{'x':x,'y':y,'kind':'native:lumber-camp'})['ok'])
        text=self.present(h,'land')
        for value in ('核心属秦','本回合已下单','驻军步兵#1','在建 林场×1'):self.assertIn(value,text)
        text=self.present(h,'land',{'offset':1,'limit':1})
        self.assertIn('本次列出1块',text);self.assertIn('全国共5块',text)
        self.assertNotIn('国土 1 块',text)

    def test_unit_catalog_explains_cavalry_terrain_costs(self):
        text=self.present(self.host(),'unit_catalog')
        cavalry=next(line for line in text.splitlines() if line.startswith('骑兵'))
        for value in ('移动2','森林 2','山地 2','每步取起终两格较大值'):self.assertIn(value,cavalry)

    def test_government_preserves_current_plan_without_replaying_summaries(self):
        h=self.host();p=h.player(Q);p.submit('plan',{'text':'持续保障粮食与补给'})
        p.submit('end_turn',{'summary':'历史流水不该出现在当前国策查询'})
        text=self.present(h,'government')
        self.assertIn('持续保障粮食与补给',text);self.assertIn('国策制定于第0回合｜有效',text)
        self.assertNotIn('有效至',text)
        self.assertNotIn('历史流水不该',text)

    def test_pending_dispatch_is_readable_before_and_after_dispatch(self):
        h=self.host();p=h.player(Q)
        self.assertTrue(p.submit('intelligence', {'action': 'send_letter', 'target':C,'text':'会盟请回复'})['ok'])
        text=self.present(h,'dispatches')
        for value in ('信件 → 楚','会盟请回复','送达','费用'):self.assertIn(value,text)
        for value in ('submitted：','arrive：','fee：'):self.assertNotIn(value,text)

    def test_treaty_direction_is_public_and_rendered(self):
        h=self.host();w=h.world
        w.diplomacy.seed_pact('guarantee',Q,C)
        text=self.present(h,'countries');self.assertIn('保障人：秦；受保护方：楚',text)
        row=h.player(C).call_api('native:intelligence','countries')[0]
        self.assertIn({'kind':'guarantee','direction':'incoming'},row['treaties'])
        w.diplomacy.seed_pact('defense',Q,C)
        self.assertIn('共同防御',self.present(h,'countries'))

    def test_latest_arrival_precedes_old_long_report_even_with_lower_dispatch_id(self):
        ui=ConsoleUI({},tool_layer=self.host().ui.console.tool_layer);names={Q:'秦',C:'楚'}
        old={'id':10,'source':C,'target':Q,'kind':'letter','sampled':0,'payload':{'text':'旧信\n'*40}}
        new={**old,'id':2,'sampled':1,'payload':{'text':'迟到但刚收到的重要新信'}}
        rows=[old,new];before=deepcopy(rows)
        full=ui.action(1,Q,'intel',{}, {'ok':True,'data':rows},names)
        preview=ui.preview(full)
        self.assertIn('迟到但刚收到的重要新信',preview)
        self.assertLess(full.index('重要新信'),full.index('旧信'))
        self.assertEqual(rows,before)

    def test_purchased_report_visible_in_bank_and_trend_is_latest_first(self):
        f=fixtures.TestWorldDomains();w=f.world();f.site(w,'scenario:q-site',Q,1,1);f.site(w,'scenario:c-site',C,6,6)
        # Produce enough real periods to publish reports, without any model backend.
        for _ in range(21):f.cycle(w)
        p=w.runtime.player(w,Q);purchase=p.submit('economy', {'action': 'buy_report', 'target':C})
        self.assertTrue(purchase['ok'],purchase)
        ui=ConsoleUI({},tool_layer=w.runtime.tool_layer);ui.remember(p.observe());names={Q:'秦',C:'楚'}
        bank=ui.action(21,Q,'bank',{},p.submit('bank'),names)
        self.assertIn('已购买楚第21期报表',bank);self.assertIn('GDP',bank)
        bought=ui.action(21,Q,'buy_report',{'target':C},purchase,names)
        self.assertIn('已购买楚第21期报表',bought);self.assertIn('GDP',bought)
        report=p.submit('report',{'all':True});text=ui.action(21,Q,'report',{'all':True},report,names)
        rows=report['data'];self.assertGreaterEqual(len(rows),2)
        self.assertEqual(len(text.splitlines()),len(rows)+1)
        self.assertIn(str(max(r['end'] for r in rows)),text.splitlines()[1])

    def threat_world(self,enemy_x=2,blocked=False):
        f=fixtures.TestWorldDomains();w=f.world();f.site(w,'scenario:q-site',Q,1,1);f.site(w,'scenario:c-site',C,enemy_x,1)
        if blocked:
            for y in range(8):f.site(w,f'scenario:wall-{y}',Z,2,y,hall=y==0)
        f.declare(w)
        return f,w

    def test_hall_alert_requires_actual_ready_visible_enemy_and_unguarded_hall(self):
        f,w=self.threat_world();period=w.government.period()
        enemy=w.units.spawn(C,'native:infantry',2,1)
        p=w.runtime.player(w,Q);before=f.save(w)
        warnings=p.query('frontier')['capital_warning']
        self.assertEqual(warnings[0]['position'],[1,1]);self.assertEqual(warnings[0]['enemies'][0]['id'],enemy.id)
        self.assertEqual(f.save(w),before)
        enemy.update(born_turn=period);self.assertEqual(p.query('frontier')['capital_warning'],[])
        enemy.update(born_turn=-1,moved_turn=period);self.assertEqual(p.query('frontier')['capital_warning'],[])
        enemy.update(moved_turn=-1)
        w.units.spawn(Q,'native:infantry',1,1)
        self.assertEqual(p.query('frontier')['capital_warning'],[])

    def test_hall_alert_respects_real_blocking_and_never_uses_straight_line_range(self):
        f,w=self.threat_world(enemy_x=3,blocked=True)
        # A full neutral wall blocks every route; the city remains within cavalry's geometric range.
        w.units.spawn(C,'native:cavalry',3,1)
        p=w.runtime.player(w,Q)
        self.assertEqual(p.query('frontier')['capital_warning'],[])

    def test_hall_alert_does_not_depend_on_an_unseen_route_corner(self):
        fixture = fixtures.TestWorldDomains()
        world = fixture.world()
        fixture.site(world, 'scenario:view', Q, 1, 5)
        fixture.site(world, 'scenario:capital', Q, 4, 3)
        fixture.site(world, 'scenario:enemy-capital', C, 6, 6)
        fixture.site(world, 'scenario:neutral-blocker', Z, 3, 4)
        fixture.declare(world, Q, C)

        def terrain(point, kind):
            cell = world.territory.cell(*point)
            world.territory._cells[point] = replace(cell, tile=replace(cell.tile, terrain=kind))

        for x in range(2, 5):
            for y in range(2, 6):
                terrain((x, y), 'native:plain')
        world.military.seed(C, 'native:cavalry', 2, 4)
        player = world.runtime.player(world, Q)
        before = player.observe()['facts']
        self.assertIn([2, 4], [tile['position'] for tile in before['view']])
        self.assertNotIn([2, 3], [tile['position'] for tile in before['view']])
        self.assertIn([4, 3], [row['position'] for row in before['frontier']['capital_warning']])
        # The enemy's only possible route runs diagonally past the hidden corner.
        terrain((2, 3), 'native:high-mountain')
        self.assertEqual(player.observe()['facts'], before)
        terrain((3, 3), 'native:high-mountain')
        self.assertNotIn([4, 3], [row['position'] for row in player.query('frontier')['capital_warning']])

    def test_truce_rows_render_from_the_engine_snapshot_shape(self):
        """引擎快照的 truces 是 {'a','b','until'}；按元组取值会抛错并掉进字段倾倒。"""
        ui=self.host().ui.console;ui._names={Q:'秦',C:'楚'}
        snap={'alliances':[],'pacts':[],'wars':[],'truces':[{'a':'nation/'+Q,'b':'nation/'+C,'until':101}],
              'offers':[],'votes':[],'pending':[],'results':[]}
        text=ui.receipt_body('diplomacy',{}, {'ok':True,'data':snap,'message':'','action':'diplomacy'}, Q)
        self.assertIn('秦 与 楚｜休战至第101期',text)
        self.assertNotIn('甲方：',text)

    def test_dashboard_uses_exact_public_alerts_without_geometry_fallback(self):
        h=self.host();obs=h.player(Q).observe()
        supplied=[{'position':[1,1],'name':'守城验收','enemies':[]}]
        obs['facts']['frontier']['capital_warning']=supplied
        ui=model_view_for(h.ui, {});self.assertEqual(ui.dashboard(obs)['capital_warning'],supplied)
        del obs['facts']['frontier']['capital_warning']
        self.assertEqual(ui.dashboard(obs)['capital_warning'],[])

    def test_hall_alert_is_visible_before_long_destination_tables(self):
        ui=self.host().ui.console;destinations=[[x,y] for x in range(20) for y in range(20)]
        data={'visible_unowned':400,'reachable':destinations,'frontier':destinations,
              'capital_warning':[{'position':[1,1],'name':'险城',
                  'enemies':[{'owner':C,'id':2,'kind':'native:cavalry','position':[2,1]}]}]}
        output=ui.action(0,Q,'frontier',{}, {'ok':True,'data':data},{Q:'秦',C:'楚'})
        preview=ui.preview(output)
        self.assertIn('国祚警报',preview);self.assertIn('险城',preview);self.assertIn('楚 骑兵#2',preview)

    def test_occupation_contains_major_structured_facts_and_survives_routine_news(self):
        f,w=self.threat_world();w.units.spawn(Q,'native:infantry',2,1)
        p=w.runtime.player(w,Q);receipt=p.submit('military', {'action': 'attack', 'ids':[1],'x':2,'y':1});self.assertTrue(receipt['ok'],receipt)
        f.cycle(w)
        occupation=next(e for e in p.events()['items'] if e['kind']=='occupation')
        details=occupation['details']
        self.assertEqual(details['previous_owner'],C);self.assertEqual(details['owner'],Q)
        self.assertEqual(details['town_halls'],1);self.assertEqual(details['core'],C)
        self.assertEqual(details['importance'],'major')
        ui=ConsoleUI({});text=ui.event(occupation,{Q:'秦',C:'楚'})
        for value in ('楚失地','秦得地','核心属楚','市政厅×1'):self.assertIn(value,text)
        h=self.host();obs=h.player(Q).observe();noise=[{'id':occupation['id']+i+1,'period':2,'kind':'action','text':'普通动作'} for i in range(30)]
        text=model_view_for(h.ui, {}).state(obs,[occupation,*noise])[0]
        self.assertIn('秦得地',text)

    def test_occupation_distinguishes_wilderness_from_vacated_former_territory(self):
        for former in (False,True):
            with self.subTest(former=former):
                f,w=self.threat_world()
                if former:
                    f.site(w,'scenario:former',C,5,5)
                    w.territory.transfer('scenario:former',None)
                # Exercise real occupation so pre-claim core isn't replaced by the new core.
                w.military._claim(Q,5,5)
                event=next(e for e in w.military.to_save()['events'] if e['kind']=='occupation')
                self.assertIsNone(event['details']['previous_owner'])
                self.assertEqual(event['details']['previous_core'],C if former else None)
                rendered=ConsoleUI({}).event({**event,'period':0},{Q:'秦',C:'楚'})
                self.assertIn('无主失地' if former else '野地',rendered)
                self.assertNotIn('野地' if former else '无主失地',rendered)
                self.assertIn('秦得地',rendered)

    def test_same_version_save_resumes_identically_after_new_public_queries(self):
        h=self.host();before=h.runtime.save_mod_state(h.world)
        for name in ('frontier','countries','land','view'):self.present(h,name)
        self.assertEqual(h.runtime.save_mod_state(h.world),before)
        with TemporaryDirectory() as directory:
            path=Path(directory)/'session.json';h.save(path)
            restored=GameHost.load(path,h.cfg)
            self.assertEqual(h.to_save(),restored.to_save())
            self.assertEqual(h.player(Q).query('frontier'),restored.player(Q).query('frontier'))


    def test_rejections_show_shortfall_and_site_facts(self):
        """买不起要写差多少；地块造不了要给建筑位、已有建筑和查地块的入口。"""
        ui=ConsoleUI({})
        resource=ui.receipt_body('build',{'kind':'farm'},{'ok':False,'data':{
            'reason':'insufficient_resource','resource':'native:wood','required':15,'available':5}},Q)
        self.assertIn('需要 15',resource);self.assertIn('现有 5',resource);self.assertIn('还差 10',resource)
        market=ui.receipt_body('buy',{'resource':'native:food','quantity':50},{'ok':False,'data':{
            'reason':'market_inventory','resource':'native:food','requested':50,'available':12}},Q)
        self.assertIn('想买 50',market);self.assertIn('还差 38',market)
        site=ui.receipt_body('build',{'kind':'farm'},{'ok':False,'data':{
            'reason':'building_slots','block':'slots','position':[3,4],'kind':'native:farm',
            'occupied':20,'capacity':20,'existing':['native:farm','native:barracks']}},Q)
        self.assertIn('20/20',site);self.assertIn('query(panel=tile',site);self.assertIn('3 4',site)


if __name__=='__main__':unittest.main()
