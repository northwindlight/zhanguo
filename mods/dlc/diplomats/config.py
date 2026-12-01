"""Independent model configuration for landless visitors."""
import hashlib

from clients.config import normalize as normalize_llm, model_issues
from engine.config import ConfigError, Field, Schema
from engine.identifiers import content_id

ZHOU = 'scenario:zhou'
START_GOLD = 200
SCHEMA = Schema({'name': Field((str,)), 'id': Field((str,)),
                 'start_gold': Field((int,), minimum=0, maximum=2**53 - 1),
                 'max_steps': Field((int,), minimum=1), 'client': Field((str,), choices=('llm',)),
                 'private_persona': Field((str,)), 'persona_since': Field((int,), minimum=0)})


def normalize(cfg):
    if type(cfg.setdefault('diplomat_strategy_book', True)) is not bool:
        raise ConfigError('config.diplomat_strategy_book: 须为布尔值')
    if 'diplomat_library' in cfg:
        path = cfg['diplomat_library']
        if not isinstance(path, str) or not path.strip() or '\x00' in path:
            raise ConfigError('config.diplomat_library: 请输入图书馆文件路径')
    rows = cfg.get('diplomats', [])
    if not isinstance(rows, list):
        raise ConfigError('config.diplomats: 须为模型角色列表')
    if rows and not any(n['id'] == ZHOU and n.get('enabled', True) and n['appearance'] == 'initial'
                        for n in cfg['nations']):
        raise ConfigError('config.diplomats: 周王室（scenario:zhou）须在开局登场')
    seen = set()
    names = set()
    model_sessions = {session for n in cfg['nations'] for profile in (n, n.get('monarch', {}))
                      if (session := profile.get('opencode_session'))}
    result = []
    for index, row in enumerate(rows):
        path = f'config.diplomats[{index}]'
        row = SCHEMA.normalize(row, path=path)
        name = row.get('name', '').strip()
        if not name or len(name) > 40 or not name.isprintable() or name in names:
            raise ConfigError(f'{path}.name: 须为不重复的 1–40 字姓名')
        ident = row.get('id', 'diplomat:person-' + hashlib.sha256(name.encode()).hexdigest()[:12])
        try:
            ident = content_id(ident)
        except ValueError:
            raise ConfigError(f'{path}.id: 须为有效的 diplomat: 标识') from None
        if not ident.startswith('diplomat:') or ident in seen:
            raise ConfigError(f'{path}.id: 须为不重复的 diplomat: 标识')
        if any(n['id'] == ident for n in cfg['nations']):
            raise ConfigError(f'{path}.id: 与国家标识重复')
        seen.add(ident)
        names.add(name)
        row.update(id=ident, name=name)
        row.setdefault('start_gold', START_GOLD)
        row.setdefault('max_steps', 12)
        profile = normalize_llm(row, defaults=cfg, path=path)
        profile.pop('opencode_session', None)
        if session := row.get('opencode_session'):
            if session in model_sessions:
                raise ConfigError(f'{path}.opencode_session: 每名角色须使用独立会话')
            profile['opencode_session'] = session
            model_sessions.add(session)
        result.append(profile)
    cfg['diplomats'] = result
    return cfg


def require_ready(cfg):
    for index, row in enumerate(cfg.get('diplomats', [])):
        issues = model_issues({'nations': [{**row, 'client': 'llm'}]})
        if issues:
            missing = '、'.join(issues[0][2])
            raise ConfigError(f'config.diplomats[{index}]（{row["name"]}）：缺少 {missing}')


def require_nations(cfg):
    active = [n for n in cfg['nations'] if n.get('enabled', True) and n['appearance'] == 'initial']
    if len(active) < 4:
        raise ConfigError('启用「纵横家」DLC 至少需要四个开局参赛国')
