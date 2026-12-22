"""Optional office specialization, sharing a single state owner with the base DLC."""
from engine.runtime import GameMod, RuleSection, Stage, Tool
from engine.player import wire
from mods.dlc import DIPLOMAT_COURT_DESCRIPTION
from ..diplomats.office import CAPABILITY, DiplomatMod
from .office import FranchiseOffice


class ExtendedDiplomats(DiplomatMod):
    def initialize_world(self, world):
        world.diplomats = FranchiseOffice(lambda cap, method, *args, **kwargs:
            self.runtime.object_call(world, cap, method, *args, **kwargs))


class FranchiseMod(GameMod):
    def mixins(self):
        return ()

    def rule_sections(self, world=None):
        return (RuleSection('纵横家：特许经营',
            '首辅可与纵横家谈判招商。查 private_industry 看本国投资者、税收和收购申请。'
            '押金自拟，可为零。批准后入国库形成负债，撤销全额强退，允许国库为负。'
            '撤销只禁止增建，须另行没收。易主时仅持新领主有效特许者保留产业。'
            '采集经市场实售，黄金直接分成，投资者得七成，国家收三成税。工厂用当地电网及私人属地资金购料，'
            '半数产出交国库，半数出售。离境继续生产，只能亲临当地管理和领取。亡国已入库押金核销，'
            '持灭国者特许的余额转入当地私人账户，其余由灭国者缴获。',
            keywords=('特许经营', '私人产业', '招商引资', 'franchise'), system=True),)

    def stages(self):
        return (
            Stage('native:franchise.prepare', self._prepare, hook='buildings.production',
                  before=('native:buildings.produce',)),
            Stage('native:franchise.private-industry', self._settle, hook='buildings.production',
                  after=('native:buildings.produce',)),
            Stage('native:franchise.property', self._property, hook='economy.reports',
                  before=('native:economy.reports',)),
        )

    @staticmethod
    def _prepare(world, context):
        context['external_production'] = world.runtime.object_call(world, CAPABILITY, 'prepare_industry')

    @staticmethod
    def _settle(world, context):
        batch = context.pop('external_production')
        report = context['building_production']
        world.runtime.object_call(world, CAPABILITY, 'settle_private_industry', report.private, batch)
        context['trade_hosts'] = batch.hosts
        context['industry_taxes'] = batch.taxes
        context['factory_costs'] = {r.id: batch.results[r.id]['cost'] for r in report.private
                                    if r.inputs and r.id in batch.results}

    @staticmethod
    def _property(world, context):
        world.runtime.object_call(world, CAPABILITY, 'reconcile_industry', captors=context['captors'],
                                  seized=context.setdefault('seized_cash', {}))
        context['private_assets'] = {}
        for actor in world.runtime.object_call(world, 'native:nation-inspection', 'ids'):
            report = world.runtime.object_call(world, CAPABILITY, 'private_industry_status', actor)
            context['private_assets'][actor] = (report['totals']['valuation'], report['local_cash'], report['deposits'])


def tools(runtime):
    def court(world, actor, action: str, diplomat: str, role: str = '', amount: int = 0, text: str = '', building: int = 0):
        return runtime.player_api(world, CAPABILITY).court(actor, action, diplomat, role=role, amount=amount, text=text, building=building)

    def diplomat_status(world, actor):
        return wire(runtime.player_api(world, CAPABILITY).status(actor))

    def private_industry(world, actor):
        return wire(runtime.player_api(world, CAPABILITY).private_industry_status(actor))

    return (
        Tool('court', court, owner=CAPABILITY, api=('court',),
             description=DIPLOMAT_COURT_DESCRIPTION + '首辅查 private_industry。accept_franchise 批准入库并负债，'
             'decline_franchise 拒绝解冻，revoke_franchise 撤销并强退（可透支，保留产业），'
             'confiscate_industry 无特许后另行没收。accept_sale/decline_sale 须传 building 批复收购。'),
        Tool('diplomat_status', diplomat_status, owner=CAPABILITY, api=('status',), read_only=True,
             fact=True, panel=True, description='查询可远程联系的纵横家、本国来访者的请见与资金请求，以及特许经营申请。'),
        Tool('private_industry', private_industry, owner=CAPABILITY, api=('private_industry_status',), read_only=True,
             fact=True, panel=True, description='查询本国特许经营的私人产业收入、税收、逐栋建筑、折价与出售申请。'),
    )
