"""Economy toolcalls: stocks, market, reports and building economics."""
from engine.building import Building
from engine.runtime import Action, Tool

from .buildings import _behavior, _constraints


def _num(value):
    if value is None:
        return '—'
    if isinstance(value, (int, float)):
        return f'{value:.2f}'.rstrip('0').rstrip('.') if isinstance(value, float) else str(value)
    return str(value)


def tools(runtime):
    kinds = sorted(key for key, value in runtime.content.definitions()
                   if isinstance(value, type) and issubclass(value, Building))
    estimate_parameters = {'type': 'object', 'properties': {
        'kind': {'type': 'string', 'enum': kinds}, 'level': {'type': 'integer', 'minimum': 1},
        'other_slots': {'type': 'integer', 'minimum': 0, 'description': '该格已落成的其他建筑数（市政厅按每座加成；市政厅另加3座乐观密度假设，非保证收益）'}},
        'additionalProperties': False}

    def econ(world, actor):
        return runtime.player_api(world, 'economy:queries').balance(actor)

    def report(world, actor, period: int | None = None, all: bool = False):
        return runtime.player_api(world, 'economy:queries').report(actor, period=period, all=all)

    def building_economics(world, actor, kind: str | None = None, level: int = 1, other_slots: int = 0):
        return runtime.player_api(world, 'economy:queries').estimate(actor, kind=kind, level=level, other_slots=other_slots)

    def market(world, actor):
        return runtime.player_api(world, 'economy:queries').market(actor)

    def trade_quote(world, actor, resource: str, quantity: int, side: str):
        return runtime.player_api(world, 'economy:queries').trade_quote(actor, resource, quantity, side)

    def buy(world, actor, resource: str, quantity: int):
        return runtime.player_api(world, 'economy:queries').buy(actor, resource, quantity)

    def sell(world, actor, resource: str, quantity: int):
        return runtime.player_api(world, 'economy:queries').sell(actor, resource, quantity)

    def auto_trade(world, actor, resource: str, enabled: bool=True, buy_below: int | None=None,
                   sell_above: int | None=None, buy_limit: int=50, sell_limit: int=50,
                   reserve_gold: int=0, max_buy_price: float | None=None, min_sell_price: float | None=None):
        return runtime.player_api(world,'economy:queries').auto_trade(actor,resource,enabled,buy_below,sell_above,
            buy_limit,sell_limit,reserve_gold,max_buy_price,min_sell_price)

    def remove_auto_trade(world, actor, resource: str):
        return runtime.player_api(world,'economy:queries').remove_auto_trade(actor,resource)

    return (
        Action('auto_trade',auto_trade,owner='economy:queries',api=('auto_trade',),content_parameters=('resource',),
            parameters={'type':'object','properties':{'resource':{'type':'string'},'enabled':{'type':'boolean'},
                'buy_below':{'anyOf':[{'type':'integer','minimum':0},{'type':'null'}]},
                'sell_above':{'anyOf':[{'type':'integer','minimum':0},{'type':'null'}]},
                'buy_limit':{'type':'integer','minimum':1},'sell_limit':{'type':'integer','minimum':1},
                'reserve_gold':{'type':'integer','minimum':0},
                'max_buy_price':{'anyOf':[{'type':'number','minimum':0},{'type':'null'}]},
                'min_sell_price':{'anyOf':[{'type':'number','minimum':0},{'type':'null'}]}},
                'required':['resource'],'additionalProperties':False},
            description='设置本国一种资源的自动交易（完整替换该资源旧设置），本国成功 end_turn 后、世界结算前执行一次，先卖后买。buy_below 为补货目标，sell_above 为出售保留量，null 关闭该方向；buy_below 不能大于 sell_above。每期数量上限 buy_limit/sell_limit 默认50；reserve_gold 保留金币；max_buy_price/min_sell_price 限制含价差滑点的整单均价，null 不限。资金/市场库存不足时尽量成交合法数量；不借贷，不凭空补货。enabled=false 暂停。设置与上期结果在 query(panel=market)。'),
        Action('remove_auto_trade',remove_auto_trade,owner='economy:queries',api=('remove_auto_trade',),content_parameters=('resource',),
            description='删除本国指定资源的自动交易设置，之后不再自动买卖；已有实际成交不撤销。'),
        Tool('econ', econ, owner='economy:queries', api=('balance',), read_only=True, fact=True, panel=True,
             description='本国库存、库存折金、建筑重置值和总资产；附庸还显示贡赋小数累计余额、下一次满负荷生产预计上贡/自留及结转额。不是本期现金收入，预演不保证实际产出。'),
        Tool('report', report, owner='economy:queries', api=('report',), read_only=True, panel=True,
             description='本国免费已发布经济报表；缺省仅最新一期，period 查以该周期结束的报表，all=true 返回全部跨期。报表自动结算、有日期，不是当前库存或未完成收益。'),
        Tool('building_economics', building_economics, owner='economy:queries', api=('estimate',), read_only=True, panel=True,
             parameters=estimate_parameters, content_parameters=('kind',),
             description='优先不带参数查询：一次返回全部建筑的造价、产销、能源、效果、门槛与按当前市价算的净收益和回本，不必逐个查询。无需坐标，kind 可选筛选。收益口径写在报告首行（采集按卖价、工厂按买价替代、电耗按木电燃料）；满负荷口径，不代表本回合实收，也不判定建造资格。'),
        Tool('market', market, owner='economy:queries', api=('market',), read_only=True, fact=True, panel=True,
             description='世界市场现价、买卖边际单价、库存与周期，以及本国自动交易设置和最近执行结果；无需参数。本期基础报价各国相同，大单含滑点；实际支出与取整以成交回执为准。'),
        Tool('trade_quote', trade_quote, owner='economy:queries', api=('trade_quote',), read_only=True, panel=True,
             content_parameters=('resource',),
             parameters={'type':'object','properties':{
                 'resource':{'type':'string'}, 'quantity':{'type':'integer','minimum':1},
                 'side':{'type':'string','enum':['buy','sell']}},
                 'required':['resource','quantity','side'],'additionalProperties':False},
             description='只读市场整单试算：包含本国本期累计成交量、大单滑点、价差和金币零头；库存不足报错，不扣资源。'),
        Action('buy', buy, owner='economy:queries', api=('buy',), content_parameters=('resource',),
             description='从市场买入正整数数量的资源，resource 使用短键；成功返回实际支付、成交数量与价格，不把单价当成交。'),
        Action('sell', sell, owner='economy:queries', api=('sell',), content_parameters=('resource',),
             description='卖出自己持有的正整数数量资源，返回实际收入与成交价格。不能卖不存在的货；成交以回执为准。'),
    )


def _econ(data, args, actor, ctx):
    lines=[ctx.text('tool.econ.head'),ctx.text('tool.econ.stocks',values=ctx.resources({r['id']:r['amount'] for r in data['stocks']},gold_short=False)),
           ctx.text('tool.econ.assets',inventory=ctx.money(data['inventory']),buildings=ctx.money(data['buildings']),total=ctx.money(data['gross_assets']))]
    if data.get('prepaid_stocks'):lines.append('生产队列预付资产 '+ctx.money(data['prepaid'])+'（不在可用库存中）：'+ctx.resources(data['prepaid_stocks']))
    industry=data.get('industry') or {}
    if industry:
        secondary=industry.get('secondary') or {}
        lines += [
            ctx.text('tool.econ.industry_head'),
            ctx.text('tool.econ.industry_primary',
                     outputs=ctx.resources(industry.get('primary') or {},gold_short=False),
                     sell=ctx.money(industry.get('primary_value'))),
            ctx.text('tool.econ.industry_secondary',
                     supply=ctx.resources({'native:supply':secondary.get('native:supply',0)},gold_short=False),
                     supply_value=ctx.money(industry.get('supply_value')),
                     equipment=ctx.resources({'native:equipment':secondary.get('native:equipment',0)},gold_short=False),
                     equipment_value=ctx.money(industry.get('equipment_value')),
                     total=ctx.money(industry.get('secondary_value'))),
            ctx.text('tool.econ.industry_cost',buy=ctx.money(industry.get('input_value'))),
            ctx.text('tool.econ.industry_margin',value=ctx.money(industry.get('margin'))),
            ctx.text('tool.econ.industry_note'),
        ]
    tribute=data.get('preview',{}).get('tribute')
    if tribute:lines.append(_tribute(tribute,{},actor,ctx))
    receivables=data.get('preview',{}).get('tribute_receivables')
    if receivables:lines.append(_tribute_receivables(receivables,{},actor,ctx))
    military=data.get('preview',{}).get('military')
    if military:
        from .army import _logistics
        lines.append(_logistics(military,{},actor,ctx))
    return '\n'.join(lines)


def _tribute(data, args, actor, ctx):
    lines=[ctx.text('tool.econ.tribute_head',overlord=ctx.name(data['overlord'],ctx._names),percent=data['percent'])]
    carried=data['carried_remainders'];outgoing=data['full_load_outgoing']
    retained=data['retained_outputs'];remaining=data['full_load_remainders']
    for key in sorted(outgoing):
        lines.append(ctx.text('tool.econ.tribute_row',resource=ctx.label('content',key),
                              carried=_num(carried.get(key,0)),paid=_num(outgoing[key]),
                              retained=_num(retained.get(key,0)),remaining=_num(remaining[key])))
    lines.append(ctx.text('tool.econ.tribute_assumptions'))
    return '\n'.join(lines)


def _tribute_receivables(data, args, actor, ctx):
    lines=[ctx.text('tool.econ.tribute_receivables_head')]
    for row in data:
        lines.append(ctx.text('tool.econ.tribute_receivable',subject=ctx.name(row['subject'],ctx._names),
                              percent=row['percent'],values=ctx.resources(row['remainders'],gold_short=False) if row['remainders'] else '0'))
    return '\n'.join(lines)


def _market(data, args, actor, ctx):
    lines = [ctx.text('tool.market.head')]
    inventory = dict(data.get('inventory', []))
    reference = dict(data.get('reference', []))
    buy = dict(data.get('buy_prices', []))
    sell = dict(data.get('sell_prices', []))
    equilibrium = dict(data.get('equilibrium', []))
    trials = {row[0]: row[1:] for row in data.get('trials', []) if len(row) == 3}
    units = data.get('trial_units', 50)
    for key, price in data['prices']:
        line = ctx.text('tool.market.line', name=ctx.label('content', key), price=_num(price))
        if key in equilibrium:
            gap = price - equilibrium[key]
            tone = ctx.text('tool.market.high' if gap > 1e-9 else 'tool.market.low' if gap < -1e-9 else 'tool.market.fair')
            line += ctx.text('tool.market.equilibrium', price=_num(equilibrium[key]), tone=tone)
        line += ctx.text('tool.market.side', buy=_num(buy.get(key)), sell=_num(sell.get(key)))
        if key in trials:
            trial_buy, trial_sell = trials[key]
            line += ctx.text('tool.market.trial_sell', units=units, price=_num(trial_sell))
            if trial_buy is not None:
                line += ctx.text('tool.market.trial_buy', units=units, price=_num(trial_buy))
        if key in inventory:
            line += ctx.text('tool.market.inventory', inventory=_num(inventory[key]), reference=_num(reference.get(key)))
        lines.append(line)
    automatic = data.get('automatic', {})
    if automatic.get('rules'):
        lines.append(_automatic_rules(automatic['rules'], args, actor, ctx))
    if automatic.get('last'):
        lines.append(_auto_trade_execution(automatic['last'], ctx))
    return '\n'.join(lines)


def _auto_trade_title(resource, ctx):
    return ctx.text('tool.auto_trade.caption', resource=ctx.label('content', resource))


def _auto_trade_caption(args, actor, receipt, ctx):
    if receipt.get('automatic') == 'auto_trades':
        return ctx.text('tool.auto_trade.execution')
    return _auto_trade_title(args.get('resource', ''), ctx)


def _auto_trade_rule(rule, ctx):
    caption = _auto_trade_title(rule['resource'], ctx)
    parts = [ctx.text('tool.auto_trade.enabled' if rule['enabled'] else 'tool.auto_trade.paused')]
    for side, threshold, bound in (('buy', 'buy_below', 'max_buy_price'),
                                   ('sell', 'sell_above', 'min_sell_price')):
        if rule[threshold] is None:
            continue
        direction = ctx.text('tool.auto_trade.' + side, target=rule[threshold], limit=rule[side + '_limit'])
        if rule[bound] is not None:
            direction += ctx.text('tool.auto_trade.' + side + '_price', price=rule[bound])
        parts.append(direction)
    if rule['buy_below'] is None and rule['sell_above'] is None:
        parts.append(ctx.text('tool.auto_trade.no_directions'))
    if rule['reserve_gold']:
        parts.append(ctx.text('tool.auto_trade.reserve', gold=rule['reserve_gold']))
    return ctx.text('tool.auto_trade.rule', caption=caption, details=ctx.text('tool.auto_trade.separator').join(parts))


def _automatic_rules(rules, args, actor, ctx):
    return '\n'.join([ctx.text('tool.auto_trade.rules'), *(_auto_trade_rule(rule, ctx) for rule in rules)])


def _auto_trade_execution(data, ctx):
    lines = [ctx.text('tool.auto_trade.execution_turn', title=ctx.text('tool.auto_trade.execution'),
                      period=data['period'])]
    for order in data['orders']:
        side = order['side']
        resource = ctx.label('content', order['resource'])
        if not order['quantity']:
            lines.append(ctx.text('tool.auto_trade.blocked_' + side, resource=resource,
                                  requested=order['requested'], reason=order['reason']))
            continue
        trade = order['trade']
        lines.append(ctx.text('tool.auto_trade.filled_' + side, resource=resource,
                              quantity=order['quantity'], requested=order['requested'],
                              gold=order['gold'], average=_num(order['exact_total'] / order['quantity']),
                              remaining=_num(trade['remaining'])) + _churn(trade, ctx))
    return '\n'.join(lines)


def _auto_trade_receipt(args, receipt, actor, ctx):
    if not receipt['ok']:
        return None
    data = receipt['data']
    if receipt.get('automatic') == 'auto_trades':
        return _auto_trade_execution(data, ctx)
    return _auto_trade_rule(data, ctx)


def _remove_auto_trade_receipt(args, receipt, actor, ctx):
    if not receipt['ok']:
        return None
    data = receipt['data']
    return ctx.text('tool.auto_trade.removed' if data['removed'] else 'tool.auto_trade.absent',
                    caption=_auto_trade_title(data['resource'], ctx))


def _reports(data, args, actor, ctx):
    lines = [ctx.text('tool.report.head')]
    for row in data:
        lines.append(ctx.text('tool.report.row1', start=row['start'], end=row['end'], span=row['span'],
                              gdp=ctx.money(row['gdp']), investment=ctx.money(row['investment']),
                              recruitment=ctx.money(row['recruitment']), military=ctx.money(row['military'])))
        lines.append(ctx.text('tool.report.row2', inventory=ctx.money(row['inventory_assets']), buildings=ctx.money(row['building_assets']),
                              total=ctx.money(row['total_assets']), liabilities=_num(row['liabilities']),
                              net=ctx.money(row['net_assets']), imports=_num(row['imports']), exports=_num(row['exports'])))
        if 'private_assets' in row:
            lines.append(f'私人投资 {ctx.money(row["private_investment"])}，私人建筑 {ctx.money(row["private_assets"])}，'
                         f'属地现金 {row["private_cash"]} 金，境内净财富 {ctx.money(row["domestic_assets"])}，负债含押金 {row["franchise_deposits"]} 金，'
                         f'产业税收 {row["industry_tax"]} 金，私人购料 {row["private_purchases"]} 金。')
        if row.get('tribute_paid') or row.get('tribute_received'):
            lines.append(ctx.text('tool.report.tribute',paid=ctx.money(row['tribute_paid']),received=ctx.money(row['tribute_received'])))
        percent = lambda value: '—' if value is None else _num(value * 100) + '%'
        lines.append(ctx.text('tool.report.row3', gdp=percent(row['gdp_growth']), investment=percent(row['investment_growth']),
                              assets=percent(row['assets_growth']), military=percent(row['military_ratio']), trade=percent(row['trade_ratio'])))
    if not data:
        lines.append(ctx.text('tool.report.empty'))
    return '\n'.join(lines)


def _trend(data, args, actor, ctx):
    lines = [ctx.text('tool.trend.head', count=len(data))]
    for row in sorted(data, key=lambda r: r['end'], reverse=True):
        percent = '—' if row['gdp_growth'] is None else _num(row['gdp_growth'] * 100) + '%'
        lines.append(ctx.text('tool.trend.row', start=row['start'], end=row['end'], gdp=ctx.money(row['gdp']),
                              growth=percent, military=ctx.money(row['military']),
                              assets=ctx.money(row['total_assets']), investment=ctx.money(row['investment'])))
    return '\n'.join(lines)


def _economics(data, args, actor, ctx):
    rows = data if isinstance(data, list) else [data]
    lines = [ctx.text('tool.economics.head'), ctx.text('tool.economics.basis')]
    for row in rows:
        name = ctx.label('content', row['kind'])
        net = ctx.money(row['net_per_period'])
        payback = row['payback_periods']
        details = ctx.text('tool.economics.construction', value=ctx.money(row['construction']))
        if row['energy_produced']:
            details += ctx.text('tool.economics.energy', value=ctx.money(row['inputs']), produced=row['energy_produced'])
        else:
            details += ctx.text('tool.economics.net', value=net)
            if row['energy_used']:
                details += ctx.text('tool.economics.energy_used', value=row['energy_used'])
            if row.get('output_basis') == 'buy':
                details += ctx.text('tool.economics.sell', value=ctx.money(row['outputs_sell']))
            details += ctx.text('tool.economics.payback', value=('—' if payback is None else _num(payback) + '回合'))
        lines.append(ctx.text('tool.economics.row', name=name, details=details))
        if row.get('costs_by_level'):
            definition = {**row, 'inputs': dict(row.get('recipe_inputs', [])), 'outputs': dict(row.get('recipe_outputs', [])),
                          'energy_use': row['energy_used'], 'energy_output': row['energy_produced'], 'effects': dict(row.get('effects', []))}
            costs = row['costs_by_level']
            cost = ' → '.join(_num(c.get('native:gold', 0)) for c in costs) + '金 ' + ctx.resources({k: v for k, v in costs[0].items() if k != 'native:gold'})
            lines.append('  ' + ctx.text('tool.economics.levels', cost=cost) + '；' + _behavior(definition, ctx) + ('；' + _constraints(row, ctx) if _constraints(row, ctx) else ''))
            for assumption in row.get('assumptions', []):
                lines.append('  ' + assumption)
    return '\n'.join(lines)


def _report(args, receipt, actor, ctx):
    data = receipt.get('data')
    if isinstance(data, list):
        return _trend(data, args, actor, ctx) if args.get('all') else _reports(data, args, actor, ctx)
    return None


def _economics_receipt(args, receipt, actor, ctx):
    data = receipt.get('data')
    if isinstance(data, list) or isinstance(data, dict) and 'net_per_period' in data:
        return _economics(data, args, actor, ctx)
    return None


def _trade(action):
    def render(args, receipt, actor, ctx):
        data = receipt.get('data')
        if not isinstance(data, dict) or 'exact_total' not in data:
            return None
        quantity = data['quantity']
        label = ctx.label('content', data['resource'])
        cash = ctx.text('tool.trade.paid') if data['side'] == 'buy' else ctx.text('tool.trade.received')
        line = ctx.text('tool.trade.line', verb=ctx.text('tool.caption.' + action), resource=label, quantity=quantity,
                        before=_num(data['price_before']), after=_num(data['price_after']),
                        average=_num(data['exact_total'] / quantity), cash=cash, gold=_num(data['gold']))
        if 'remaining' in data:
            line += ctx.text('tool.trade.remaining', value=_num(data['remaining']))
        return line + _churn(data, ctx)
    return render


def _churn(data, ctx):
    churn = data.get('churn') or {}
    if not churn.get('quantity'):
        return ''
    return ctx.text('tool.market.churn_gain' if churn['loss'] < 0 else 'tool.market.churn',
                           resource=ctx.label('content', data['resource']),
                           buy=_num(churn['buy_quantity']), buy_price=_num(churn['buy_average']),
                           sell=_num(churn['sell_quantity']), sell_price=_num(churn['sell_average']),
                           overlap=_num(churn['quantity']), loss=_num(abs(churn['loss'])))


# 同一贡赋视图也供模型开回合的资源简报使用，不另暴露查询工具。
PANELS = {'econ': _econ, 'market': _market, 'production_tribute': _tribute,
          'production_tribute_receivables': _tribute_receivables, 'automatic_trade_rules': _automatic_rules}
RECEIPTS = {'buy': _trade('buy'), 'sell': _trade('sell'), 'report': _report, 'building_economics': _economics_receipt,
            'auto_trade': _auto_trade_receipt, 'remove_auto_trade': _remove_auto_trade_receipt}
CAPTIONS = {
    'auto_trade': _auto_trade_caption,
    'remove_auto_trade': _auto_trade_caption,
    'econ': lambda args, actor, receipt, ctx: ctx.text('tool.caption.econ'),
    'market': lambda args, actor, receipt, ctx: ctx.text('tool.caption.market'),
    'report': lambda args, actor, receipt, ctx: ctx.text('tool.caption.report'),
    'building_economics': lambda args, actor, receipt, ctx: ctx.text('tool.caption.building_economics') + ((' ' + ctx.label('content', args['kind'])) if args.get('kind') else ' ' + ctx.text('tool.economics.all')),
    'buy': lambda args, actor, receipt, ctx: ctx.text('tool.caption.buy') + ' ' + ctx.label('content', args.get('resource', '')) + '×' + _num(args.get('quantity', '')),
    'sell': lambda args, actor, receipt, ctx: ctx.text('tool.caption.sell') + ' ' + ctx.label('content', args.get('resource', '')) + '×' + _num(args.get('quantity', '')),
}
