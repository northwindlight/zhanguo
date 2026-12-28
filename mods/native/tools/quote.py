"""Read-only build/recruit/letter/borrow previews, exposed as query(panel=quote)."""
from engine.building import integer
from engine.runtime import Tool, ToolArgumentError
from engine.state import unit_context

from ..locations import location_parameters, site_arguments
from .arguments import contact_reference


def _read(fn, *args, **kwargs):
    with unit_context(None):
        return fn(*args, **kwargs)


def _fmt(value, ctx):
    if value is None:
        return '—'
    if isinstance(value, float):
        return f'{value:.2f}'.rstrip('0').rstrip('.')
    return str(value)


def _costs(costs, ctx):
    return '、'.join(f'{ctx.label("content", key)}×{_fmt(value, ctx)}'
                     for key, value in sorted((costs or {}).items()))


def tools(runtime):
    def supports(capability):
        unit=runtime.units.get(runtime.capabilities.get(capability))
        return unit is not None and 'planning' in unit.mod.declaration.get('PlayerAPI',{}).get('ReadOnly',())
    build_planning=supports('native:buildings');army_planning=supports('native:army')

    def site_planning(world, actor, site=None, place=None, x=None, y=None, count=1):
        if site is None and (x is None or y is None):
            missing = [k for k, v in (('x', x), ('y', y)) if v is None]
            raise ToolArgumentError(
                '缺少参数：' + '、'.join(missing) + '（也可传 site 或 place 指定本国地名/坐标）',
                {'reason': 'bad_argument', 'missing': missing,
                 'available': ['count', 'place', 'site', 'x', 'y']},
            )
        if site is not None:
            site_id = _read(runtime.object_call, world, 'native:buildings', 'resolve_site', actor, site, None, None)
            x, y = _read(runtime.object_call, world, 'native:buildings', 'site', site_id).position
        data = _read(runtime.player_api(world, 'native:buildings').planning, actor, x, y) if build_planning else {}
        data['units'] = _read(runtime.player_api(world, 'native:army').planning, actor, x, y, count) if army_planning else []
        return data

    def site_rows(world, actor):
        return [s for s in _read(world.buildings.snapshot).sites if s.owner == actor]

    def quote(world, actor, action, site=None, place=None, x=None, y=None,
              kind=None, count=1, target=None, text='', text_length=None):
        if not hasattr(world.buildings, 'quote') or not hasattr(world.military, 'recruit_quote'):
            raise ValueError('本发行版没有 quote 预览实现')
        if action not in ('build', 'recruit', 'letter', 'borrow'):
            raise ValueError('action 须为 build/recruit/letter/borrow')
        if action == 'build':
            if not kind:
                raise ValueError('建造预览需要 kind（建筑短键或中文名）')
            try:
                if site is not None or x is not None or y is not None:
                    site_id = _read(world.buildings.resolve_site, actor, site, x, y)
                    data = _read(world.buildings.quote, actor, site_id, kind,
                                                 policy_pct=runtime.parameter(world, actor, 'build_cost_pct', 100))
                    data['position'] = list(_read(world.buildings.site, site_id).position)
                    return {'action': 'build', **data}
                rows = []
                for row in site_rows(world, actor):
                    try:
                        data = _read(world.buildings.quote, actor, row.id, kind,
                                                     policy_pct=runtime.parameter(world, actor, 'build_cost_pct', 100))
                        rows.append({'site': row.id, 'position': list(row.position),
                                     **{k: v for k, v in data.items() if k != 'site'}})
                    except ValueError as exc:
                        rows.append({'site': row.id, 'position': list(row.position),
                                     'error': str(exc)})
                return {'action': 'build', 'kind': kind, 'sites': rows}
            except ValueError as exc:
                return {'action': 'build', 'kind': kind, 'error': str(exc)}
        if action == 'recruit':
            integer(count, 1)
            kinds = [kind] if kind else ['native:infantry', 'native:militia', 'native:garrison-militia']
            if site is not None or x is not None or y is not None:
                try:
                    site_id = _read(world.buildings.resolve_site, actor, site, x, y)
                    return {'action': 'recruit',
                            **_read(world.military.recruit_quote, actor, site_id, kinds[0], count,
                                                           energy_short=_read(world.military.grid_short, actor))}
                except ValueError as exc:
                    return {'action': 'recruit', 'kind': kinds[0], 'error': str(exc)}
            rows = []
            for row in site_rows(world, actor):
                for unit_kind in kinds:
                    try:
                        rows.append({'site': row.id, 'position': list(row.position),
                                     **_read(world.military.recruit_quote, actor, row.id, unit_kind, count,
                                                                    energy_short=_read(world.military.grid_short, actor))})
                    except ValueError as exc:
                        rows.append({'site': row.id, 'position': list(row.position),
                                     'kind': unit_kind, 'error': str(exc)})
            return {'action': 'recruit', 'count': count, 'sites': rows}
        if action == 'letter':
            if not target:
                raise ValueError('信件预览需要 target（国家名或国家级 ID）')
            try:
                if runtime.dlc_enabled('diplomats') and target.startswith('diplomat:'):
                    data = _read(runtime.object_call, world, 'native:diplomats', 'court_letter_quote',
                                 actor, target, text, length=text_length)
                    return {'action': 'letter', **data}
                length = text_length if text_length is not None else len(text or '')
                data = _read(world.intelligence.letter_fee, actor, target, text, length=length)
                data['action'] = 'letter'
                data['cash'] = data.get('budget', {}).get(data.get('currency'), 0)
                data['can_send'] = data['cash'] >= data['fee']
                return data
            except ValueError as exc:
                return {'action': 'letter', 'target': target, 'error': str(exc)}
        return {'action': 'borrow', **_read(world.bank.borrow_quote, actor)}

    planning_params = location_parameters({
        'type': 'object',
        'properties': {
            'x': {'type': 'integer'},
            'y': {'type': 'integer'},
            'count': {'type': 'integer', 'minimum': 1},
        },
        'required': [],
        'additionalProperties': False,
    })
    planning = (Tool(
        'site_planning', site_planning,
        owner='native:buildings' if build_planning else 'native:army',
        api=('planning',),
        covers=(('native:army', 'planning'),) if build_planning and army_planning else (),
        read_only=True, panel=True, hidden=True,
        adapter=site_arguments,
        parameters=planning_params,
        description='按单格预览指定本国地块的建设与征兵候选、实付造价、要求、材料缺口和本期额度（传 site/place 或 x、y）；只读，不扣款，不查询他国或未知地块。',
    ),) if build_planning or army_planning else ()
    return planning+(
        Tool('quote', quote, owner='native:buildings', read_only=True, panel=True, hidden=True,
             adapter=site_arguments, content_parameters=('kind',), normalizers={'target': contact_reference},
             parameters={'type': 'object', 'properties': {
                 'action': {'type': 'string', 'enum': ['build', 'recruit', 'letter', 'borrow']},
                 'site': {'type': 'string', 'description': '地名、坐标串或 名字(x, y)'},
                 'place': {'type': 'string', 'description': 'site 同义'},
                 'x': {'type': 'integer', 'minimum': 0},
                 'y': {'type': 'integer', 'minimum': 0},
                 'kind': {'type': 'string', 'description': '建筑/兵种短键或中文显示名'},
                 'count': {'type': 'integer', 'minimum': 1},
                 'target': {'type': 'string', 'description': '信件目标国家名或 ID'},
                 'text': {'type': 'string', 'description': '信件正文（仅用于计费）'},
                 'text_length': {'type': 'integer', 'minimum': 0},
             }, 'required': ['action'], 'additionalProperties': False},
             description='只读预览：action=build（需 kind，可选 site）看实付造价；action=recruit（可选 kind、site、count）看可征站点/材料/额度；action=letter（需 target，可选 text/text_length）看信件费用；action=borrow 看授信/手续费/是否可借。不改变世界。'),
    )


def _quote(data, args, actor, ctx):
    if not isinstance(data, dict):
        return None
    action = data.get('action')
    if action == 'build':
        if 'sites' in data:
            lines = [f'【建造预览】{ctx.label("content", data.get("kind", ""))}｜各站点']
            for row in data['sites']:
                place = ctx.pos(row.get('position'))
                if row.get('error'):
                    lines.append(f'{place}｜不可：{ctx.label("receipt", row["error"])}')
                else:
                    lines.append(f'{place}｜实付 {_costs(row.get("costs"), ctx)}｜'
                                 f'地形惩罚 {_fmt(row.get("penalty"), ctx)}%｜'
                                 f'折扣 {_fmt(row.get("discount"), ctx)}%')
            return '\n'.join(lines)
        if data.get('error'):
            return '【建造预览】不可：' + ctx.label('receipt', data['error'])
        return (f'【建造预览】{ctx.label("content", data.get("kind", ""))} @ {ctx.pos(data.get("position"))}｜'
                f'实付 {_costs(data.get("costs"), ctx)}｜惩罚 {_fmt(data.get("penalty"), ctx)}%｜'
                f'折扣 {_fmt(data.get("discount"), ctx)}%')
    if action == 'recruit':
        if 'sites' in data:
            lines = ['【征兵预览】可征站点']
            for row in data['sites']:
                place = ctx.pos(row.get('position'))
                if row.get('error'):
                    lines.append(f'{place}｜{ctx.label("content", row.get("kind", ""))}｜不可：{ctx.label("receipt", row["error"])}')
                else:
                    lines.append(f'{place}｜{ctx.label("content", row.get("kind", ""))}｜'
                                 f'材料 {_costs(row.get("costs"), ctx)}｜本回合余 {row.get("quota")}')
            return '\n'.join(lines)
        if data.get('error'):
            return '【征兵预览】不可：' + ctx.label('receipt', data['error'])
        return (f'【征兵预览】{ctx.label("content", data.get("kind", ""))} @ {ctx.pos(data.get("position"))}｜'
                f'材料 {_costs(data.get("costs"), ctx)}｜本回合余 {data.get("quota")}')
    if action == 'letter':
        if data.get('error'):
            return '【信件预览】不可：' + ctx.label('receipt', data['error'])
        if data.get('send_with'):
            state = '可寄' if data['can_send'] else '国库金币不足'
            return (f'【信件预览】→{data["name"]}（{data["target"]}）｜{data["length"]} 字｜'
                    f'费用 {ctx.money(data["fee"])}｜国库 {ctx.money(data["cash"])}｜{state}｜'
                    f'第 {data["arrival"]} 回合国事结束后送达｜请用 {data["send_with"]}')
        return (f'【信件预览】→{ctx.name(data.get("target"), ctx._names)}｜{data.get("length")} 字｜'
                f'费用 {data.get("fee")}｜现金 {data.get("cash")}｜'
                f'{"可发" if data.get("can_send") else "现金不足"}')
    if action == 'borrow':
        loan = data.get('loan')
        status = '可借' if data.get('can_borrow') else ('已有未清贷款' if loan else '现金不足或额度为 0')
        return (f'【借款预览】额度 {_fmt(data.get("credit"), ctx)}｜手续费 {data.get("fee")}｜'
                f'现金 {_fmt(data.get("cash"), ctx)}｜{status}｜期限 {data.get("loan_term")}｜'
                f'利率 {_fmt(data.get("loan_rate"), ctx)}')
    return None


def _site_requirements(row, ctx):
    conditions = []
    for req in row['requirements']:
        name = req['text']
        if name.startswith(('每地块每回合只能施工一次', '建筑位 ')):
            continue
        if name == '本地资源容量':
            if not req['met']:
                conditions.append(f'本地{ctx.label("content",req["resource"])}已占{req["current"]}/{req["required"]}')
        elif 'resource' in req:
            if not req['met']:
                gap = req['required'] - req['current']
                conditions.append(f'缺{ctx.label("content",req["resource"])}{_fmt(gap,ctx)}')
        else:
            conditions.append(name if req['met'] else f'未满足「{name}」')
    if row.get('reason'):
        conditions.append(ctx.label('receipt', row['reason']))
    return '，'.join(conditions)


def _site_planning(data, args, actor, ctx):
    if not isinstance(data, dict) or 'units' not in data:
        return None
    place = ctx.pos(data.get('position'), args, actor)
    lines = [f'【{place}的施工与征召预览】']
    buildings, units = data.get('buildings', ()), data['units']
    if 'space' in data:
        space = data['space']
        order = '可排队' if data['queued'] else ('本期可动工' if space['order_remaining'] else '本期不可再动工')
        lines.append(f'第{data["period"]}回合，建筑位占{data["occupied"]}/{data["capacity"]}，'
                     f'已落成{data["completed"]}处、在建{space["construction"]}处、待建{space["pending"]}处。'
                     f'{order}，地形造价加成{data["penalty"]}%。')
        if space['resources']:
            values = '、'.join(f'{ctx.label("content",r["resource"])}占{r["used"]}/{r["capacity"]}，余{r["free"]}'
                               for r in space['resources'])
            lines.append(f'本地资源容量：{values}。')
    wallet = {req['resource']:req['current'] for row in (*buildings,*units) for req in row['requirements']
              if req['text'] in ('建造材料','征召材料')}
    if wallet:
        lines.append(f'可用库存：{_costs(wallet,ctx)}。')
    for row in buildings:
        name = ctx.label('content',row['kind'])
        price = row.get('price')
        label = '可建' if row['available'] else '暂不可建'
        parts = [f'{name} {label}']
        if price is not None:
            if row['leveled']:
                parts[0] = f'{name}第{price["level"]}级 {label}'
            parts.append(f'实付 {_costs(price["costs"],ctx) or "零"}')
            if row.get('base_costs') != price['costs']:
                parts.append(f'基价 {_costs(row["base_costs"],ctx) or "零"}')
            if price['discount']:
                parts.append(f'折扣{price["discount"]}%')
            if price['policy_pct'] != 100:
                parts.append(f'政策倍率{price["policy_pct"]}%')
            after = row.get('price_after_academy')
            if after and after['costs'] != price['costs']:
                parts.append(ctx.text('tool.site_planning.after_academy',
                                      name=ctx.label('content','native:academy'),
                                      costs=_costs(after['costs'],ctx) or '0'))
        if conditions := _site_requirements(row,ctx):
            parts.append(conditions)
        lines.append('，'.join(parts)+'。')
    for row in units:
        name = ctx.label('content',row['kind'])
        status = '可征' if row['available'] else '暂不可征'
        costs = _costs(row['costs'],ctx) or '零'
        conditions = _site_requirements(row,ctx)
        lines.append(f'{status}{name}{row["count"]}支，材料 {costs}，余下额度{row["quota"]}'
                     + (f'，{conditions}。' if conditions else '。'))
    started = {}
    for row in data.get('orders',()):
        if row['status']=='construction':
            started[row['id']] = row
            continue
        status = '可开工' if row['can_start'] else row['reason'] or '等待开工'
        cancel = f'可取消，返还 {_costs(row["refunds"],ctx) or "零"}' if row['can_cancel'] else row['cancel_reason']
        grade = f'第{row["level"]}级' if row['level']>1 else ''
        lines.append(f'待建 #{row["id"]} {ctx.label("content",row["kind"])}{grade}，第{row["queued_period"]}期排入本格第{row["line_position"]}项'
                     f'，已预付 {_costs(row["paid"],ctx) or "零"}，{status}，{cancel}。')
    unfinished = {row['id']:row['remaining'] for row in data.get('construction',())}
    if data.get('demolitions'):
        lines.append('现有建筑与拆除条件')
    for row in data.get('demolitions',()):
        kind = ctx.label('content',row['kind'])
        level = f'第{row["level"]}级' if row['level']>1 else ''
        remaining = unfinished.get(row['id'])
        status = '已落成' if row['completed'] else f'施工余{remaining}期' if remaining else '施工中'
        if order := started.get(row['id']):
            if order['paid']:
                status += f'，已付 {_costs(order["paid"],ctx)}'
        effect = ('拆除或撤销返还 '+(_costs(row['refunds'],ctx) or '零') if row['available']
                  else row.get('reason') or '暂不可拆除')
        lines.append(f'#{row["id"]} {kind}{level}，{status}，{effect}。')
    return '\n'.join(lines)


PANELS = {'quote': _quote, 'site_planning': _site_planning}
RECEIPTS = {}
CAPTIONS = {}
