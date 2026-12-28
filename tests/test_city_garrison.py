import unittest
from tests import test_world_domains as fixtures
from tests.test_world_domains import Q

GUARD='native:garrison-militia'
SITE='scenario:qc'


class CityGarrisonTests(unittest.TestCase):
    def setUp(self):
        self.fx=fixtures.TestWorldDomains()
        self.w=w=self.fx.world()
        self.fx.site(w,SITE,Q,1,1)

    def test_supply(self):
        w=self.w
        w.units.spawn(Q,'native:infantry',1,1)
        self.assertEqual(w.military.supply_preview(Q)['need'],0.5)
        self.fx.cycle(w)
        w=self.fx.restore(w)
        self.assertEqual(w.resources.balance(Q,'native:supply'),999.5)
        w.units.spawn(Q,'native:cavalry',1,1)
        w.units.spawn(Q,'native:infantry',2,1)
        self.assertEqual(w.military.supply_preview(Q)['need'],2.5)

    def test_castle(self):
        w=self.w
        w.buildings.seed(SITE,'native:castle')
        self.fx.call(w,Q,'recruit',site=SITE,kind=GUARD)
        self.assertEqual(w.resources.balance(Q,'native:food'),95)
        self.assertEqual(w.resources.balance(Q,'native:gold'),9950)
        w=self.fx.restore(w)
        self.fx.cycle(w)
        self.assertEqual(w.military.supply_preview(Q)['need'],0)
        with self.assertRaises(ValueError):
            w.military.recruit_quote(Q,SITE,GUARD)
        u=w.units.of(Q)[0]
        self.assertFalse(u.can_act(w.government.period()))

        with self.assertRaises(ValueError):
            w.military.move(Q,u.id,2,1)
        with self.assertRaisesRegex(ValueError,'城防民兵'):
            w.military.enqueue_orders(Q,[u.id],[],None)
        self.assertEqual((u.x,u.y),(1,1))

    def test_only_regular_militia_can_share_capacity_between_sites(self):
        w=self.w
        other=self.fx.site(w,'scenario:other',Q,2,1,hall=False)
        for site in (SITE,other):
            w.buildings.seed(site,'native:militia-camp')
            w.buildings.seed(site,'native:castle')
        w.military.recruit(Q,SITE,GUARD)
        # Two camps allow three ordinary militia to be raised at one camp over time.
        for _ in range(3):
            w.military.recruit(Q,SITE,'native:militia')
            self.fx.cycle(w)
        w=self.fx.restore(w)
        row=next(r for r in w.military.planning(Q,SITE) if r['kind']==GUARD)
        self.assertEqual(row['quota'],0)
        self.assertFalse(row['available'])
        with self.assertRaisesRegex(ValueError,'本格城防民兵名额不足'):
            w.military.recruit(Q,SITE,GUARD)
        w.military.recruit(Q,other,GUARD)
        self.assertEqual(sorted((u.x,u.y) for u in w.units.of(Q) if u.kind==GUARD),[(1,1),(2,1)])

    def test_independent_capacity_and_demolition(self):
        w=self.w
        w.buildings.seed(SITE,'native:militia-camp')
        castles=w.buildings.seed(SITE,'native:castle',2)
        pending,=w.buildings.seed(SITE,'native:castle',completed=False)
        self.assertEqual(w.military.recruit_quote(Q,SITE,GUARD)['quota'],2)
        with self.assertRaises(ValueError):w.military.recruit(Q,SITE,GUARD,3)
        w.military.recruit(Q,SITE,GUARD,2)
        w.military.recruit(Q,SITE,'native:militia')
        self.assertEqual(w.military.supply_preview(Q)['need'],0)
        w.buildings.demolish(Q,pending.id)
        w.buildings.demolish(Q,castles[-1].id)
        w=self.fx.restore(w)
        self.assertEqual(sum(u.kind==GUARD for u in w.units.of(Q)),2)
        row=next(r for r in w.military.planning(Q,SITE) if r['kind']==GUARD)
        self.assertFalse(row['available'])
        self.assertEqual(row['quota'],0)

    def test_shortage_and_free_healing(self):
        w=self.w
        w.buildings.seed(SITE,'native:castle')
        w.military.recruit(Q,SITE,GUARD)
        w.units.spawn(Q,'native:infantry',1,1)
        w.resources.consume(Q,'native:supply',999.5)
        w.resources.consume(Q,'native:equipment',100)
        guard=w.units.of(Q)[0]
        infantry=w.units.of(Q)[1]
        self.assertEqual((guard.hp,guard.atk()),(infantry.hp,infantry.atk()))
        self.assertEqual((guard.hp,guard.atk()),(100,50))
        guard.take_damage(30)
        self.fx.cycle(w)
        self.assertEqual(w.resources.balance(Q,'native:supply'),0)
        self.assertEqual(guard.hp,100)
        self.fx.cycle(w)
        self.assertEqual(guard.hp,100)
        self.assertLess(w.units.of(Q)[1].hp,100)

    def test_upgrade_previous_save(self):
        from host import GameHost
        from mods.native.save_upgrade import _before_garrison,prepare_upgrade
        from tests.test_human import config
        cfg=config()
        current=GameHost.new(cfg).to_save()
        old={**current,'dependencies':_before_garrison(current['dependencies'])}
        self.assertEqual(prepare_upgrade(old,cfg),current)
        self.assertNotIn(GUARD,old['dependencies']['content'])
