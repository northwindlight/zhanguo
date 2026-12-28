from engine.runtime import GameMod, RuleSection, Stage
from .api import BuildingsAPI
from .content import building_types
from .objects import Buildings
from .types import BUILDING_TYPES


class BuildingsMod(GameMod):
    def mixins(self):return ()
    def content_definitions(self):return {cls.TYPE_ID:cls for cls in BUILDING_TYPES}
    def numbers(self):return {cls.TYPE_ID:{'roles':list(cls.ROLES),'costs_by_level':[cls.construction_cost(i) for i in range(1,len(cls.GOLD_COSTS)+1)],'inputs':dict(cls.INPUTS),'outputs':dict(cls.OUTPUTS),'energy_use':cls.ENERGY_USE,'energy_output':cls.ENERGY_OUTPUT,'effects':dict(cls.EFFECTS),'min_slots':cls.MIN_SLOTS,'max_per_site':cls.MAX_PER_SITE,'self_build_limit':cls.SELF_BUILD_LIMIT} for cls in building_types(self.runtime.content)}

    def initialize_world(self, world):
        valuation = ((lambda values, side:self.runtime.object_call(world,'economy:valuation','quote',values,side))
                     if 'economy:valuation' in self.runtime.capabilities else None)
        world.buildings = Buildings(building_types(self.runtime.content),
            lambda method,*args:self.runtime.object_call(world,'native:resource-exchange',method,*args),
            lambda text:self.runtime.object_call(world,'native:territory','resolve',text), valuation)

    def objects(self, world):return {'native:buildings':world.buildings}
    def save_state(self, world):return world.buildings.to_save()
    def load_state(self, world, state):
        if isinstance(state,dict) and state.get('queued') and not self.runtime.feature_enabled('construction_queue'):
            raise ValueError('存档含待建订单，必须启用建筑队列')
        if isinstance(state,dict) and state.get('investors') and not self.runtime.dlc_enabled('franchise'):
            raise ValueError('存档含私人产权，须启用《纵横家：特许经营》')
        world.buildings.restore(state)
    def player_api(self, world):return BuildingsAPI(world)

    def rule_sections(self, world=None):
        build_rule=(
            'build 与 queue_build 等价：入队即预付全部材料并锁价，回合末统一开工，每格每期只开工一项。待建预占建筑位、资源容量与自建限额，未开工的排到以后各期且不再扣款。construction_queue 查进度，cancel_build_order 取消待建全退。预付仍算资产，开工才记消费。\n'
            if self.runtime.feature_enabled('construction_queue') else
            'build 当场扣款并开工，每地块每期只动工一项。施工占用建筑位和资源容量，结算落成后从下一期开始生产。\n')
        return (RuleSection('建筑与能源',
                'building_catalog 一次返回全部建筑的基础造价（各等级）、投入产出、耗电发电、效果和建造门槛。\n'
                'building_economics 不带参数时一次返回所有建筑的完整收益报告，不接受地块参数（需加载经济查询模块）。\n'
                +build_rule+
                'demolish(id) 按 building_sites 提供的本国实例编号拆除。已开工未完工返还实际支付材料的50%（可含半单位），已完工零返还。城堡从最高一级开始拆；最后市政厅消失可能导致亡国。\n'
                '采集建筑受本地资源容量限制；农场与军屯共享耕地，在建也占容量。兵营只能建在本国已落成市政厅格，不要求已有建筑数量。地形只提高金币造价，已落成工程院减免本格后续建筑金币造价25%，木材不变。\n'
                '电力不储存、不交易，燃料不足的发电厂无法发电，电网不足会使耗电建筑停工；仅有燃料不代表已有电厂。',
                keywords=('build','demolish','拆除','撤销','building','construction','energy','power','能源','电力','建筑','兵营','工程院','军屯','市政厅','城堡','林场','农场','矿场','油电','木电')),)

    def stages(self):
        handlers = {'produce':self._produce,'complete':self._complete}
        return tuple(Stage(row['Id'],handlers[row['Handler']],hook=row['Hook'],
                           needs=tuple(row.get('Needs',())),provides=tuple(row.get('Provides',())),
                           requires=tuple(row.get('Requires',())),after=tuple(row.get('After',())),
                           before=tuple(row.get('Before',())))
                     for row in self.declaration.get('Stages',()))

    @staticmethod
    def _produce(world, context):
        batch = context.get('external_production')
        def quote(*args):
            return world.runtime.object_call(world, 'native:market', 'quote_external', *args)
        report = world.buildings.produce(external_batch=batch, quote=quote, external_energy=context.get('building_energy',{}),
                                        production_shares=context.get('production_shares',{}))
        context['building_production'] = report

    @staticmethod
    def _complete(world, context):
        context['building_completions'] = world.buildings.complete_construction()
