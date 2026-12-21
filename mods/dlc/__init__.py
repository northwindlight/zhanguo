"""Bundled, opt-in expansions selected before the session starts."""
from engine.config import ConfigError

ORCHESTRATION = 'model_orchestration'
DIPLOMATS = 'diplomats'
ORCHESTRATION_VERSION = '1.0.0'
_LEGACY_ORCHESTRATION_VERSION = '1.0.0'
_PREVIOUS_COURT_DESCRIPTION = '查 diplomat_status 取得纵横家 ID。gift 向任何纵横家赠送 amount 金，可附 text；letter 寄署名信，可邀请来本国，费用 5 金加每满十字 1 金。驻在本国的纵横家可用 invite 召见、accept 同意请见、decline 拒见、pay 支付资助、decline_funds 拒绝资助。接见在本国结束国事后进行，role 可选本国 monarch 或 minister。'
DIPLOMAT_COURT_DESCRIPTION = ('查 diplomat_status 取得纵横家 ID，查 private_industry 看本国私人产业收入与逐栋建筑。'
    'gift 远程赠金，letter 寄信。驻在本国的纵横家可 invite 召见（其同意后开谈）、accept 同意请见、decline 拒见、'
    'pay 支付资助、decline_funds 拒绝资助、spy 调查。接见自第 20 回合起在国事中进行，role 可选 monarch 或 minister。'
    '纵横家可申请特许经营（押金冻结）：accept_franchise 同意、decline_franchise 拒绝并退押金、'
    'revoke_franchise 废除并退押金（已有产业保留但不得增建）、confiscate_industry 在无有效特许后没收产业。'
    'accept_sale / decline_sale 需 building 参数，批复纵横家的产业折价出售申请。')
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
        'description': '无地的独立模型从周王室出发，周游诸国、通过密谈向朝廷建言，并争取资助。',
        'version': '1.2.0',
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
        if isinstance(enabled, dict) and enabled.get(DIPLOMATS) in ('1.0.0', '1.1.0'):
            # The office restores prior records and keeps the declared arrival date.
            tools = manifest.get('tools')
            if isinstance(tools, list):
                tools = [_upgrade_court_description(tool) for tool in tools]
            return {**manifest, 'distribution': {**distribution, 'DLC': {**enabled, DIPLOMATS: '1.2.0'}},
                    'tools': tools}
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


def _upgrade_court_description(tool):
    fn = tool.get('function') if isinstance(tool, dict) else None
    if isinstance(fn, dict) and fn.get('name') == 'court' and fn.get('description') == _PREVIOUS_COURT_DESCRIPTION:
        return {**tool, 'function': {**fn, 'description': DIPLOMAT_COURT_DESCRIPTION}}
    return tool
