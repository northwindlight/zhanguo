"""Personal tools available only during a visit."""
from dataclasses import replace
from engine.runtime import Tool


def request_franchise(turn, actor, deposit: int, text: str = ''):
    return turn.call('request_franchise', actor, deposit, text)


def build_industry(turn, actor, kind: str, site: str | None = None, x: int | None = None, y: int | None = None):
    kind = turn.session.runtime.content.resolve(kind)
    return turn.call('build_industry', actor, kind, site, x, y)


def demolish_industry(turn, actor, id: int):
    return turn.call('demolish_industry', actor, id)


def request_industry_sale(turn, actor, building: int):
    return turn.call('request_industry_sale', actor, building)


def fund_industry(turn, actor, amount: int):
    return turn.call('fund_industry', actor, amount)


def collect_industry(turn, actor, amount: int):
    return turn.call('collect_industry', actor, amount)


def extend(tools):
    query = tools['query']
    extra = (
        Tool('request_franchise', request_franchise, description='向当前驻在国申请特许，deposit 为自拟非负整数。申请时钱袋冻结，拒绝或待批离境解冻，批准后入库，撤销全退，亡国损失。'),
        Tool('build_industry', build_industry, description='凭有效特许在驻在国开工。kind 填林场、农场、矿场、油井、黄金矿场、补给厂或装备厂，用 x y 或 site 定位。金木按买价折金，先用属地余额再用钱袋。工厂须预留属地采购资金。'),
        Tool('demolish_industry', demolish_industry, description='仅拆除驻在国自有产业，id 见 industry。在建退半至属地，完工不退。'),
        Tool('request_industry_sale', request_industry_sale, description='向驻在国申请出售已完工的自有产业，building 填编号，按申请时重造成本中间价折半，收购款入属地。'),
        Tool('fund_industry', fund_industry, description='从钱袋存入驻在国私人账户，供建造和工厂自动采购。amount 为正整数。'),
        Tool('collect_industry', collect_industry, description='亲自从当前驻在国私人账户领取 amount 金到钱袋，须为正整数。'),
    )
    return {**tools, **{tool.name: tool for tool in extra},
            'query': replace(query, description=query.description + ' industry 查各国属地余额、押金和产业收支估值，可用 arguments.building 查单栋历史。')}
