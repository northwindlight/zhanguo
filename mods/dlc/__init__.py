"""Bundled, opt-in expansions selected before the session starts."""
from engine.config import ConfigError

ORCHESTRATION = 'model_orchestration'
DIPLOMATS = 'diplomats'
ORCHESTRATION_VERSION = '1.0.0'
_LEGACY_ORCHESTRATION_VERSION = '1.0.0'
CATALOG = {
    ORCHESTRATION: {
        'name': '君主与首辅',
        'short_name': '君臣编排',
        'description': '为模型国家指定独立君主。首辅负责日常行动，君主颁布国策，经首辅同意可直接执政五回合。',
        'version': ORCHESTRATION_VERSION,
        'clients': ['llm'],
        'editions': ['native', 'experimental'],
    },
    DIPLOMATS: {
        'name': '纵横家',
        'short_name': '纵横家',
        'description': '无地的独立模型从周王室出发，周游诸国、献策、受邀接见和争取资助。',
        'version': '1.1.0',
        'clients': ['llm'],
        'editions': ['native', 'experimental'],
    },
}


def available(edition):
    return {key: spec for key, spec in CATALOG.items() if edition in spec['editions']}


def selection(cfg, edition):
    supported = available(edition)
    raw = cfg.get('dlc', [])
    if not isinstance(raw, list) or any(type(key) is not str or key not in supported for key in raw):
        raise ConfigError('config.dlc: 须列出所选发行版支持的 DLC ID')
    if len(set(raw)) != len(raw):
        raise ConfigError('config.dlc: DLC ID 重复')
    flags = cfg.get('experimental_features', {})
    if ORCHESTRATION in flags:
        legacy = flags[ORCHESTRATION]
        if type(legacy) is not bool:
            raise ConfigError('config.experimental_features.model_orchestration: 旧开关须为布尔值')
        if 'dlc' in cfg and legacy != (ORCHESTRATION in raw):
            raise ConfigError('config.dlc: 与旧的君主与首辅实验开关冲突')
        if legacy and 'dlc' not in cfg:
            raw = [ORCHESTRATION]
    return {key: supported[key]['version'] for key in supported if key in raw}


def install(distribution, cfg):
    enabled = selection(cfg, distribution['Id'])
    if enabled:
        distribution['DLC'] = enabled
    if DIPLOMATS in enabled:
        distribution['Members'].append('../dlc/diplomats/mod.toml')
        distribution['RequiredState'].append('diplomats')
        distribution['Session']['Entry'] = 'mods.dlc.diplomats.session:DiplomatSession'


def canonical_dependencies(manifest):
    """Translate known old declarations before checking the full manifest."""
    distribution = manifest.get('distribution') if isinstance(manifest, dict) else None
    if not isinstance(distribution, dict):
        return manifest
    if 'DLC' in distribution:
        enabled = distribution['DLC']
        if isinstance(enabled, dict) and enabled.get(DIPLOMATS) == '1.0.0':
            # Travel orders store their arrival date. The rate change leaves that state intact.
            return {**manifest, 'distribution': {**distribution, 'DLC': {**enabled, DIPLOMATS: '1.1.0'}}}
        return manifest
    flags = distribution.get('Features')
    if not isinstance(flags, dict) or flags.get(ORCHESTRATION) is not True:
        return manifest
    return {
        **manifest, 'distribution': {
            **distribution,
            'Features': {key: value for key, value in flags.items() if key != ORCHESTRATION},
            'DLC': {ORCHESTRATION: _LEGACY_ORCHESTRATION_VERSION},
        },
    }
