# 战国配置样例与字段说明

## 从样例开局

[mp_config.guide.example.json](mp_config.guide.example.json) 是一份可直接运行的原生版沙盘配置。秦、魏开局，楚在第 3–4 回合登场，三国均使用规则 AI。燕预留为 Codex 席位，只有执行 `add 燕` 才会登场并调用 Codex。样例使用独立存档和日志，配置体检与默认的短局可以离线完成。

```bash
cp configs/mp_config.guide.example.json mp_config.guide.json
python3 mp_run.py --config mp_config.guide.json --check-config
python3 mp_run.py --config mp_config.guide.json --turns 5
python3 mp_run.py --config mp_config.guide.json
```

在已安装依赖的 RPi 5 上，可以用 `.venv/bin/python` 替换 `python3`。第 3 条命令跑到第 5 回合，第 4 条接着跑到配置里设定的第 12 回合。换一场对局时给 `save` 和 `journal` 起新名字。`--new` 会覆盖指定存档，日志文件名应一起更换。

配置是 UTF-8 JSON。已声明可继承的字段遵循 **命令行覆盖 > 席位字段 > 顶层默认**。国家身份、坐标、资源、自定义提示等按席位填写。端点和密钥可在顶层给所有适用的模型席位设默认值。真实密钥放在本地 `mp_config.json` 或 `mp_config.<名字>.json`。配置体检会检查字段和装配，不发模型请求，也不验证 CLI 登录、模型权限或地图上的实际落点。

## 发行版

| 顶层 `mods` | 用途 | 可用客户端 |
| --- | --- | --- |
| `mods.toml`，缺省 | 原生版战国 | `rule`、`human`、`llm`、`external_agent`，兼容已有 `agy` |
| `mods.experimental.toml` | 实验版战国，可选议会、脚本、战斗推演 | `rule`、`human`、`llm` |
| `mods.minigame.toml` | 最小离线 Mod 沙盘 | `mini`、`llm` |
| `mods.playable.toml` | 精简战国 Mod 示例 | `rule`、`llm` |
| `mods.stock.toml` | 独立股市玩法，`nations` 在这里是交易席位 | `sim`、`llm`、`replay` |

既有模板包括[原生模型对局](mp_config.example.json)、[外部 Agent 八国局](mp_config.external-agent.example.json)、[实验版](mp_config.experimental.example.json)、[最小离线沙盘](mp_config.minigame.example.json)、[离线股市](mp_config.stock.offline.example.json)和[模型股市](mp_config.stock.example.json)。

## 开局和存档

| 字段 | 位置 | 作用 |
| --- | --- | --- |
| `map_size` | 顶层 | 方形地图的边长，原生版默认 60。多国开局须留足连通陆地。股市不使用地图。 |
| `seed` | 顶层 | 地图、随机登场等初始化的种子。战国版省略或填 `null` 时随机生成；股市省略时为 0。 |
| `scenario` | 顶层 | 发行版注册的剧本 ID。原生版省略时是普通沙盘；`eight_nations` 启用七雄与周王室剧本，宜使用八国模板或生成器配套的名单和坐标。 |
| `max_turns` | 顶层 | 终端运行到的总回合号，通常缺省 200。提前达成剧本胜利时会提前结束。 |
| `planning_workers` | 顶层 | 战国版 `0` 或省略时自动，`1` 串行，`>1` 显式限制并发。纯 AI 局通常串行，真人加 LLM 的局可自动让 AI 在后台行动。有行动冲突的国家仍顺序执行。 |
| `save` | 顶层 | 主存档路径，终端缺省 `mp_save.json`。已有存档时默认续局。 |
| `journal` | 顶层 | 终端战报路径，缺省 `mp_journal.md`。观战地图和故障日志也以此文件名为基准。 |
| `nations` | 顶层 | 非空席位数组。每项决定身份、登场方式和操作者。 |
| `experimental_features`、`dlc`、`diplomats` | 顶层 | 选装的规则和独立角色，见下方[实验功能与 DLC](#实验功能与-dlc)。 |

存档保存已结算的世界、席位状态和历史。续局时沿用与该存档一致的发行版、功能开关、DLC 和席位身份。模型端点和凭据仍从配置读取。发行版规则不兼容时，使用对应版本或有明确支持的旧档升级流程。

## 国家席位

以下字段写进 `nations` 的对应对象。

| 字段 | 作用 |
| --- | --- |
| `name` | 必填且唯一的显示名。 |
| `id` | 稳定的内容 ID，例如 `scenario:qin`。原生版可以根据姓名生成 ID；已有存档和命名剧本建议显式填写。 |
| `client` | 操作者。显式填 `rule`、`human`、`llm` 或 `external_agent`，可避免原生版根据有无 `api_key` 自动判定。 |
| `enabled` | 缺省 `true`。设为 `false` 会跳过开局和自动登场。手动登场由 `appearance: "manual"` 表达。 |
| `appearance` | `initial` 开局登场，`scheduled` 按回合自动登场，`manual` 用终端 `add <名称或 ID>` 登场。普通国家缺省 `initial`，特殊政体可声明自己的默认值。 |
| `enable_turn`、`enable_turn_max` | 用于 `scheduled`。分别是最早、最晚登场回合，单填前者表示固定回合。区间内的落点由种子和国家 ID 决定。 |
| `position` | 申请的都城坐标 `[x, y]`。布点还要满足地形、阵地间距或领土占用规则，实际落点可能调整。省略时自动布点。 |
| `resources` | 开局资源覆盖表。使用完整资源 ID，例如 `{"native:gold": 1600, "native:food": 35}`；未列出的资源沿用该版默认值。 |
| `polity` | 特殊政体，例如 `huns`。必须由所选发行版加载。 |
| `start_gold`、`start_supply`、`start_cavalry` | 交给特殊政体模块的初始金钱、补给、骑兵数量。普通诸侯用 `resources` 配置库存。 |
| `color` | 界面国色，接受 `#RRGGBB` 或六位 RGB 十六进制。 |
| `nickname` | 真人席的昵称，缺省「玩家」。原生与实验版只允许一名真人，且须在开局登场；使用桌面入口操作。 |
| `extra_prompt`、`extra_prompt_file` | 补充背景或 UTF‑8 文本文件。直接 API 席在第 0–19 回合发送这段背景。外部 Agent 在开启会话时收到它。直接填写的非空文本优先。双执政下，单独填写的 `monarch.extra_prompt` 只在君主下一次履职时补充一次，允许中途更新。留空字符串可阻止君主继承首辅背景。 |
| `extra_summary`、`extra_summary_file` | 长期背景或目标，可从 UTF‑8 文件读取。直接 API 席放在系统提示中；外部 Agent 将它纳入新会话的初始任务。剧本文案也会加入长期背景。 |
| `system_prompt` | 直接 API 席的附加系统指令，拼接在游戏内置指令后、长期背景前。按席位填。 |

### 规则 AI

| 字段 | 作用 |
| --- | --- |
| `rule_ai` | `v13`（缺省）、`v14`（需要 NumPy/SciPy）或 `v11plus`。 |
| `rule_strategy` | `v13` 和 `v14` 的经济偏好。`random` 按席位随机，`balanced` 均衡，`integrated` 偏自产配套，`merchant` 偏交易，`buffer` 偏储备，`liquid` 偏现金。 |
| `rule_seed` | 席位策略种子，缺省或 `null` 时从地图种子和席位 ID 推导。 |
| `max_actions` | 每回合传给规则 AI 的动作上限。省略或 `null` 时没有这一层的额外动作上限，游戏行动规则仍有效。 |

### CodeBuddy 担任首辅

在已启用 `model_orchestration` 的 `llm` 席位上保留原有 `monarch`，把首辅字段改成下列值。先在运行游戏的账户中登录 CodeBuddy Code，模型名以 `/model` 列表为准。付费模型须有对应额度。

```json
{
  "client": "llm",
  "provider": "codebuddy",
  "model": "hy4.1-flash-paid",
  "codebuddy_sandbox": true,
  "reasoning_effort": "high",
  "codebuddy_context_window": 65536
}
```

删去首辅的 `base_url`、`api_key` 和 `opencode_session`。君主的模型、端点、密钥和上下文预算在 `monarch` 里独立填写。可用 `agent_executable` 指定 CLI 路径。

**费用提醒**　每国首辅的常规行动阶段启动一次 CLI，单次可产生多次计费请求，包括查询、收到工具回执后的继续决策、结束语和 CLI 自动压缩。历史由 CLI 管理，发送给模型的历史仍可能计费。密谈和交还复核还会单独调用。每席的 `max_steps` 传给 CLI 的 `--max-turns`，`codebuddy_context_window` 默认 65536，和 `ctx_window` 取较小值传给 CLI。两项均不保证积分上限。

每位首辅独立续接会话。战国发送本期文字战情，使用 `actions` 按需查参数，使用 `submit` 执行动作并立即收取回执。战国不回灌旧对话，也不另调模型压缩首辅行动历史。旧档首次载入、会话文件缺失或校验失败时，从当前局面开始新会话。

首包等待 `api_ttft_timeout` 缺省 600 秒，后续相邻模型事件等待 `api_chunk_timeout` 缺省 180 秒。未单独配置的时限可由 `api_timeout` 统一指定。实时行动中断时，战国不会按 `api_retries` 重跑本席。读档重玩时，之前已产生的费用仍可能计入账单。

游戏关闭 CLI 长期记忆、内置工具和其他 MCP 服务，不改全局设置。示例额外启用 `codebuddy_sandbox`（默认关闭），要求 Linux、bubblewrap、系统 Python 3、Node.js 和 npm 版 CodeBuddy。进程挂载运行环境、只读的官方登录与设备信息和本次临时目录。持久会话还挂载该席位自己的会话目录。沙箱不挂载战国仓库、存档目录和个人工作区。隔离启动失败即中断，不自动降级。

### 外部 Agent

例如，把席位切换为 RPi 5 的 Codex。Antigravity 和 Claude Code 分别使用 `"agent": "agy"` 和 `"agent": "claude"`。

```json
{
  "id": "scenario:qin",
  "name": "秦",
  "client": "external_agent",
  "agent": "codex",
  "agent_timeout": 300,
  "agent_trim_uncommitted": false,
  "max_steps": 18
}
```

| 字段 | 作用 |
| --- | --- |
| `agent` | `agy`（缺省）、`codex`、`claude` 或 `codebuddy`。使用对应 CLI 的本机登录配置。 |
| `agent_executable` | 可执行文件名或路径。RPi 5 上优先使用现有 `~/bin/codex` wrapper，沿用它的出网代理。可以填写绝对路径显式指定其他入口。 |
| `model` | 该 CLI 的模型标识。Antigravity 缺省 `gemini-4-neon-medium`，Codex 和 Claude Code 省略时使用 CLI 的默认模型。切换 CLI 时一并修改或去掉原模型名。 |
| `agent_timeout` | 每次外部 Agent 回合的时限，单位为秒，缺省 300。 |
| `max_steps` | 单回合游戏动作预算，缺省 28。达到预算后仍可提交结束回合。 |
| `agent_trim_uncommitted` | 缺省 `false`。开启后可裁掉 Codex、Claude Code、CodeBuddy 已验证的 JSONL 会话尾部，完整原件保存在对应 CLI 配置目录的 `zhanguo-session-backups`。 |

战国在主存档里保留提示、工具回执、最终回复、会话 ID 和用量。连续回合只提交新战情和事件，CLI 管理历史与缓存。续档先核对外部会话检查点，吻合时接回原会话；缺失或不一致时，从读档战情开启新会话。AGY 的 SQLite 会话通过文件指纹校验。以前的 `client: "agy"` 仍可使用 `agy_executable` 和 `agy_timeout`。

### 直接调用模型 API

```json
{
  "id": "scenario:qin",
  "name": "秦",
  "client": "llm",
  "provider": "openai",
  "base_url": "https://api.deepseek.com/v1",
  "api_key": "填写本地 API key",
  "model": "deepseek-v4-flash",
  "thinking": "enabled",
  "reasoning_effort": "low",
  "max_steps": 28
}
```

| 字段 | 作用 |
| --- | --- |
| `provider` | `openai`（缺省，对应 Chat Completions）、`responses`、`anthropic`、`gemini` 或 `codebuddy`。CodeBuddy 通过本机 CLI 接入。 |
| `base_url`、`api_key`、`model` | 端点基址、其密钥和模型名，三个都是直连席位的必填项。OpenAI 兼容基址保留服务所需的 `/v1` 等前缀，战国再拼接相应请求路径。原生 Gemini 示例可填 `https://generativelanguage.googleapis.com`。 |
| `opencode_session` | OpenCode Go 使用的会话 ID，随 `x-opencode-session` 发送。不同角色各用独立值，续局沿用原角色的值。 |
| `thinking`、`reasoning_effort` | 思考开关/模式与强度。`thinking` 接受 `enabled`、`disabled`、`adaptive`；实际支持取决于模型和协议。`reasoning_effort` 只填服务支持的档位。 |
| `temperature` | 采样温度，范围 0–2；填 `null` 或省略时交给后端决定。 |
| `max_tokens` | 可选，显式指定行动请求的输出上限。默认不设置：OpenAI／Responses／Gemini 请求不发送该字段，输出长度交给端点；Anthropic 协议必填，未配置时兜底 65,536。 |
| `max_steps` | 每个游戏回合允许的模型请求轮数，缺省 28。一次请求可返回多个工具动作。 |
| `api_ttft_timeout`、`api_chunk_timeout` | 流式首包等待和流中相邻数据等待，缺省 180 秒、60 秒。持续有数据时可超过首包时限。 |
| `api_timeout` | 记忆压缩等完整文本调用的时限，缺省 900 秒。 |
| `api_retries`、`api_retry_wait` | 流式失败尝试次数（包含首次，缺省 3、实际至少 1）与退避基数（秒，缺省 2）。网络问题、429 和可恢复服务错误可重试，鉴权和参数错误会提前报出。 |
| `anthropic_version`、`anthropic_auth`、`anthropic_beta` | Anthropic 协议版本（缺省 `2023-06-01`）、鉴权头（`bearer`、`x-api-key` 或 `both`）和可选 beta 标记。 |
| `anthropic_cache_control`、`anthropic_thinking_budget` | Anthropic 的显式缓存断点开关及启用思考时的可选 token 预算。 |
| `anthropic_tail_max` | Anthropic 和 Responses 在输出截断后尝试续写的上限，缺省 2。 |
| `gemini_api_version` | 原生 Gemini REST 版本，缺省 `v1beta`；可填 `v1`、`v1beta` 或 `v1alpha`。基址若已带版本路径，使用路径里的版本。 |
| `gemini_thinking_budget` | 原生 Gemini 的可选思考预算，允许 `-1` 及非负数，实际能力由模型决定。使用思考等级的模型可改用 `reasoning_effort`。 |
| `gemini_legacy_tool_batches` | 从旧协议切到原生 Gemini 时，较老工具往返改成文本转录，保留指定数量的最近一批旧工具往返作为结构化调用。省略或 `0` 时跳过这一裁剪。 |

### 直接 API 席位的上下文预算

这些字段用在 `llm` 的历史回放与压缩上。外部 Agent 会话由 CLI 自己管理。token 是本地近似预算，按实际端点的窗口和账单判断。

| 字段 | 作用与常用缺省 |
| --- | --- |
| `ctx_window` | 模型窗口估计值。设置后启用动态 token 预算；省略时用固定回合窗口。 |
| `ctx_fill`、`ctx_reserve_out` | 用于输入的窗口比例（缺省 0.8）与输出预留量（缺省 `max_tokens + 2048`；未配置 `max_tokens` 时只预留 2048）。两者共同限制输入预算。 |
| `ctx_full_turns` | 显式固定完整回放的回合数，优先于 token 模式；两种都省略时，普通战国 LLM 的缺省固定窗口为 20 回合。 |
| `small_ctx` | 两种窗口都未指定时使用 262,144 token 的兼容预设；CLI `--small-ctx` 则直接覆盖 `ctx_window`。 |
| `ctx_min_turns` | 动态预算保留的完整回合下限，缺省 4。现场内容过大时，这个保底可能超过估算预算。 |
| `ctx_roll`、`ctx_slide_keep` | `slide` 超过预算时成块下滑至低水位（缺省 0.6），`period` 尽量按周期整理，超预算仍会兜底下滑。旧值 `periodic`、`none` 当前都按 `period` 处理。 |
| `ctx_period`、`ctx_slice_keep` | `period` 的手动周期，省略时按容量自动估算。`ctx_slice_keep` 为兼容保留，当前分配不再依赖它。 |
| `ctx_archive_fill`、`ctx_archive_max` | 长期归档占窗口的比例（缺省 0.06，动态模式有 20,000 token 下限）及显式绝对上限。固定窗口缺省上限为 60,000 token。 |
| `ctx_compact`、`ctx_compact_tokens` | 用 `llm` 生成记忆压缩（缺省），或用 `off` 停用额外压缩请求。后者仍能保留逐回合小结。`ctx_compact_tokens` 控制压缩请求的起始输出预算，常用缺省 1,500。 |
| `ctx_old_reasoning` | `full`（缺省）保留旧思考，`strip` 在适用的旧回放渲染中省去思考文本。 |
| `ctx_trim_tool_chars` | 发送时工具长回执的字符裁剪上限，缺省 `0` 保留全文。配置只改变发给模型的表示，存档保留原始回执。 |

## 实验功能与 DLC

| `experimental_features` 下的键 | 发行版与缺省 | 效果 |
| --- | --- | --- |
| `construction_queue` | 原生版、实验版，关闭 | 启用预付建筑订单和同格施工队列。 |
| `march_orders` | 原生版、实验版，关闭 | 启用跨回合的移动、攻击军令。 |
| `council` | 实验版，开启 | 启用国策议会审查。 |
| `scripts` | 实验版，开启 | 给适用席位开放受限策略脚本。 |
| `combat_research` | 实验版，开启 | 规则 AI 可使用战斗概率推演。 |

`dlc` 是顶层数组，原生版与实验版均可用。缺省为空。

| 字段 / DLC | 作用 |
| --- | --- |
| `council` | 原生版议会审核，默认关闭。规则 AI 需要配置 `parliament.reviewer`，模型国家默认自行审核，真人与双执政席位免审。实验版沿用原有议会开关。 |
| `model_orchestration` | 君主与首辅 2.0.0，支持桌面和 CLI。首辅根据国策的唤醒条件请示，君主可当场行动后交还首辅，或从本回合起亲政五回合。在选定 `llm` 国家的对象中填写 `monarch`，以独立端点、密钥和模型配置君主。外部 Agent 席当前作为一个整体控制国家。 |
| `diplomats` | 纵横家 DLC，至少四国开局。若顶层 `diplomats` 数组配置了角色，周王室 `scenario:zhou` 须开局登场。外部 Agent 纵横家可选 `codex`、`agy`、`claude` 或 `codebuddy`。 |
| `franchise` | 《纵横家：特许经营》，配置 `"dlc": ["diplomats", "franchise"]`。基础纵横家不默认附带。存档严格检查已声明的 Mod、DLC 和其他依赖。依赖不满足时拒绝启动。 |
| 纵横家条目的 `name`、`id`、`start_gold`、`max_steps` | 姓名必填且唯一。可指定 `diplomat:` 前缀 ID；开局金钱缺省 200，个人回合请求预算缺省 12。按 `llm` 字段配置模型，OpenCode 会话独立填写。 |
| `private_persona`、`persona_since` | 前者是纵横家私有人设。后者是信箱、活动记录和部分证据的可读历史起始回合，战略书的筛选从该回合开始。新开对局时可省略旧局的历史起点。 |
| `diplomat_strategy_book`、`diplomat_library` | 顶层字段，谋略篇默认开启；可指定跨局图书馆 SQLite 路径。图书馆用于藏书，游戏回合以主存档为准。 |
| `parliament.reviewer` | 实验版议会的审核模型，复用直连 API 字段。单国可单独设置；普通 LLM 席缺省使用自己的模型，规则 AI 可由顶层审核模型兜底。 |
| `parliament.requirements`、`parliament.requirements_file` | 自定义审核要求或 UTF-8 文件。文件按启动目录解析，填写文件时优先读取文件。 |

## 界面与其他玩法

| 字段 | 作用 |
| --- | --- |
| `language`、`ui_catalog` | 缺省 `zh-CN`，可选 `en-US`；目录可填 JSON 文件路径或内联对象，由所选 UI 解释。 |
| `ui_mods` | UI Mod 的装配入口。使用自定义 UI 时以该 UI 的字段契约为准。 |
| `desktop_mode` | `observer`（看海）或 `player`（真人）。真人玩家模式还须有一个 `human` 席位。 |
| `model_state_tokens` | 标准 UI 给直接 API 席生成当轮战情简报的估算预算，缺省 12,000。 |
| `vision`、`map_max_px` | `vision` 默认关闭，可给适用的直接 API 模型加一张本国视野地图。`map_max_px` 默认 1440，控制渲染尺寸。 |
| `map_estimated_tokens`、`map_image_tokens` | 前者是视觉地图在本地预算中的 token 估值，缺省 2,600。后者目前只保留配置兼容；图像的实际 token 由模型端计费。 |

最小沙盘使用 `mini` 进行离线模拟，模型席可用 `llm`。股市模式使用 `stock:` 席位标识，`sim` 走离线策略，`llm` 读取模型接入，`replay` 可在席位级 `scripts` 对象中按回合编号提供预录脚本。不同发行版的名单和存档均使用本版契约。

## 终端覆盖命令

| 参数 | 作用 |
| --- | --- |
| `--config 路径` | 读取指定 JSON，缺省 `mp_config.json`。 |
| `--save 路径` | 覆盖主存档路径。日志名仍按配置，切换对局时建议一起配置。 |
| `--new` | 强制按当前配置开新局，写入指定主档。 |
| `--turns N` | 运行到绝对回合号 N。开启纵横家 DLC 时只限制此次运行，终局上限仍由 `max_turns` 控制。 |
| `--language en-US`、`--ctx-window N`、`--small-ctx` | 覆盖语言、模型窗口，或使用 262,144 token 预设。显式 `--ctx-window` 优先。 |
| `--check-config` | 配置体检，打印检查结果后退出。使用 `./start.sh` 时可写 `--check`。 |
| `./start.sh --offline` | 从已有最小沙盘模板启动离线模式。 |

配置的继承和 Mod 扩展接口见[配置层](../docs/接口/配置层.md)，角色与外部 Agent 的装配细节见[客户端接线](../docs/接口/客户端接线.md)。
