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
