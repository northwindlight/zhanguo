"""Panel names, arguments and constraints all come from the panel tools."""
from copy import deepcopy
from engine.runtime import Tool, ToolArgumentError


def _strip_meta(prop):
    return {k: v for k, v in prop.items() if k != 'description'}


def _merge_property(properties, key, prop):
    prop = deepcopy(prop)
    if key not in properties:
        properties[key] = prop
        return
    current = properties[key]
    if current == prop or _strip_meta(current) == _strip_meta(prop):
        return
    if (current.get('type') == prop.get('type') == 'string'
            and (_strip_meta(current).keys() | _strip_meta(prop).keys()) == {'type', 'enum'}):
        if 'enum' in current and 'enum' in prop:
            current['enum'] = list(dict.fromkeys([*current['enum'], *prop['enum']]))
        else:
            current.pop('enum', None)
            current.pop('description', None)
        return
    variants = [deepcopy(v) for v in current.get('anyOf', [current])]
    incoming = [deepcopy(v) for v in prop.get('anyOf', [prop])]
    for item in incoming:
        core = _strip_meta(item)
        if any(_strip_meta(v) == core or
               ('type' in core and _strip_meta(v) == {'type': core['type']})
               for v in variants):
            continue
        variants.append(item)
    properties[key] = variants[0] if len(variants) == 1 else {'anyOf': variants}


def _required_hint(params):
    parts = list(params.get('required') or ())
    for key in ('oneOf', 'anyOf'):
        alts = []
        for option in params.get(key) or ():
            req = [r for r in (option.get('required') or ()) if r not in parts]
            if req:
                alts.append('、'.join(req))
        if alts:
            if set(alts) == {'site', 'place', 'x、y'}:
                parts.append('site/place 或 x、y')
            else:
                parts.append(' 或 '.join(alts))
    return ('（需 ' + '、'.join(parts) + '）') if parts else ''


def _parameters(runtime, panels, world=None, actor=None):
    properties, branches, names, lines = {}, [], [], []
    actor_fields = []
    for name, tool in panels.items():
        if world is not None and not runtime.tool_available(world, actor, tool.name):
            continue
        schema = tool.schema()
        if world is not None and tool.schema_for_actor:
            schema = tool.schema_for_actor(world, actor, schema)
        params = schema['function']['parameters']
        for key in tool.content_parameters:
            prop = params.get('properties', {}).get(key, {})
            if 'enum' in prop:
                prop['enum'] = [runtime.content.key(k) for k in prop['enum']]
        for key, prop in params.get('properties', {}).items():
            _merge_property(properties, key, prop)
        hint = _required_hint(params)
        lines.append(name + hint + '：' + panels[name].description)
        # 与 commands.py 伞工具一致：顶层放参数并集，分支只保留 panel 枚举、必填项和布尔约束，
        # 避免把各面板完整的 properties 描述和长枚举重复塞两遍淹没分支 required。
        branch = {
            'properties': {'panel': {'enum': [name]}},
            'required': list(dict.fromkeys(('panel', *params.get('required', ())))),
        }
        for key in ('oneOf', 'anyOf', 'allOf'):
            if key in params:
                branch[key] = deepcopy(params[key])
        if world is not None:
            actor_fields.append(params.get('properties', {}))
        branches.append(branch)
        names.append(name)
    # The release manifest carries the union. In the player's schema, preserve
    # narrower constraints (e.g. intel.kind vs quote.kind) after merging.
    for branch, fields in zip(branches, actor_fields):
        for key, prop in fields.items():
            if _strip_meta(prop) != _strip_meta(properties[key]):
                branch['properties'][key] = prop
    properties['panel'] = {'type': 'string', 'enum': names, 'description': '\n'.join(lines)}
    return {'type': 'object', 'properties': properties, 'required': ['panel'],
            'oneOf': branches, 'additionalProperties': False}


def build(runtime, specs):
    panels = {('map' if tool.name == 'view' else tool.name): tool for tool in specs if tool.panel}

    def query(world, actor, **arguments):
        panel = arguments.pop('panel', None)
        target = panels.get(panel)
        if target is None:
            raise ValueError('未知面板：' + str(panel) + '；可用：' + '、'.join(sorted(panels)))
        schema = target.schema()
        if target.schema_for_actor:
            schema = target.schema_for_actor(world, actor, schema)
        params = schema['function']['parameters']
        hint = _required_hint(params)
        accepted = set(params.get('properties') or ())
        # 并集广告、按选中 panel 过滤：不是该 panel 的参数静默丢弃；
        # 顶层 truly unknown 参数仍由 query 自己的 schema 拒绝。
        forwarded = {key: value for key, value in arguments.items() if key in accepted}
        try:
            return runtime.call(world, actor, target.name, forwarded)
        except ToolArgumentError as exc:
            msg = str(exc)
            if hint and (exc.details or {}).get('missing'):
                raise ToolArgumentError(
                    f'{msg}；panel={panel}{hint}，请与 panel 同级平铺传参（勿外包 arguments）',
                    exc.details,
                ) from exc
            raise

    def schema_for_actor(world, actor, schema):
        schema['function']['parameters'] = _parameters(runtime, panels, world, actor)
        return schema

    return Tool('query', query, owner='native:query', read_only=True,
                parameters=_parameters(runtime, panels), argument_types={'panel': str}, schema_for_actor=schema_for_actor,
                description='只读查询统一入口：panel 选面板，带「（需 …）」的面板须与 panel 同级平铺传入对应参数（勿外包 arguments）；'
                            '已有资料无需重复查询；按单格查询用 tile 或 site_planning，其余面板按全国或整类返回。')


RECEIPTS = {}
CAPTIONS = {'query': lambda args, actor, receipt, ctx: ctx.text('tool.caption.query')}
PANELS = {}
