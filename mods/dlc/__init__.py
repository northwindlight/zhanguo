"""Bundled, opt-in expansions selected before the session starts."""
from engine.config import ConfigError

ORCHESTRATION = 'model_orchestration'
DIPLOMATS = 'diplomats'
FRANCHISE = 'franchise'
ORCHESTRATION_VERSION = '2.0.0'
_LEGACY_ORCHESTRATION_VERSION = '1.0.0'
DIPLOMAT_COURT_DESCRIPTION = '查 diplomat_status 取得纵横家 ID。gift 远程赠金，letter 寄信。驻在本国的纵横家可 invite 召见（其同意后开谈）、accept 同意请见、decline 拒见、pay 支付资助、decline_funds 拒绝资助、spy 调查。接见自第 20 回合起在国事中进行，role 可选 monarch 或 minister。'
COUNCIL = 'council'
CATALOG = {
    COUNCIL: {
        'name': '议会审核', 'short_name': '议会',
        'description': '议会审核模型和规则 AI 的国策。真人和双执政席位免审。规则 AI 需指定审查模型。',
        'version': '1.0.0', 'clients': ['llm', 'rule'], 'editions': ['native'],
    },
    ORCHESTRATION: {
        'name': '君主与首辅',
        'short_name': '君臣编排',
        'description': '为模型国家指定独立君主。首辅负责日常行动，君主被唤醒后可直接行动、交还首辅或立即亲政五回合。支持桌面和命令行。',
        'version': ORCHESTRATION_VERSION,
        'clients': ['llm'],
        'editions': ['native', 'experimental'],
    },
    DIPLOMATS: {
        'name': '纵横家',
        'short_name': '纵横家',
        'description': '无地的独立模型从周王室出发，周游诸国、通过密谈向朝廷建言，并争取资助。',
        'version': '1.2.0',
        'clients': ['llm'],
        'editions': ['native', 'experimental'],
    },
    FRANCHISE: {
        'name': '纵横家：特许经营', 'short_name': '特许经营',
        'description': '需启用《纵横家》。申请特许、投资私人产业，按属地结算收入、原料与税款。',
        'version': '1.0.0', 'clients': ['llm'], 'editions': ['native', 'experimental'],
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
    if FRANCHISE in raw and DIPLOMATS not in raw:
        raise ConfigError('《纵横家：特许经营》需要同时启用《纵横家》')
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
    if COUNCIL in enabled:
        from . import council
        council.install(distribution)
    if DIPLOMATS in enabled:
        # One office owns the purse and save record in both configurations.
        if FRANCHISE in enabled:
            distribution['Members'].extend(['../dlc/franchise/office.toml', '../dlc/franchise/mod.toml'])
        else:
            distribution['Members'].append('../dlc/diplomats/mod.toml')
        distribution['RequiredState'].append('diplomats')
        distribution['Session']['Entry'] = 'mods.dlc.diplomats.session:DiplomatSession'


def canonical_dependencies(manifest):
    """Translate known old declarations before checking the full manifest."""
    distribution = manifest.get('distribution') if isinstance(manifest, dict) else None
    if not isinstance(distribution, dict):
        return manifest
    if 'DLC' in distribution:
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
