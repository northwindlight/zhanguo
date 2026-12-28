"""Building toolcalls: construction, sites and the building catalog."""
from engine.building import Building
from engine.runtime import Tool
from mods.native.locations import location_parameters, site_arguments

from .territory import _land as _land_panel


def _num(value):
    if value is None:
        return '—'
    if isinstance(value, (int, float)):
        return f'{value:.2f}'.rstrip('0').rstrip('.') if isinstance(value, float) else str(value)
    return str(value)


def tools(runtime):
    queued = runtime.feature_enabled('construction_queue')
    build_description = ('在本国地块入队建造：site 传地名或 "x y" 坐标串，或直接传两个整数 x、y。立即预付全部材料并锁价，回合末统一开工（每地块同时只开一项），完工在结算内完成，从下一周期开始生产。与 queue_build 等价（单条入队）；取消未开工用 cancel_build_order 全退。造价、门槛查 building_catalog，全部收益查 building_economics。'
        if queued else '在本国地块立即扣款并开工，每格每期一项，结算落成且从下一期开始生产。site 传地名或 "x y" 坐标串，或传两个整数 x、y。造价、门槛查 building_catalog，收益查 building_economics。')
    demolition_description = ('按id拆除本国建筑或取消待建：未开工待建全额退回且不占本格本期施工额度；已开工退回实际材料50%（可含半单位），完工0%。城堡从最高一级拆起；拆除最后市政厅可能导致亡国。编号查building_sites或construction_queue。'
        if queued else '按 building_sites 的编号拆除本国建筑，施工中退回实付材料50%，落成后不退款。城堡从最高一级拆起；拆除最后市政厅可能导致亡国。')
    kinds = sorted(key for key, value in runtime.content.definitions()
                   if isinstance(value, type) and issubclass(value, Building))

    def build(world, actor, kind: str, site: str | None = None, x: int | None = None, y: int | None = None):
        return runtime.player_api(world, 'native:buildings').build(actor, kind, site=site, x=x, y=y)

    def sites(world, actor):
        return runtime.player_api(world, 'native:buildings').sites(actor)

    def demolish(world, actor, id: int):
        return runtime.player_api(world,'native:buildings').demolish(actor,id)

    def queue_build(world, actor, kind: str, site: str | None = None, x: int | None = None, y: int | None = None):
        return runtime.player_api(world,'native:buildings').enqueue(actor,kind,site=site,x=x,y=y)

    def construction_queue(world, actor):
        return runtime.player_api(world,'native:buildings').orders(actor)

    def cancel_build_order(world, actor, id: int):
        return runtime.player_api(world,'native:buildings').cancel_order(actor,id)

    def catalog(world, actor, kind: str | None = None):
        rows = runtime.player_api(world, 'native:buildings').catalog(actor)
        return [row for row in rows if kind is None or row['id'] == kind]

    parameters = {'type': 'object', 'properties': {
        'site': {'type': 'string', 'description': '站点 ID、地名或坐标串（如 "5 6"）'},
        'x': {'type': 'integer', 'minimum': 0}, 'y': {'type': 'integer', 'minimum': 0},
        'kind': {'type': 'string', 'enum': kinds}},
        'required': ['kind'], 'additionalProperties': False,
        'oneOf': [{'required': ['site'], 'not': {'anyOf': [{'required': ['x']}, {'required': ['y']}]}},
                  {'required': ['x', 'y'], 'not': {'required': ['site']}}]}
    parameters = location_parameters(parameters)
    provider=runtime.units.get(runtime.capabilities.get('native:buildings'))
    demolition=(
        Tool('demolish',demolish,owner='native:buildings',api=('demolish',),
             parameters={'type':'object','properties':{'id':{'type':'integer','minimum':1,'description':'building_sites 中的本国建筑实例编号'}},
                         'required':['id'],'additionalProperties':False},
             description=demolition_description),
    ) if provider is not None and 'demolish' in provider.mod.declaration.get('PlayerAPI',{}).get('Methods',()) else ()
    return demolition+(
        Tool('queue_build',queue_build,owner='native:buildings',api=('enqueue',),parameters=parameters,
             adapter=site_arguments,content_parameters=('kind',),
             description='将建筑加入本国地块正式队列，立即按当时造价预付全部材料并锁价，回合末统一开工（每地块同时只开一项，未开工的排到以后各期末且不再扣款）。预占建筑及资源位，每格每期仍只动工一次。未开工取消全退，已开工拆除50%，完工0%。与 build 等价（单条入队）；查询construction_queue，取消用cancel_build_order。'),
        Tool('cancel_build_order',cancel_build_order,owner='native:buildings',api=('cancel_order',),
             description='取消construction_queue中的未开工建筑id，预付材料全额退回。已开工条目拒绝此操作，须用demolish按50%拆除；城堡从最高一级取消。'),
        Tool('construction_queue',construction_queue,owner='native:buildings',api=('orders',),read_only=True,panel=True,
             description='全国建设队列：待建与在建编号、位置、顺序、等待原因、已付价格和当前退款。无地块参数；只读，不推进。'),
        Tool('build', build, owner='native:buildings', api=('build',), parameters=parameters,
             adapter=site_arguments, content_parameters=('kind',),
             description=build_description),
        Tool('building_sites', sites, owner='native:buildings', api=('sites',), read_only=True, fact=True,
             covers=() if queued else (('native:buildings','orders'),),
             description='一次查看全部本国站点：坐标、资源容量、建筑位、已建/在建'+('/待建' if queued else '')+'、当期施工与自建计数。无需地块参数。'),
        Tool('building_catalog', catalog, owner='native:buildings', api=('catalog',), read_only=True, fact=True, panel=True,
             content_parameters=('kind',),
             parameters={'type': 'object', 'properties': {
                 'kind': {'type': 'string', 'enum': kinds,
                          'description': '建筑短键/中文显示名（可选）；省略列全部建筑'}},
                 'additionalProperties': False},
             description='一次列齐全部建筑：各级造价、产销配方、能源、效果与门槛。可选 kind 只看一种建筑（短键或中文显示名均可）。无需地块或坐标。'),
    )


def _constraints(row, ctx):
    pieces = []
    if row.get('id',row.get('kind'))=='native:barracks':
        pieces.append(ctx.text('tool.build.constraint_hall'))
    if row.get('min_slots'):
        pieces.append(ctx.text('tool.build.constraint_slots', count=row['min_slots']))
    if row.get('site_resource'):
        pieces.append(ctx.text('tool.build.constraint_site', resource=ctx.label('content', row['site_resource'])))
    if row.get('max_per_site') is not None:
        pieces.append(ctx.text('tool.build.constraint_per_site', count=row['max_per_site']))
    if row.get('self_build_limit') is not None:
        pieces.append(ctx.text('tool.build.constraint_self', count=row['self_build_limit']))
    return '；'.join(pieces)


def _behavior(row, ctx):
    effects = row.get('effects', {})
    pieces = []
    kind=row.get('id',row.get('kind'))
    if kind=='native:castle':pieces.append(ctx.text('tool.build.effect_garrison'))
    if kind=='native:town-hall':pieces.append(ctx.text('tool.build.effect_half_supply'))
    if effects.get('gold_base') is not None:
        pieces.append(ctx.text('tool.build.effect_gold', base=effects['gold_base'], per_slot=effects.get('gold_per_slot', 0)))
    elif row.get('outputs'):
        pieces.append(ctx.text('tool.build.effect_output', values=ctx.resources(row['outputs'])))
    if row.get('inputs'):
        pieces.insert(0, ctx.text('tool.build.effect_input', values=ctx.resources(row['inputs'])))
    if row.get('energy_output'):
        pieces.append(ctx.text('tool.build.effect_energy_out', count=row['energy_output']))
    if row.get('energy_use'):
        pieces.append(ctx.text('tool.build.effect_energy_in', count=row['energy_use']))
    if effects.get('defense_per_level'):
        pieces.append(ctx.text('tool.build.effect_defense', value=effects['defense_per_level']))
    if effects.get('build_discount'):
        pieces.append(ctx.text('tool.build.effect_discount', value=effects['build_discount']))
    if effects.get('vision_radius'):
        pieces.append(ctx.text('tool.build.effect_vision', value=effects['vision_radius']))
    if effects.get('recruit_cap'):
        pieces.append(ctx.text('tool.build.effect_recruit', count=effects['recruit_cap']))
    if effects.get('militia_cap'):
        pieces.append(ctx.text('tool.build.effect_militia', cap=effects['militia_cap'], per_turn=effects.get('militia_per_turn', 1)))
    return '，'.join(pieces) or ctx.text('tool.build.effect_none')


def _catalog(data, args, actor, ctx):
    lines = [ctx.text('tool.build.catalog_head', count=len(data))]
    for row in data:
        key = row.get('id', row.get('kind'))
        ctx._catalog[key] = dict(row)
        costs = row.get('costs_by_level', [])
        if costs and len(costs) > 1:
            cost = '→'.join(_num(c.get('native:gold', 0)) for c in costs) + '金'
            rest = {k: v for k, v in costs[0].items() if k != 'native:gold'}
            if rest:
                cost += ' ' + ctx.resources(rest)
        else:
            cost = ctx.resources(costs[0] if costs else row['costs']) if costs or 'costs' in row else ctx.text('tool.build.no_cost')
        rule = _constraints(row, ctx)
        lines.append(ctx.text('tool.build.catalog_row', name=ctx.label('content', key), cost=cost,
                              behavior=_behavior(row, ctx), rule=('｜' + rule) if rule else ''))
    return '\n'.join(lines)


def _build_caption(args, actor, receipt, ctx):
    parts = [ctx.text('tool.caption.build'), ctx.label('content', args.get('kind', ''))]
    if args.get('count', 1) != 1:
        parts.append('×' + _num(args['count']))
    if 'site' in args or 'x' in args or 'place' in args:
        location = ctx.pos(args=args, actor=actor)
        if location == '所选地块':
            location = ctx.pos((receipt or {}).get('data'), actor=actor)
            if location != '所选地块':
                location = '所选地块 ' + location
        parts.append(location)
    return ' '.join(part for part in parts if part)


def _sites(data, args, actor, ctx):
    ctx.remember({'building_sites': data})
    lines=[_land_panel([{'tile': s, 'resources': s['resources']} for s in data['sites']], {}, actor, ctx)]
    pending={r['id']:r for r in data['construction']}
    for row in data['instances']:
        site=next(s for s in data['sites'] if s['id']==row['site'])
        label=ctx.label('content',row['kind'])+(f' {row["level"]}级' if row['kind']=='native:castle' else '')
        refunds={k:v/2 for k,v in pending.get(row['id'],{}).get('costs',[])}
        lines.append(f'#{row["id"]} {label} {ctx.pos(site["position"])} · '+
                     ('施工中；撤销返还 '+ctx.resources(refunds) if row['remaining'] else '已落成；拆除零返还'))
    return '\n'.join(lines)


def _demolish(args, receipt, actor, ctx):
    data=receipt.get('data')
    if not isinstance(data,dict) or 'refunds' not in data:return None
    return ('拆除' if data['completed'] else '撤销施工')+' '+ctx.label('content',data['kind'])+f' #{data["id"]}；返还 '+ctx.resources(data['refunds'])


def _queue_receipt(args, receipt, actor, ctx):
    data=receipt['data']
    if receipt.get('automatic')=='production_queue' and 'costs' in data:
        return ctx.text('tool.build.started_prepaid',name=ctx.label('content',data['kind']),
                        id=data['id'],place=ctx.pos(data,args,actor),costs=ctx.resources(data['costs']))
    if 'paid' not in data:
        return ctx.text('tool.build.done',name=ctx.label('content',data['kind']),
                        place=ctx.pos(data,args,actor),costs=ctx.resources(data['costs']))
    return ctx.label('content',data['kind'])+f' #{data["id"]} · '+('已开工' if data['status']=='construction' else '已加入待建队列')+'；预付 '+ctx.resources(data['paid'])


def _queue_panel(data, args, actor, ctx):
    return '\n'.join(f'#{r["id"]} '+ctx.label('content',r['kind'])+' '+ctx.pos(r,actor=actor)+' · '+
        ('施工中' if r['status']=='construction' else f'待建第{r["line_position"]}项')+' · '+r['reason']+'；取消返还 '+ctx.resources(r['refunds']) for r in data) or '暂无建设队列'


PANELS = {'building_catalog': _catalog, 'building_sites': _sites,'construction_queue':_queue_panel}
RECEIPTS = {'build': _queue_receipt,'demolish':_demolish,'queue_build':_queue_receipt,'cancel_build_order':_demolish}
CAPTIONS = {
    'queue_build':lambda args,actor,receipt,ctx:'加入建设队列 '+ctx.label('content',args.get('kind','')),
    'cancel_build_order':lambda args,actor,receipt,ctx:'取消待建 #'+str(args.get('id','')),
    'construction_queue':lambda args,actor,receipt,ctx:'全国建设队列',
    'build': _build_caption,
    'demolish': lambda args,actor,receipt,ctx:'拆除建筑 #'+str(args.get('id','')),
    'building_sites': lambda args, actor, receipt, ctx: ctx.text('tool.caption.building_sites'),
    'building_catalog': lambda args, actor, receipt, ctx: ctx.text('tool.caption.building_catalog'),
}
