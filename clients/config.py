"""LLM client owns context and model transport configuration."""
from engine.config import Field, Schema, ConfigError
from clients.context import CTX_KEYS

TRANSPORT_FIELDS={key:Field((str,)) for key in (
    'base_url','api_key','model','reasoning_effort','anthropic_version','opencode_session')}
TRANSPORT_FIELDS.update({
    'codebuddy_sandbox':Field((bool,)),
    'codebuddy_context_window':Field((int,),minimum=1),
    'provider':Field((str,),choices=('openai','responses','anthropic','gemini','codebuddy')),
    'gemini_api_version':Field((str,),choices=('v1','v1beta','v1alpha')),
    'gemini_thinking_budget':Field((int,),minimum=-1),
    'gemini_legacy_tool_batches':Field((int,),minimum=0),
    'thinking':Field((str,),choices=('enabled','disabled','adaptive')),
    'lock_reasoning_effort':Field((bool,)),
    'temperature':Field((int,float),minimum=0,maximum=2,nullable=True),
    'max_tokens':Field((int,),minimum=1), 'api_retries':Field((int,),minimum=0),
    'api_retry_wait':Field((int,float),minimum=0),
    'anthropic_auth':Field((str,),choices=('bearer','x-api-key','both')),
    'anthropic_beta':Field((str,list)), 'anthropic_cache_control':Field((bool,dict)),
    'anthropic_thinking_budget':Field((int,),minimum=1),
    'anthropic_tail_max':Field((int,),minimum=0),
})
for key in ('api_timeout','api_ttft_timeout','api_chunk_timeout'):
    TRANSPORT_FIELDS[key]=Field((int,float),minimum=0.001)
CONTEXT_FIELDS={key:Field((int,),minimum=0) for key in CTX_KEYS}
for key in ('ctx_window','ctx_compact_tokens','ctx_period'):CONTEXT_FIELDS[key]=Field((int,),minimum=1)
for key in ('ctx_fill','ctx_slide_keep','ctx_archive_fill','ctx_slice_keep'):
    CONTEXT_FIELDS[key]=Field((int,float),minimum=0,maximum=1)
CONTEXT_FIELDS['small_ctx']=Field((bool,))
CONTEXT_FIELDS['ctx_compact']=Field((str,),choices=('llm','off'))
CONTEXT_FIELDS['ctx_old_reasoning']=Field((str,),choices=('full','strip'))
CONTEXT_FIELDS['ctx_roll']=Field((str,),choices=('slide','period','periodic','none'))
LLM_SCHEMA=Schema({**TRANSPORT_FIELDS,**CONTEXT_FIELDS,'max_steps':Field((int,),minimum=1)})


def normalize(cfg,*,defaults=None,overrides=None,path='config',runtime=None):
    result=LLM_SCHEMA.normalize(cfg,defaults=defaults,overrides=overrides,path=path)
    if result.get('provider')=='codebuddy':
        for key in ('base_url','api_key','opencode_session'):
            result.pop(key,None)
        if result.get('vision'):
            raise ConfigError(f'{path}.vision: CodeBuddy MCP 使用文字战情，请关闭图片地图')
        if 'agent_executable' in result:
            Field((str,)).check(result['agent_executable'],path+'.agent_executable')
    return result


normalize.fields=LLM_SCHEMA.fields


# ── 模型接入的必填项 ──────────────────────────────────────────────────
# 配置需求要能落地成一句话：模型客户端至少要能说清「连到哪、用什么密钥、用哪个模型」。
# 少填就在开局前说清楚，别等第一次请求时抛一个 KeyError。
MODEL_FIELDS=('base_url','api_key','model')
MODEL_FIELD_HELP={
    'base_url':'API 端点地址（provider 可选 openai/responses/anthropic/gemini，缺省 openai）',
    'api_key':'该端点的密钥',
    'model':'模型名（如 deepseek-v4-flash）',
}
# 模板里的占位文案不算填好了。
PLACEHOLDER_MARKS=('粘贴','填写','你的','your api key','填入','TODO','xxx')


def _placeholder(value):
    text=str(value or '').strip()
    if not text:return True
    lowered=text.lower()
    return any(mark.lower() in lowered for mark in PLACEHOLDER_MARKS)


def _missing_fields(profile):
    keys=('model',) if profile.get('provider')=='codebuddy' else MODEL_FIELDS
    return [key for key in keys if _placeholder(profile.get(key))]


def model_issues(cfg,*,path='config'):
    """列出配置里所有模型接入的缺口：[(位置, 缺哪些字段)]。

    只看 client 为 llm 的国家；规则客户端不需要密钥。
    """
    issues=[]
    nations=cfg.get('nations') or []
    if not isinstance(nations,list):return issues
    for index,nation in enumerate(nations):
        if not isinstance(nation,dict):continue
        if str(nation.get('client') or '').strip().lower()!='llm':continue
        location=f'{path}.nations[{index}]'
        name=nation.get('name') or ''
        missing=_missing_fields(nation)
        if missing:issues.append((location,name,missing))
        if 'monarch' in nation:
            missing=_missing_fields(nation['monarch'])
            if missing:issues.append((location+'.monarch',name+'的君主',missing))
    return issues


def require_model_fields(cfg,*,path='config',clients=()):
    """缺模型接入字段就抛 ConfigError，消息说清缺什么、怎么补。"""
    issues=model_issues(cfg,path=path)
    if not issues:return
    lines=[]
    for location,name,missing in issues:
        lines.append(f'{location}' + (f'（{name}）' if name else '') + '：缺少 ' + '、'.join(missing))
        for key in missing:
            lines.append(f'  · {key}：{MODEL_FIELD_HELP[key]}')
    if 'rule' in clients:
        lines.append('  不想接模型就把这个国家的 "client" 改成 "rule"（用内置规则 AI）。')
    elif clients:
        lines.append('  不想接模型就把这个国家的 "client" 改成 '
                     + '、'.join(sorted(name for name in clients if name != 'llm'))
                     + '（本发行版声明的其它客户端）。')
    lines.append('  模板见 configs/mp_config.example.json；密钥只写进 mp_config.json（该文件不入库）。')
    raise ConfigError('\n'.join(lines))
