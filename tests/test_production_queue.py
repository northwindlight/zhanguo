"""Prepaid production must conserve resources, capacity and saved progress."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from host import GameHost
from mods.native.human import HumanAPI
from tests.test_human import config,A,B


class TestConstructionQueue(unittest.TestCase):
    def setUp(self):
        self.cfg=config();self.cfg['experimental_features']={'construction_queue':True}
        self.h=GameHost.new(self.cfg);self.w=self.h.world
        self.site=next(s for s in self.w.buildings.snapshot().sites if s.owner==A)

    def stocks(self):return {s.id:s.amount for s in self.w.resources.snapshot(A)}
    def enqueue(self,kind='castle'):
        # 回合内提交只入队；测试在这里显式跑一次回合末开工，保持原有用例的
        # “提交后立即看到施工”的观察口径。
        order=self.w.buildings.enqueue(A,self.site.id,'native:'+kind)
        self.w.buildings.advance_orders(A)
        return order
    def cycle(self):self.h.cycle(on_human=lambda p:[HumanAPI(self.h).submit(A,'end_turn',{})])
    def reload(self):
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/'queued.json';self.h.save(path);loaded=GameHost.load(path,self.cfg)
        self.assertEqual(loaded.to_save(),self.h.to_save());return loaded

    def test_queue_prepays_once_and_survives_boundary_and_reload(self):
        before=self.stocks();first=self.enqueue();second=self.enqueue()
        self.assertEqual((first['status'],second['status']),('queued','queued'))
        self.assertEqual(before['native:gold']-self.stocks()['native:gold'],150)
        self.assertEqual(dict(self.w.buildings.reserved_costs(A)),{'native:gold':100,'native:wood':20})
        self.cycle();loaded=self.reload();before={s.id:s.amount for s in loaded.world.resources.snapshot(A)}
        receipts=loaded.world.buildings.advance_orders(A)
        self.assertEqual([r.id for r in receipts],[second['id']])
        self.assertEqual({s.id:s.amount for s in loaded.world.resources.snapshot(A)},before)
        self.assertFalse(loaded.world.buildings.reserved_costs(A))
        self.assertEqual(loaded.world.buildings.advance_orders(A),())

    def test_pending_full_refund_started_half_and_completed_zero(self):
        first=self.enqueue();second=self.enqueue();before=self.stocks()
        cancelled=self.w.buildings.cancel_order(A,second['id'])
        self.assertEqual(dict(cancelled.refunds),second['paid'])
        self.assertEqual(self.stocks()['native:gold']-before['native:gold'],100)
        self.assertEqual(dict(self.w.buildings.demolish(A,first['id']).refunds),{'native:gold':25,'native:wood':10})
        self.assertTrue(self.w.buildings.planning(A,self.site.id)['ordered'])
        pending=self.enqueue();self.cycle();self.w.buildings.advance_orders(A);self.cycle()
        self.assertEqual(self.w.buildings.demolish(A,pending['id']).refunds,())

    def test_queue_holds_per_site_and_shared_resource_limits(self):
        self.enqueue('watchtower')
        with self.assertRaises(ValueError):self.enqueue('watchtower')
        from dataclasses import replace
        self.w.buildings._sites[self.site.id]=replace(self.site,resources=(('native:farmland',1),))
        order=self.enqueue('farm')
        self.assertEqual(order['status'],'queued')
        with self.assertRaises(ValueError):self.enqueue('militia-camp')
        self.w.buildings.cancel_order(A,order['id'])
        self.assertEqual(self.enqueue('militia-camp')['status'],'queued')

    def test_loss_of_site_refunds_pending_without_transferring_order(self):
        self.enqueue();pending=self.enqueue();before=self.stocks()
        self.w.territory.transfer(self.site.id,B)
        self.assertEqual(self.stocks()['native:gold']-before['native:gold'],pending['paid']['native:gold'])
        self.assertFalse(self.w.buildings.reserved_costs(A));self.assertFalse(self.w.buildings.snapshot().orders)
        self.assertFalse(any(o['status']=='queued' for o in self.w.buildings.construction_orders(B)))

    def test_castle_dependencies_cannot_be_removed_from_the_middle(self):
        first=self.enqueue();second=self.enqueue();third=self.enqueue()
        with self.assertRaises(ValueError):self.w.buildings.cancel_order(A,second['id'])
        with self.assertRaises(ValueError):self.w.buildings.demolish(A,first['id'])
        self.w.buildings.cancel_order(A,third['id']);self.w.buildings.cancel_order(A,second['id'])
        self.assertEqual(dict(self.w.buildings.demolish(A,first['id']).refunds)['native:gold'],25)

    def test_reads_are_detached_and_malformed_locked_quote_is_rejected(self):
        self.enqueue();pending=self.enqueue();before=self.w.buildings.to_save()
        rows=self.w.buildings.construction_orders(A);rows[0]['paid']['native:gold']=9999
        self.assertEqual(self.w.buildings.to_save(),before)
        bad=deepcopy(before);bad['queued'][0]['costs']['native:gold']+=1
        with self.assertRaises(ValueError):self.w.buildings.restore(bad)
        self.assertEqual(self.w.buildings.to_save(),before)

    def test_public_queue_api_planning_and_automatic_action_boundary(self):
        api=HumanAPI(self.h);point=dict(zip(('x','y'),self.site.position))
        first=api.submit(A,'queue_build',{'kind':'castle',**point})
        second=api.submit(A,'queue_build',{'kind':'castle',**point})
        self.assertTrue(first['ok']);self.assertTrue(second['ok'])
        self.assertTrue(self.h.player(A).call_api('native:buildings','planning',**point,queued=True)['buildings'])
        self.cycle();self.assertEqual(len(self.w.buildings.reserved_costs(A)),2)
        callbacks=[]
        self.h.cycle(on_human=lambda p:[api.submit(A,'end_turn',{})],on_result=lambda *r:callbacks.append(r))
        automatic=[r for r in callbacks if r[3].get('automatic')=='production_queue' and r[0]==A]
        self.assertEqual([(r[0],r[1]) for r in automatic],[(A,'build')])
        self.assertFalse(self.w.buildings.reserved_costs(A))
        self.assertEqual(len([b for b in self.w.buildings.instances(self.site.id) if b.kind=='native:castle']),2)

    def test_prepaid_assets_and_expense_recorded_only_on_start(self):
        self.enqueue();before=self.h.player(A).query('query',{'panel':'econ'})
        self.enqueue();after=self.h.player(A).query('query',{'panel':'econ'})
        self.assertEqual(before['gross_assets'],after['gross_assets'])
        self.assertGreater(after['prepaid']['known'],0)
        self.cycle()
        turn=self.w.economy.turns(A)[-1]
        actual=self.w.economy._value({'native:gold':50,'native:wood':20})
        self.assertEqual(turn.investment,actual)
        self.assertEqual(turn.inventory_assets,self.w.economy._value(
            {s.id:s.amount+dict(self.w.buildings.reserved_costs(A)).get(s.id,0) for s in self.w.resources.snapshot(A)}))

    def test_cancelled_prerequisite_blocks_paid_work_without_losing_it_on_reload(self):
        self.w.buildings.seed(self.site.id,'native:castle')
        self.enqueue();prerequisite=self.enqueue('watchtower');academy=self.enqueue('academy')
        self.w.buildings.cancel_order(A,prerequisite['id']);self.cycle();loaded=self.reload()
        self.assertEqual(loaded.world.buildings.advance_orders(A),())
        order=next(o for o in loaded.world.buildings.construction_orders(A) if o['id']==academy['id'])
        self.assertIn('建筑数量不足',order['reason'])
        self.assertEqual(order['refunds'],academy['paid'])

    def test_locked_price_does_not_change_when_later_terrain_quote_changes(self):
        from dataclasses import replace
        self.enqueue();pending=self.enqueue();self.cycle();before=self.stocks()
        self.w.buildings._sites[self.site.id]=replace(self.w.buildings.site(self.site.id),penalty=100)
        receipt=self.w.buildings.advance_orders(A)[0]
        self.assertEqual(dict(receipt.costs),pending['paid']);self.assertEqual(self.stocks(),before)


class TestImmediateRecruitment(unittest.TestCase):
    def setUp(self):
        self.cfg=config()
        self.cfg['nations'][0]['resources']={'native:food':1000,'native:equipment':1000}
        self.h=GameHost.new(self.cfg)
        self.w=self.h.world
        self.api=HumanAPI(self.h)
        self.site=next(s for s in self.w.buildings.snapshot().sites if s.owner==A)
        self.w.buildings.seed(self.site.id,'native:barracks')
        self.w.buildings.seed(self.site.id,'native:wood-power-plant')
        self.point=dict(zip(('x','y'),self.site.position))

    def stocks(self):
        return {s.id:s.amount for s in self.w.resources.snapshot(A)}

    def recruit(self,count=1,kind='infantry'):
        return self.api.submit(A,'recruit',{'kind':kind,'count':count,**self.point})

    def test_immediate_write_cost_visibility_and_roundtrip(self):
        before=self.stocks()
        receipt=self.recruit()
        self.assertTrue(receipt['ok'],receipt)
        (unit,)=receipt['data']
        self.assertEqual((unit['x'],unit['y']),self.site.position)
        self.assertEqual([u.id for u in self.w.units.of(A)],[unit['id']])
        self.assertFalse(self.w.units.of(A)[0].can_act(self.h.clock()))
        cost=self.w.military.recruit_costs(A,'native:infantry')
        self.assertEqual({k:before[k]-self.stocks()[k] for k in cost},cost)
        self.assertNotIn('recruitment',self.api.state(A)['production_queue'])
        results=[]
        self.h.cycle(on_human=lambda p:[self.api.submit(A,'end_turn',{})],
                     on_result=lambda *r:results.append(r))
        self.assertFalse(any(r[2].get('action')=='recruit' for r in results))
        self.assertEqual(len(self.w.units.of(A)),1)
        self.assertGreater(self.w.economy.turns(A)[0].recruitment.total,0)
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/'army.json'
            self.h.save(path)
            self.assertEqual(GameHost.load(path,self.cfg).to_save(),self.h.to_save())

    def test_over_quota_or_unaffordable_bulk_order_is_atomic(self):
        before=self.stocks()
        self.assertFalse(self.recruit(2)['ok'])
        self.assertEqual(self.stocks(),before)
        self.assertFalse(self.w.units.of(A))
        self.w.buildings.seed(self.site.id,'native:barracks')
        self.w.resources.consume(A,'native:food',before['native:food']-10)
        before=self.stocks()
        self.assertFalse(self.recruit(2)['ok'])
        self.assertEqual(self.stocks(),before)
        self.assertFalse(self.w.units.of(A))
        self.assertTrue(self.recruit()['ok'])

    def test_militia_can_recruit_without_power_and_blocks_beyond_quota(self):
        self.w.military._grid_short[A]=True
        self.w.buildings.seed(self.site.id,'native:militia-camp')
        before=self.stocks()
        self.assertIn('电网',self.recruit()['message'])
        self.assertFalse(self.recruit(2,'militia')['ok'])
        self.assertEqual(self.stocks(),before)
        self.assertTrue(self.recruit(1,'militia')['ok'])
        self.assertFalse(self.recruit(1,'militia')['ok'])
        self.assertEqual(len(self.w.units.of(A)),1)
        self.assertEqual(self.w.military.supply_preview(A)['need'],0)


if __name__=='__main__':unittest.main()
