"""Explicit copy upgrade for known native/experimental saves; loading stays strict."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

from engine.building import integer
from engine.session import SaveFormatError
from engine.runtime import ModError
from mods.dlc import canonical_dependencies


LEGACY_MANIFESTS={
    '9c67856fdf79f15382d80802ba1f116196105a7eaec384b71ffef6296cf57f07':'native',
    '6ee31c429fcea96b5da5cb0976da96993c8c0deb3ee383e37ef14e87eb5bb7a1':'experimental',
}
PRODUCTION_MANIFESTS={
    '120bd26f256c0fe2be1f62796d306858ee614f85ad309d20a92b162837bf2161':'native',
    '9bd568a9de45c017fe557b1653a1c439f8e75a89e595f5df882521b88e878519':'experimental',
}
CURRENT_MANIFESTS={
    '2a92069a3fdfe521a50c471c74836e8cc20b8d30523a7899daf0e649b3818313':'native',
    '77c0981ebafa5c4c169726e1e27a9b3c6d5a38046e3cd4aa6c6dc469f18d8f82':'experimental',
    '1c2b3fb38cd154d28034bc1558019043501901f23bc882aad39d32e938c1e22a':'native',
    **dict.fromkeys((
        'fe88211c056f508d494db9f027c14193cd909633a726db7242317eb4811dd92c',
        '6e5d6783d06d44bc781c4fc2bdafec2ed23f69e2ffeec85311e93e6f0071761e',
        'c23a584096d868ea1eee81ced0525324a8992d42d1bfabec132056a6d90ecf88',
        '0ffae716ce3bf9747e24b213dd675ef0d1c2329a580eb14338be8bd8d91ed736',
        '0b1939360a303772fe91e382ebb1186fe9328e6148bc1610faa1b34703d51c08',
        '2b278063ab5a667808436092286f4692d467727929b89a849db5ece7c9cb160e',
        'a28ec69c14699ad205b5c0648ba761da2d7bca8220ec0708fc70a6d7fe1b4b6f',
        '557f214bc06d6dbfa45c599fa6772501fc00e5e725b33b75ce4f472844e25495',
    ),'experimental'),
}

QUEUE_MODULE_VERSIONS={
    'native:army':'2.16.0', 'native:territory':'2.6.0',
    'native:economy':'1.7.0', 'native:economy-queries':'1.12.0',
}


def _before_garrison(current):
    """Rebuild just the previous native contract, retaining all DLC and feature choices."""
    previous=deepcopy(current)
    if previous['content'].pop('native:garrison-militia',None)!='native:army':return None
    versions={'native:army':('2.18.0','2.17.0'),'native:buildings':('2.15.0','2.14.0')}
    for row in previous['mods']:
        if row['id'] in versions:
            new,old=versions.pop(row['id'])
            if row['version']!=new:return None
            row['version']=row['declaration']['Mod']['Version']=old
    if versions:return None
    for tool in previous['tools']:
        f=tool['function']
        if f['name'] not in ('military','query'):continue
        props=f['parameters']['properties']
        if f['name']=='military':
            kinds=props['kind']['enum']
            if 'native:garrison-militia' not in kinds:return None
            kinds.remove('native:garrison-militia')
            action=props['action']
            action['description']=action['description'].replace('兵营、军屯或城堡征兵','兵营或军屯征兵')
        else:
            panel=props['panel']
            panel['description']=panel['description'].replace('市政厅半供、免供','军屯免供')
    return previous


def _before_query_slimming(runtime, current):
    """Rebuild the exact previous read-only contract, including optional panels."""
    previous = deepcopy(current)
    query = next(t['function'] for t in previous['tools'] if t['function']['name'] == 'query')
    query['description'] = ('只读查询统一入口：panel 选面板，其余参数、必填项和说明见对应分支。'
                            '已有资料无需重复查询；唯一按单格查询的是 tile。')
    params = query['parameters']
    names = params['properties']['panel']['enum']
    properties, branches, lines = {}, [], []
    for name in names:
        tool = runtime.panel_map['view' if name == 'map' else name]
        branch = tool.schema()['function']['parameters']
        description = tool.description
        if name == 'tile':
            description = description.replace('按单格查询可见地块详情：place/site', '唯一按单格查询的工具：place')
        elif name == 'site_planning':
            branch.pop('oneOf')
            for key in ('site', 'place'):
                del branch['properties'][key]
            branch['required'] = ['x', 'y']
            description = '本国地块的建设与征兵候选、实际价格变化、要求、材料缺口和本期额度；只读，不扣款，不查询他国或未知地块。'
        elif name == 'quote':
            description = '只读预览：action=build 看地块实付造价；action=recruit 看可征站点/材料/额度；action=letter 看信件费用；action=borrow 看授信/手续费/是否可借。不改变世界。'
        lines.append(name + '：' + description)
        for key, prop in branch.get('properties', {}).items():
            if key in tool.content_parameters and 'enum' in prop:
                prop['enum'] = [runtime.content.key(k) for k in prop['enum']]
            current_prop = properties.setdefault(key, prop)
            variants = current_prop.get('anyOf', [current_prop])
            if current_prop != prop and prop not in variants:
                properties[key] = {'anyOf': [*variants, prop]}
        branch.setdefault('properties', {})['panel'] = {'enum': [name]}
        branch['required'] = ['panel', *branch.get('required', ())]
        branch.pop('additionalProperties', None)
        branches.append(branch)
    properties['panel'] = {'type': 'string', 'enum': names, 'description': '\n'.join(lines)}
    params.update(properties=properties, oneOf=branches)
    return previous


def _previous_recruitment_manifest(old, current):
    """Recognize the previous queue contract across the configured feature combinations."""
    if not isinstance(old,dict) or old.keys()!=current.keys():return False
    if any(old[key]!=current[key] for key in current.keys()-{'mods','tools','panels'}):return False
    if old['panels']!=sorted([*current['panels'],'recruitment_queue']):return False
    try:
        versions={row['id']:row['version'] for row in old['mods']}
        if any(versions.get(key)!=version for key,version in QUEUE_MODULE_VERSIONS.items()):return False
        def mods(rows):return [row for row in rows if row['id'] not in QUEUE_MODULE_VERSIONS]
        def tools(rows):return [row for row in rows if row['function']['name'] not in ('military','query')]
        return (len(old['mods'])==len(current['mods']) and mods(old['mods'])==mods(current['mods'])
                and len(old['tools'])==len(current['tools']) and tools(old['tools'])==tools(current['tools']))
    except (KeyError,TypeError,AttributeError):
        return False


def _refund_recruitment(host, orders, next_id):
    military=host.world.military
    integer(next_id,1)
    if not isinstance(orders,list):raise ValueError('Invalid recruit queue')
    seen=set()
    refunds=[]
    for order in orders:
        if not isinstance(order,dict) or order.keys()!={'id','owner','site','kind','total','remaining','period','unit_costs'}:
            raise ValueError('Invalid recruit order')
        identity=integer(order['id'],1)
        remaining=integer(order['remaining'],1)
        owner=order['owner'];kind=order['kind']
        if (identity in seen or identity>=next_id or remaining>integer(order['total'],1)
                or integer(order['period'])>host.clock() or owner not in host.actors()
                or kind not in host.world.units.type_ids
                or host.world.buildings.site(order['site']).owner!=owner):
            raise ValueError('Invalid recruit queue progress')
        seen.add(identity)
        costs=military.recruit_costs(owner,kind)
        if costs!=order['unit_costs'] or any(type(amount) is not int for amount in order['unit_costs'].values()):
            raise ValueError('Recruit prepayment differs from its recipe')
        refunds.append({'owner':owner,'debits':{},'credits':{resource:amount*remaining for resource,amount in costs.items()}})
    if refunds:host.world.resources.exchange_batch(refunds)


def with_pending_queue_features(data,cfg):
    try:
        modules=data.get('modules',{})
        required={
            'construction_queue':bool(modules.get('native:buildings',{}).get('queued')),
            'march_orders':bool(modules.get('native:army',{}).get('military',{}).get('march_orders')),
        }
    except AttributeError:return cfg  # The save validator reports malformed module data.
    flags=cfg.get('experimental_features',{})
    if not isinstance(flags,dict):return cfg
    additions={key:True for key,pending in required.items() if pending and key not in flags}
    return {**cfg,'experimental_features':{**flags,**additions}} if additions else cfg


def prepare_upgrade(data, cfg):
    """Validate the entire copied session without running players or settlement."""
    from host import GameHost, ROOT
    from engine.runtime import Runtime
    from mods.experimental.assembly import FEATURES, QUEUE_FEATURES
    if not isinstance(data,dict):raise SaveFormatError('存档须为完整Session对象')
    digest=hashlib.sha256(json.dumps(data.get('dependencies'),sort_keys=True,separators=(',',':'),ensure_ascii=False).encode()).hexdigest()
    configured=GameHost.prepare(cfg)
    runtime=configured.runtime
    manifest=runtime.dependency_manifest()
    old_dependencies=canonical_dependencies(data.get('dependencies'))
    prior=_before_garrison(manifest)
    compatible=prior is not None and old_dependencies==prior
    if not compatible and runtime.distribution['Id'] in ('native','experimental'):
        previous=_before_query_slimming(runtime,manifest)
        compatible=old_dependencies==previous or (prior is not None and old_dependencies==_before_garrison(previous))
    previous_queue=_previous_recruitment_manifest(old_dependencies,manifest) or (
        prior is not None and _previous_recruitment_manifest(old_dependencies,prior))
    edition=LEGACY_MANIFESTS.get(digest) or PRODUCTION_MANIFESTS.get(digest) or CURRENT_MANIFESTS.get(digest)
    if compatible or previous_queue:edition=runtime.distribution['Id']
    if edition is None:raise SaveFormatError('不是已知存档清单，拒绝猜测升级；请保留对应旧发行包')
    filename='mods.toml' if edition=='native' else 'mods.experimental.toml'
    canonical=Runtime.load(ROOT/filename,configuration=cfg) if runtime.distribution['Id']==edition else None
    if canonical is None or runtime.dependency_manifest()!=canonical.dependency_manifest():
        raise SaveFormatError('配置选择的发行版与旧存档不同，不能在升级时混用规则')
    old_distribution=old_dependencies['distribution']
    if old_distribution.get('DLC',{})!=runtime.distribution.get('DLC',{}):
        raise SaveFormatError('升级时须保留旧存档的 DLC 及其版本')
    if edition=='experimental':
        old=old_distribution.get('Features',{})
        for key in FEATURES.keys()-QUEUE_FEATURES.keys():
            if runtime.feature_enabled(key)!=old.get(key,FEATURES[key]['default']):
                raise SaveFormatError('升级时须保留旧存档的已有实验服务')
    candidate=deepcopy(data);candidate['dependencies']=manifest
    try:
        military=candidate['modules']['native:army']['military']
        if not compatible and not previous_queue and digest not in CURRENT_MANIFESTS and 'march_orders' in military:raise SaveFormatError('旧依赖下已有新版军令字段，拒绝覆盖')
        if digest in LEGACY_MANIFESTS:
            if 'queued' in candidate['modules']['native:buildings'] or {'recruit_queue','next_recruit_order'} & military.keys():
                raise SaveFormatError('旧依赖下已有新版队列字段，拒绝覆盖或猜测状态')
            candidate['modules']['native:buildings']['queued']=[]
        if not compatible and not previous_queue and digest not in CURRENT_MANIFESTS:military['march_orders']=[]
        orders=military.pop('recruit_queue',[])
        next_order=military.pop('next_recruit_order',1)
    except (KeyError,TypeError,AttributeError) as exc:raise SaveFormatError('旧存档模块结构不完整') from exc
    host=GameHost(configured)
    try:
        host.session.restore(candidate)
        _refund_recruitment(host,orders,next_order)
        candidate['modules']['native:resources']=host.world.resources.to_save()
    except (ValueError,TypeError,KeyError,ModError) as exc:raise SaveFormatError('升级副本校验失败：'+str(exc)) from exc
    restored=host.to_save()
    if restored!=candidate:raise SaveFormatError('升级意外改变既有游戏状态，拒绝输出')
    return restored


def upgrade_copy(source, destination, cfg):
    source=Path(source);destination=Path(destination)
    if destination.exists():raise FileExistsError('升级只写新文件，请选择未使用的副本路径')
    data=prepare_upgrade(json.loads(source.read_text(encoding='utf-8')),cfg)
    destination.parent.mkdir(parents=True,exist_ok=True)
    created=False
    try:
        # Exclusive creation never overwrites a concurrent file.
        with destination.open('x',encoding='utf-8') as stream:
            created=True;json.dump(data,stream,ensure_ascii=False,indent=2);stream.write('\n')
    except Exception:
        if created:destination.unlink(missing_ok=True)
        raise
    return destination
