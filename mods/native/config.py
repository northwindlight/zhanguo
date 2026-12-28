"""Native owns national scenarios; components own their inherited settings."""
import hashlib
from engine.config import ConfigError, Field, Schema
from ui import configure_components
from engine.identifiers import content_id
from mods import dlc
from mods.experimental.assembly import QUEUE_FEATURES, selection as select_features

SCENARIO=Schema({'map_size':Field((int,),minimum=1),'seed':Field((int,),nullable=True),
                 'scenario':Field((str,))})
ACTOR=Schema({'name':Field((str,)), 'client':Field((str,)),
              'enabled':Field((bool,)), 'appearance':Field((str,),choices=('initial','scheduled','manual')),
              'enable_turn':Field((int,),minimum=0), 'enable_turn_max':Field((int,),minimum=0),
              'resources':Field((dict,)), 'polity':Field((str,)),
              'start_gold':Field((int,),minimum=0),'start_supply':Field((int,),minimum=0),
              'start_cavalry':Field((int,),minimum=0)})


def require_ready(cfg,*,runtime):
    from clients.config import require_model_fields
    require_model_fields(cfg,clients=runtime.distribution.get('ClientFactories',{}))
    from clients.external_agent_cli import executable_path
    for index,item in enumerate(cfg['nations']):
        if not item.get('enabled', True):
            continue
        for suffix,role in (('',item),('.monarch',item.get('monarch',{}))):
            if item['client']=='llm' and role.get('provider')=='codebuddy':
                profile={**role,'agent':'codebuddy'}
            elif role.get('client')=='external_agent' and role.get('agent')=='codebuddy':
                profile=role
            else:
                continue
            try:
                executable_path(profile)
            except FileNotFoundError as exc:
                raise ConfigError(f'config.nations[{index}]{suffix}: {exc}') from exc
    if runtime.dlc_enabled(dlc.COUNCIL):
        for index, item in enumerate(cfg['nations']):
            if item.get('enabled', True) and item['client'] in ('llm','rule') and 'monarch' not in item:
                reviewer = item['parliament']['reviewer']
                require_model_fields({'nations': [{**reviewer, 'client':'llm', 'name':item['name']+'的议会审查模型'}]},
                                     path=f'config.nations[{index}].parliament.reviewer')
    if runtime.dlc_enabled(dlc.DIPLOMATS):
        from mods.dlc.diplomats.config import require_ready as require_diplomats
        require_diplomats(cfg)


def normalize(cfg,*,runtime,overrides,features=QUEUE_FEATURES):
    edition=runtime.distribution.get('Id')
    if dlc.available(edition):
        options={**cfg,**overrides}
        enabled=select_features(options,features)
        if enabled!=runtime.distribution.get('Features',{}):
            raise ConfigError('config.experimental_features: 与已装配的发行版不一致')
        selected=dlc.selection(options,edition)
        if selected!=runtime.distribution.get('DLC',{}):
            raise ConfigError('config.dlc: 与已装配的发行版不一致')
        cfg={**cfg}
        if 'experimental_features' in options or edition=='experimental':
            cfg['experimental_features']=enabled
        if selected or 'dlc' in options:
            cfg['dlc']=list(selected)
        overrides={key:value for key,value in overrides.items() if key not in ('experimental_features','dlc')}
    cfg=SCENARIO.normalize(cfg,overrides=overrides)
    entries=cfg.get('nations')
    if not isinstance(entries,list) or not entries:raise ConfigError('config.nations: expected nonempty list')
    ids=set();names=set()
    for index,item in enumerate(entries):
        path=f'config.nations[{index}]'
        item=ACTOR.normalize(item,path=path)
        if not item.get('name','').strip():raise ConfigError(f'{path}.name: expected display name')
        try:item['id']=content_id(item.get('id') or 'scenario:nation-'+hashlib.sha256(item['name'].encode()).hexdigest()[:12])
        except (TypeError,ValueError):raise ConfigError(f'{path}.id: invalid content id') from None
        if item['id'] in ids or item['name'] in names:raise ConfigError(f'{path}: duplicate configured nation')
        ids.add(item['id']);names.add(item['name'])
        item['client']=item.get('client') or ('llm' if item.get('api_key',cfg.get('api_key')) else 'rule')
        if item['client'] not in runtime.distribution.get('ClientFactories',{}) and item['client'] not in ('llm','rule'):
            raise ConfigError(f'{path}.client: factory not declared')
        for field in ('mods','experimental_features','dlc','diplomats'):
            if field in item:raise ConfigError(f'{path}.{field}: 请在配置顶层填写')
        if 'monarch' in item:
            if item['client']!='llm' or not runtime.dlc_enabled(dlc.ORCHESTRATION):
                raise ConfigError(f'{path}.monarch: 仅启用君臣编排 DLC 的 LLM 席位可以配置君主')
            from clients.config import normalize as normalize_llm
            item['monarch']=normalize_llm(item['monarch'],path=path+'.monarch')
        if item.get('enable_turn_max',item.get('enable_turn',0))<item.get('enable_turn',0):
            raise ConfigError(f'{path}.enable_turn_max: earlier than enable_turn')
        policy=runtime.find_policy(item['polity']) if item.get('polity') else None
        if item.get('polity') and policy is None:raise ConfigError(f'{path}.polity: scope module not loaded')
        item.setdefault('appearance',policy.declaration.get('Policy',{}).get('Appearance','scheduled') if policy else 'initial')
        entries[index]=item
    humans=[n for n in entries if n['client']=='human' and n.get('enabled',True)]
    if len(humans)>1:raise ConfigError('config.nations: 当前只支持单机一位真人')
    if humans and humans[0].get('appearance')!='initial':
        raise ConfigError('config.nations: 真人须在开局登场')
    cfg=configure_components(cfg,entries,runtime=runtime,overrides=overrides,path='config.nations',fields=SCENARIO.fields)
    if runtime.dlc_enabled(dlc.DIPLOMATS):
        from mods.dlc.diplomats.config import normalize as normalize_diplomats
        return normalize_diplomats(cfg)
    if 'diplomats' in cfg:
        raise ConfigError('config.diplomats: 须先启用「纵横家」DLC')
    return cfg
