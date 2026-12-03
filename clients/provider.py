# -*- coding: utf-8 -*-
"""LLM 提供方兼容层：回合循环只认一种消息协议，提供方差异全部收口在这一个文件。

回合循环（clients.llm.LLMClient.play）需要的全部原语：

    backend.chat_turn(messages, tools, cfg, on_retry=None, on_delta=None) -> (msg, stats)
        msg   : OpenAI 形态的 assistant 消息 dict
                {content, reasoning_content, tool_calls:[{id,type,function:{name,arguments}}]}
        stats : 用量统计 {"wall","stream","first","maxgap","out_tokens","reason_tokens",
                "hit","miss"}（缺项按 0 计）
        on_delta(kind, text)：**只读的流式展示回调**（桌面端真实模型流，2026-10-24
                上游接入）——kind ∈ {"reset","thinking","body"}；重试前发 reset 清残片，
                思考/正文逐片段发；回调抛异常一律吞掉（展示层绝不允许打断请求）。
        重试全部在提供方内部做完（**配额耗尽这类 429 也照样重试**——重试窗口正是留给"当场续费"的）；
        **耗尽后原样抛出 ⇒ 上层（`clients.llm.LLMClient.play` → `mp_run`）直接终止本局**
        （2026-09-20 用户口径：「任何错误都应该直接终止游戏」；旧行为是吞成一条 user
        消息接着烧步数，一次配额墙白烧了 14 个回合）。

    backend.complete_text(messages, cfg, max_tokens=None, tools=None) -> (text, stats)
        普通**非流式**调用（记忆压缩用）。`tools` 只为**前缀缓存**存在：压缩调用现在
        接着上一次请求的前缀往下发（`clients.llm.LLMClient._compress`），所以必须带上与主请求
        **同一份**工具声明、同一个 `tool_choice`（Anthropic 那路 tools 排在 system
        之前，缺了或改了都是零命中，2026-10-02 真端点实测）。工具调用靠尾随指令里那句
        "不要调用任何工具"约束，**不是**靠 `tool_choice=none`。
        `max_tokens=NO_OUTPUT_LIMIT`＝本次调用**不设输出上限**（2026-11-19 用户口径
        「正式取消压缩文本上限」）：openai/responses 两路直接不发该字段，anthropic
        协议必填、落成大常数。`max_tokens=None` 仍是老缺省（跟 cfg 的 ctx_compact_tokens
        走，stock/council/结算厅这些调用方不变）。
        stats 与 chat_turn 同键（"hit"/"miss"/"out_tokens"/"usage_reported"/"estimated"…）。

消息在**存储与回放层一律保持 OpenAI 形态**：clients/context.py 的 token 估算与缓存前缀布局、
turn_memory 存档、tests 的 mock 断言都以此为契约；换提供方时只改"调用瞬间"的
双向翻译，循环与记忆层无感。

**提供方共三种**（2026-10-24 起）：`openai`（OpenAI 兼容 chat/completions，缺省）、
`responses`（OpenAI Responses API，2026-10-24 接线）与 `anthropic`（Anthropic Messages
协议，2026-10-01 接线完成；此前只有前两种里的两种，用户 2026-09-19）。不再按厂家
分名字（deepseek / ark / vLLM 一律写 `openai`），
**OpenAI 兼容这一路的行为一律按 DeepSeek 处理**——thinking / reasoning_effort /
reasoning_content / prompt_cache_* 这套 DeepSeek 语义就是本层的默认行为，扩展字段
不按端点能力分化、一律发（2026-09-13 的 F1「未声明就不发」保护据此撤销；代价是
严格端点（纯 OpenAI / vLLM）收到未知字段可能 400，用户已知并接受）。

**传输层用官方 SDK**（2026-11-25 起，用户口径「手写的 anthropic 支持和 openai 支持换成库的」）：
`openai` / `responses` 两路走 `openai` 官方库，`anthropic` 走 `anthropic` 官方库，
`gemini` 走 `google-genai`（clients/gemini.py）。HTTP、鉴权头、URL 拼接、SSE 分帧与 JSON
解析归 SDK；**请求体翻译、流式聚合、用量口径、看门狗与重试窗口仍归本层**——请求体照旧
先拼成完整 dict，再按 create 签名拆成具名参数 + `extra_body`（`_sdk_call`），发到端点的
JSON 与原手写实现逐字段相同。`openai` / `responses` 两路的 URL 是 `base_url +
"/chat/completions"` 与 `base_url + "/responses"`（base 里带不带 `/v1` 依配置，本层不擅自补）。
SDK 的异常体系（APIStatusError / APIConnectionError / APITimeoutError、httpx2 传输错误）
在边界上收敛为 `EndpointError.status_code` / `TimeoutError`（`_sdk_error`），再交
`is_fatal`（429 也重试、4xx 直接抛、认不出一律重试）；SDK 自带重试关掉（`max_retries=0`），
窗口只归 `_retry_stream`。
（2026-10-24 至 2026-11-24 曾是 urllib + 手写 SSE 的标准库实现，翻译与聚合规则沿用至今。）

**超时按"流式/非流式"分成两套**（用户 2026-09-20 口径：「首字3分钟，sse内60秒，
非流式900」）——量的是**等待**，不是总时长：

  流式（`chat_turn` / `_stream_once`）  `stream_timeout(api_ttft_timeout=180,
                                          api_chunk_timeout=60)`
      · 首字 180s：发起请求到**第一个 chunk**；
      · 流内 60s：收到一块就重新上弦，下一块超过 60s 没来才判死；
      · **没有总时长上限**：一直在吐字就能一直跑（这才是流式的语义——按 ≈27 tok/s，
        原来的 180s 总时长只够 ≈4.9k token，`max_tokens=16384` 根本到不了，
        长思考的回合会被砍在半路，砍掉＝整局终止）。
  非流式（`complete_text`，记忆压缩）  `hard_timeout(api_timeout=900)`
      · 整段就一个响应、没有"块间隔"可看，只能整段计时。

两套都走 SIGALRM：它能**打断阻塞中的读**（"流卡住了"正是要抓这个）。
Windows 没有 SIGALRM——旧代码在函数入口裸用 `signal.SIGALRM`，本机一进 LLM 回合
就 AttributeError 炸掉整局（2026-09-12 修）；stock 2.x 并发规划后 LLM 调用又进了
工作线程，signal 只能在主线程安装（2026-10-25 修）——现在按 os.name 与线程双重
判断降级：`stream_timeout` 空转、`hard_timeout` 空转，**只靠 urlopen 的 socket 级
timeout + 提供方重试**（流式那边传的是 `timeout=ttft`：它管连接、响应头与**每一次读**，
首字对得上，流内停滞会宽到 180s 才判死，已知差异；三条提供方在这点上行为一致）。

Anthropic 那一路（`provider="anthropic"`，2026-10-01 接线）
---------------------------------------------------------
2026-11-25 起走 `anthropic` 官方 SDK（`_anthropic_client`）：凭据显式传入、不读环境变量，
`anthropic-version` 钉在下面实测过的版本，`anthropic_auth` 三种鉴权头照旧可选。
SDK 只认带 `event:` 行的标准事件流（只发 `data:` 的非标网关不再支持）。

实测取证（2026-10-01，`api.deepseek.com/anthropic` + `deepseek-flash[1m]`；
探针留在交付目录 `tools/anthropic_probe.py`、`tools/anthropic_edge*.py`）：

  · URL：`base_url` 已带 `/v1` 就不再补，否则补 `/v1/messages`——`/apps/anthropic`
    这种 Claude Code 形态的 base 同样适用（拼出来是 `/apps/anthropic/v1/messages`）；
  · 鉴权：`authorization: Bearer <key>` 与 `x-api-key: <key>` **两种都收**（各单独试过）；
    缺省发 Bearer（.claude 里各家网关用的都是 `ANTHROPIC_AUTH_TOKEN` 那条）；
  · 用量：`input_tokens`(只算未命中) + `cache_read_input_tokens`(命中) +
    `cache_creation_input_tokens`(新建，该路由恒 0) + `output_tokens`，**没有** reasoning
    分项 ⇒ hit=cache_read、miss=input+cache_creation；思考 token 只能本地估算（显示打 ≈，
    见 stats 里的 `reason_estimated`——"报错误的会导致估价错误"那条口径照旧）；
  · 流式事件：message_start / content_block_start / ping / content_block_delta
    （thinking_delta / signature_delta / input_json_delta / text_delta）/ content_block_stop
    / message_delta（带 stop_reason **与累计 usage**）/ message_stop；
  · thinking 的 `signature` 是**流末尾单独一条 signature_delta**给的（该路由是 36 字符
    uuid），content_block_start 里的签名是空串 ⇒ 必须按 index 累积；
  · **该路由既不校验签名、也不强制回放 thinking**（把 thinking 整块去掉、把签名改坏，
    回放都 200）。官方 Anthropic 是校验的（缺失/改坏 400）。⇒ 回放层照样存签名
    （`REPLAY_KEY`），签名用不上时**降级为不回放那段 thinking**——宁少一段思考，
    不冒"一个 400 终止整局"的风险；
  · `thinking:{type:enabled|disabled}` 都收，`budget_tokens` 也收（官方必填，Claude Code
    每次都发）。但本实现**默认不发** `budget_tokens`：发了等于给思考设上限、会砍长思考，
    要发就配 `anthropic_thinking_budget`；
  · ★ 反过来，**"不发 thinking" ≠ "关掉思考"**：这条网关不声明时**默认是开的**。
    2026-10-01 冒烟实测：压缩那条路（非流式、预算 1500）不声明 thinking ⇒ 预算被思考
    吃光、**正文返回空串**，压缩白跑一次。所以 `complete_text` 照 OpenAI 那路**显式**发
    `{"type":"disabled"}`（探针里单发是 200、只回 text block）；
  · 以下组合全部 200，翻译层不必为它们绕路：`temperature` 与 `thinking` 同时发、
    `tools: []`、system 用纯字符串、`max_tokens=65536`、**连续两条 user**（工具结果那条
    + 紧随其后的"最新状态"那条，游戏循环里就是长这样）；
  · 前缀缓存：同一前缀隔 3s 再来一次，`cache_read=4992/5211`（95.8%）——这条路做前缀缓存。

Responses 那一路（`provider="responses"`，2026-10-24 接线）
---------------------------------------------------------
OpenAI Responses API（`POST {base_url}/responses`），走 `openai` 官方 SDK 的
`client.responses`（与另两条路共用 SDK 边界、`_retry_stream` 重试窗口、`_tailing_continue` 续写）。要点：

  · 存储形态照旧是 OpenAI chat 形态，只在调用瞬间翻译：system → 顶层 `instructions`；
    user → `input_text` / `input_image` 块；assistant → `output_text` 块 + 每个工具
    调用一条 `function_call` 项；`role="tool"` → `function_call_output` 项（**不用**
    像 Anthropic 那样合成进 user——Responses 的 input 本来就按项排列）；
  · tools 拆平成 `{type:"function", name, description, parameters}`（不是 chat 那层
    function 壳）；`tool_choice` 照发 "auto"；
  · 思考：`reasoning:{effort, summary}`——thinking 缺省 enabled（effort 缺省 medium，
    配了 `reasoning_effort` 就用它），disabled **显式**发 `{"effort":"none"}`（与
    Anthropic 路「不发 ≠ 关掉」同一条教训）；思考正文（reasoning_content）取
    reasoning summary 的流式文本；
  · 用量：`input_tokens` / `output_tokens` / `input_tokens_details.cached_tokens`
    （=hit；miss 自己减）/ `output_tokens_details.reasoning_tokens`（该路**真报**
    思考 token，不用像 Anthropic 路那样本地估算打 ≈）；
  · 截断：`status="incomplete"` + `incomplete_details.reason="max_output_tokens"` →
    stop_reason="max_tokens" ⇒ 走与 Anthropic 同一套 message tailing 续写（配置项
    也是同一个 `anthropic_tail_max`，缺省 2）；
  · `store:false`（本层不用 previous_response_id，回放全靠重发 input；ZDR 端点还
    强制要求它）；回放**不重发 reasoning 项**——思考项要连加密内容才可跨请求回放，
    本层存的是纯文本思考，重发必被拒；缺了只是少一段思考（与 Anthropic 缺签名
    降级同一条纪律：宁少一段思考，不冒一个 400 终止整局）。

**消息里多了个提供方私有键**：`reasoning_signature`（=`REPLAY_KEY`，值形如
`{"model": …, "signature": …}`）。它在 OpenAI 形态的消息上"挂"着走存档，OpenAI 那一路
发请求前由 `_public_messages()` 摘掉（否则兼容端点可能对未知字段 400）；Anthropic 那一路
用它拼回 thinking block，**模型对不上就不用**（跨模型的签名不可移植——DSH 的教训）。
"""
from __future__ import annotations

import contextlib
import http.client
import importlib
import inspect
import json
import os
import re
import signal
import threading
import time

from clients.tool_io import tool_arguments
from clients.context import REPLAY_KEY, est_tokens   # 估算（存档校准过的那套，只在"提供方没报用量"时兜底）
                                         # + 提供方私有回填键（定义在 ctx：消息形态的契约归它）

NO_OUTPUT_LIMIT = object()
"""`complete_text` 的 `max_tokens` 哨兵：本次调用**不设输出上限**。

2026-11-19 用户口径「正式取消压缩文本上限」。动机是 hy4-flash-free 八国局的实测：
旧记忆涨到 7k+ 字后，模型一次压缩的自然输出 ≈13.3k token（≈6.1k 思考——这条上游
根本不理 `thinking:disabled`——加上重写后的新长期记忆 ≈1 万字正文），8192 的
`ctx_compact_tokens` 上限让**每一次**尝试都 `finish_reason=length` 腰斩、
`_compact` 按既有截断纪律判失败重试，十次耗尽后退回逐期小结。取消上限后同一
prompt 以 `finish_reason=stop` 自然收尾（47s→61s 量级，见当次探针记录）。

- openai / responses 两路：**直接不发** `max_tokens` / `max_output_tokens`，
  输出长度交端点自己的默认（opencode 网关实测：省略后 13.3k token 正常收尾）。
- anthropic 路协议必填该字段 → 落成大常数 65536。
"""


def _stream_notify(callback, kind, text):
    """Read-only presentation must never interrupt a provider request."""
    if callback is not None and (text or kind == 'reset'):
        try:callback(kind, text)
        except Exception:pass


def status_code_of(e: Exception) -> int | None:
    """尽最大努力取 HTTP 状态码。

    本层的 `EndpointError`（三条提供方共用）带 `status_code`；但有一类失败**没有**
    状态码——连不上、读超时、SSE 中途报错。openai SDK 时代还有著名的一例
    （2026-09-20 实测）：**网关/负载均衡回的 HTML 错误页** `HTTP 504 …<center>alb
    </center>`，SDK 解析不出 JSON 只能抛**没有** `status_code` 的基类 `APIError`，
    一次都没重试就整局终止（197 回合的档停在半路）。现在 SDK 边界把带码的 HTTP 错误
    都转成带 `status_code` 的 `EndpointError`，但"从消息里捞一把 HTTP 状态行"这条纪律留着兜底
    （SSE error 事件里的 message 就可能嵌着状态行）。
    捞不到 ⇒ 返回 None ⇒ **按可重试处理**。
    """
    code = getattr(e, "status_code", None)
    if isinstance(code, int):
        return code
    m = re.search(r"\bHTTP (\d{3})\b", str(e))
    return int(m.group(1)) if m else None


def retry_tag(e: Exception) -> str:
    """重试播报里那句 tag（两条提供方共用，口径必须一致）。

    超时要**说明是哪一段**（首字 / 流内）——状态区上写个 "TimeoutError" 等于没说：
    180s 与 60s 两个数不是一回事（用户 2026-09-20 问的就是这个）。
    有状态码就报 `HTTP 504`（HTML 错误页那种裸 APIError 靠它才看得出是网关的问题）；
    没有就退回报类名。（429 那句 message 是整坨 JSON，不能塞进状态区。）
    """
    if isinstance(e, TimeoutError):
        return str(e)
    code = status_code_of(e)
    return f"HTTP {code} {type(e).__name__}" if code else type(e).__name__


def is_fatal(e: Exception) -> bool:
    """4xx（鉴权/参数/模型名）重试没意义 ⇒ 直接抛；其余一律重试。

    ★ 429 **不算致命**：配额耗尽正是"重试窗口留给当场续费"要等的那种错
      （用户 2026-09-20 口径，见 `OpenAICompat.chat_turn` 里那段注释）。
    ★ 认不出状态码的（连不上、SSE 中途断、网关 HTML 错误页）**必须是可重试**，
      否则又是一条静默绕过重试的后门（2026-09-20 实测栽过一次）。
    """
    code = status_code_of(e)
    return code is not None and 400 <= code < 500 and code != 429


def _alarm_supported() -> bool:
    """SIGALRM 看门狗只在「POSIX 且主线程」可用。

    signal 只能在主线程安装；stock 2.x 的并发规划把 LLM 调用放进工作线程，
    非主线程与 Windows 一样降级为「空转 + urlopen 的 socket 级 timeout 兜底」。
    """
    return (os.name != "nt" and hasattr(signal, "SIGALRM")
            and threading.current_thread() is threading.main_thread())


def hard_timeout(seconds: float, label: str):
    """上下文管理器：POSIX 主线程下 arm SIGALRM 硬超时；Windows/无 SIGALRM/工作线程空转。
    handler 装了必卸（恢复 prev），alarm 只在 with 块内生效——不会打断块外的
    工具执行/引擎结算。"""

    class _CM:
        def _raise(self, signum, frame):
            raise TimeoutError(f"{label}：API 调用超过 {seconds:.0f}s")

        def __enter__(self):
            self.prev = None
            if not _alarm_supported():
                return self
            self.prev = signal.signal(signal.SIGALRM, self._raise)
            signal.setitimer(signal.ITIMER_REAL, seconds)
            return self

        def __exit__(self, *exc):
            if self.prev is not None:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, self.prev)
            return False

    return _CM()


class stream_timeout:
    """**流式调用的两段式看门狗**（用户 2026-09-20 口径：「首字3分钟，sse内60秒，非流式900」）。

      · **首字**：从发起请求到**第一个 chunk**，给 `first` 秒（默认 180 = 3 分钟）；
      · **流内**：收到一块就**重新上弦**，下一块超过 `gap` 秒（默认 60）没来即判死。

    ⇒ 流式调用**没有总时长上限**：只要一直在吐字，跑多久都行。此前是拿 `api_timeout`
    当"整段总时长"硬砍（180s），而流式的真实语义是"等待"——按实测 ≈27 tok/s，
    180s 只够 ≈4.9k token，`max_tokens=16384` 那个上限**根本到不了**：长思考的回合会被
    砍在半路，而且砍掉＝整局终止。

    POSIX 用 SIGALRM：它能**打断阻塞中的读**，正是"流卡住了"要抓的那种情形；
    没有 SIGALRM 可用的平台/线程（Windows，以及 stock 并发规划下的工作线程——
    signal 只允许主线程安装）**空转**——那里只有 SDK 自带的 timeout 兜底，
    见 `_stream_once` 里传的 `timeout=`（首字对得上，流内停滞则宽到首字那个数才判死）。
    """

    def __init__(self, first: float, gap: float):
        self.first, self.gap = float(first), float(gap)
        self._phase = "首字"

    def _fire(self, signum, frame):
        lim = self.first if self._phase == "首字" else self.gap
        raise TimeoutError(f"{self._phase}等待超过 {lim:g}s（一直没等到新的输出块）")

    def __enter__(self):
        self._prev = None
        if not _alarm_supported():
            return self                        # Windows/工作线程：空转，只有 socket timeout 兜底
        self._prev = signal.signal(signal.SIGALRM, self._fire)
        signal.setitimer(signal.ITIMER_REAL, self.first)
        return self

    def kick(self) -> None:
        """收到一个 chunk ⇒ 踢一脚重新上弦（此后按"流内间隔"算）。"""
        if self._prev is None:
            return
        self._phase = "流内"
        signal.setitimer(signal.ITIMER_REAL, self.gap)

    def __exit__(self, *exc):
        if self._prev is not None:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, self._prev)
            self._prev = None
        return False


# ---------------------------------------------------------------------------
# 提供方私有回填字段：在 OpenAI 形态的消息上"挂"着走存档
# ---------------------------------------------------------------------------
_PRIVATE_MSG_KEYS = (REPLAY_KEY,)
"""`REPLAY_KEY`（= `ctx.REPLAY_KEY` = `"reasoning_signature"`）是 Anthropic thinking 签名的
落盘位置，值形如 `{"model": <产出它的模型>, "signature": <串>}`。**定义在 clients/context.py**：那才是
"一条消息长什么样"这条契约的拥有者，且它自己有两处会重写消息（`_shrink_messages` /
`merge_same_role`）必须照顾这个键。

为什么要有它：Anthropic 协议回放历史时，thinking block 要**连签名一起**发回（官方 API
缺失/被改就是 400）。而本层的存储与回放一律是 OpenAI 形态（`content` +
`reasoning_content` + `tool_calls`），没有搁签名的地方 ⇒ 挂这么一个私有键：
`AnthropicCompat` 翻译时用它拼回 thinking block，`OpenAICompat` 发请求前把它摘掉
（严格端点收到不认识的 message 字段会 400）。

**为什么连模型名一起存**：签名不可跨模型移植（DSH 的 `validateReplay` 就是先比 model
再比签名）。存档被换个模型继续玩时，旧签名直接作废、降级为"不回放那段 thinking"，
比拿旧签名去撞 400 好。
"""


def _map_message(message: dict, *, vision=True, renderer=None) -> dict:
    """发送边界重绘事实快照；内部历史始终只有文字+JSON，绝不落盘 base64。"""
    from clients import context as ctx
    if not message.get(ctx.MAP_KEY):return message
    if renderer is None:
        from presentation.maps import expand_message
        renderer=expand_message
    return renderer(message,vision=vision)


def _public_messages(messages: list[dict], *, vision=True, renderer=None) -> list[dict]:
    """只在请求边界展开图片并剥私有字段，不改调用方/历史记录。"""
    out = None
    for i, original in enumerate(messages):
        m = _map_message(original, vision=vision, renderer=renderer)
        private = any(k in m for k in _PRIVATE_MSG_KEYS)
        if m is not original or private:
            if out is None:
                out = list(messages[:i])
            out.append({k:v for k,v in m.items() if k not in _PRIVATE_MSG_KEYS})
        elif out is not None:
            out.append(m)
    return messages if out is None else out


def _anthropic_user_blocks(content):
    if not isinstance(content, list):
        return [{"type":"text", "text":str(content or "")}]
    blocks=[]
    for block in content:
        if block.get("type") == "text":
            blocks.append(dict(block))
        elif block.get("type") == "image_url":
            url = block["image_url"]["url"]
            if url.startswith("data:"):
                header, data = url.split(",",1)
                media = header[5:].split(";")[0]
                blocks.append({"type":"image", "source":{"type":"base64", "media_type":media, "data":data}})
            else:
                blocks.append({"type":"image", "source":{"type":"url", "url":url}})
        else:
            raise ValueError("不支持的多模态用户块")
    return blocks


def _cached_tokens(usage) -> int:
    """缓存命中数的**标准 OpenAI 拼法**：`prompt_tokens_details.cached_tokens`。

    DeepSeek 系走 `prompt_cache_hit_tokens`，标准 OpenAI / 一部分网关只有这个字段。
    两个都读一遍、谁有数用谁（2026-10-02）：只认 DeepSeek 那一个的话，遇到只报标准
    字段的网关会把**真命中报成 0**——命中率凭空变 0，看起来像缓存整段失效，比不报还坑。
    （SDK 响应在边界上经 `to_dict` 还原成 dict，这里只处理 dict。）
    """
    det = usage.get("prompt_tokens_details") if isinstance(usage, dict) else None
    return int((det or {}).get("cached_tokens") or 0)


def _nonstream_stats(usage, text: str, wall: float) -> dict:
    """非流式响应的 usage（dict）→ 与 `chat_turn` **同键**的 stats（OpenAI 拼法）。

    `hit`/`miss` 的算法照抄 `_stream_once` 那一套：认不出、或全 0，一律按"提供方没报"
    处理（`estimated=True`，`out_tokens` 用本地估算）——**绝不把没报当 0**，否则 📊 上
    会显示一个"0% 命中"的假数，和真的缓存失效分不开。
    """
    usage = usage if isinstance(usage, dict) else {}
    out_n = int(usage.get("completion_tokens") or 0)
    in_n = int(usage.get("prompt_tokens") or 0)
    hit = int(usage.get("prompt_cache_hit_tokens") or 0)
    miss = int(usage.get("prompt_cache_miss_tokens") or 0)
    if not hit:
        hit = _cached_tokens(usage)
    if not miss and in_n:
        miss = max(0, in_n - hit)
    stats: dict = {"wall": wall, "out_tokens": out_n, "reason_tokens": 0,
                   "hit": hit, "miss": miss,
                   "usage_reported": bool(out_n or in_n or hit or miss)}
    if not stats["usage_reported"]:
        stats["estimated"] = True
        stats["out_tokens"] = est_tokens(text)
    return stats


# ---------------------------------------------------------------------------
# 三条提供方共用的错误类型
# ---------------------------------------------------------------------------
class EndpointError(Exception):
    """一次端点调用失败（三条提供方共用）。

    带 HTTP 状态码的（4xx/5xx）`status_code` 有值；连不上、读超时、SSE 中途报错
    没有状态码 ⇒ None ⇒ `is_fatal` 判为**可重试**（与 openai SDK 时代同一条纪律：
    "认不出"必须可重试，否则就是一条静默绕过重试的后门——2026-09-20 那次 197 回合
    的档停在半路就是这么栽的）。
    """

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


AnthropicError = EndpointError
"""旧名保留：Anthropic 那一路原先有自己的错误类，2026-10-24 三路共用传输层后它就是
`EndpointError` 的别名（既有测试与引用照旧可用）。"""


# ---------------------------------------------------------------------------
# 官方 SDK 传输边界（2026-11-25 起：openai / anthropic 官方库，Gemini 见 clients/gemini.py）
# ---------------------------------------------------------------------------
_http_transport = None
"""测试注入点：非 None 时作为 httpx2 传输层交给 SDK（离线用例用 `httpx2.MockTransport`），
整条路——SDK 拼 URL 与请求头 → 发请求 → 解析 SSE → 本层聚合——都能离线跑完。
生产恒为 None：连接池、重定向与代理设置全用 SDK 自己的缺省。"""

_END = object()


def _sdk(module: str):
    """按需导入官方 SDK：纯规则局与其他协议不加载它们；缺包时在开局前报清楚。"""
    try:
        return importlib.import_module(module)
    except ImportError as exc:
        raise ValueError(f"缺少官方 SDK `{module}`：请在项目虚拟环境运行 "
                         "pip install -r requirements.txt") from exc


def _client_kwargs(timeout: float) -> dict:
    """三家客户端共用的构造参数。

    `max_retries=0`：重试窗口只归本层 `_retry_stream`（429 也重试、4xx 直接抛、
    次数与退避跟配置走），SDK 自带的指数退避再叠一层会把窗口算乱。
    `timeout` 照旧是"每一次读"的上限（流式传首字数，非流式传总时长）。
    """
    kw: dict = {"timeout": timeout, "max_retries": 0}
    if _http_transport is not None:
        kw["http_client"] = _sdk("httpx2").Client(transport=_http_transport, timeout=timeout)
    return kw


def _sdk_error(exc: BaseException, timeout: float) -> Exception | None:
    """SDK / httpx2 异常 → 本层既有的两类失败（认不出的返回 None，原样抛）。

    · 带 4xx/5xx 状态码 ⇒ `EndpointError(status_code=…)`，交 `is_fatal` 分类；
    · 连接超时 / 读超时 ⇒ `TimeoutError`（重试播报能说清卡在哪一段）；
    · 连不上、流读到一半断、流里的 error 事件、SSE 行不是合法 JSON ⇒ 无状态码的
      `EndpointError` ⇒ **可重试**（"认不出"不许变成绕过重试的后门）。
    """
    names = {cls.__name__ for cls in type(exc).__mro__}
    root = type(exc).__module__.split(".")[0]
    if root in ("openai", "anthropic"):
        if "APITimeoutError" in names:
            return TimeoutError(f"连接/首字等待超过 {timeout:g}s 没等到响应头")
        code = getattr(exc, "status_code", None)
        detail = str(getattr(exc, "message", None) or exc)[:600]
        if isinstance(code, int) and code >= 400:
            return EndpointError(f"HTTP {code} {detail}", status_code=code)
        return EndpointError(detail)
    if root in ("httpx2", "httpcore2", "httpx", "httpcore"):
        if any(name.endswith("Timeout") or name == "TimeoutException" for name in names):
            return TimeoutError(f"读取等待超过 {timeout:g}s")
        return EndpointError(f"传输中断：{type(exc).__name__}: {exc}"[:600])
    if isinstance(exc, ValueError):
        return EndpointError(f"响应解析失败：{exc}"[:600])
    return None


@contextlib.contextmanager
def _sdk_errors(timeout: float):
    try:
        yield
    except (EndpointError, TimeoutError):
        raise
    except Exception as exc:
        mapped = _sdk_error(exc, timeout)
        if mapped is None:
            raise
        raise mapped from exc


def _sdk_call(create, body: dict, *, timeout: float):
    """调一次 SDK 的 create。

    本层照旧先拼好**完整请求体**（翻译规则与测试都以它为准），这里按 create 的签名拆开：
    SDK 认识的字段作具名参数，其余扩展字段（DeepSeek 的 `thinking`、Anthropic 兼容端点的
    `temperature` 等）原样放进 `extra_body`——发到端点的 JSON 与原来逐字段相同。
    """
    try:
        params = inspect.signature(create).parameters
    except (TypeError, ValueError):
        params = {}
    reserved = ("extra_body", "extra_headers", "extra_query", "timeout")
    if params:
        kwargs = {k: v for k, v in body.items() if k in params and k not in reserved}
        extra = {k: v for k, v in body.items() if k not in kwargs}
        if extra:
            kwargs["extra_body"] = extra
    else:
        kwargs = dict(body)
    # 显式传 timeout：也让 Anthropic SDK 跳过"非流式大 max_tokens 必须改流式"的本地拦截
    # （压缩调用"不设上限"时落 65536，那条拦截会在发请求前直接抛 ValueError）。
    kwargs["timeout"] = timeout
    with _sdk_errors(timeout):
        return create(**kwargs)


def _as_dict(obj) -> dict:
    """SDK 响应对象 → 与原 JSON 同形的 dict（只含端点实际给出的字段，含扩展字段）。"""
    if isinstance(obj, dict):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if to_dict is None:
        raise EndpointError(f"响应不是 JSON 对象：{type(obj).__name__}")
    return to_dict(mode="json", warnings=False)


def _sdk_events(stream, timeout: float):
    """SDK 流 → 逐条 `(事件名, payload)`：HTTP、SSE 分帧、`[DONE]` 与 JSON 解析归 SDK，
    聚合、用量与看门狗仍归本层。事件名取 payload 的 `type`（chat 流没有，返回 None）。"""
    it = iter(stream)
    while True:
        with _sdk_errors(timeout):
            event = next(it, _END)
        if event is _END:
            return
        payload = _as_dict(event)
        kind = payload.get("type")
        yield (kind if isinstance(kind, str) else None), payload


def _openai_client(cfg: dict, timeout: float):
    """OpenAI 官方客户端（openai / responses 两路共用）：Bearer 鉴权由 SDK 发。

    `base_url` 原样交给 SDK——它拼的就是 `base_url + "/chat/completions"` 与
    `base_url + "/responses"`，带不带 `/v1` 依配置，本层不擅自补。
    """
    key = str(cfg.get("api_key") or "")
    if not key:
        raise ValueError("provider=openai/responses 需要 api_key")
    options = _client_kwargs(timeout)
    if session := cfg.get("opencode_session"):
        options["default_headers"] = {"User-Agent": "Zhanguo", "x-opencode-session": session}
    return _sdk("openai").OpenAI(api_key=key, base_url=str(cfg.get("base_url") or "").rstrip("/"), **options)


def _reasoning_stream(cfg, on_delta):
    capture=cfg.get('_on_reasoning_delta')
    if not capture:return on_delta

    def delta(kind,text):
        if kind in ('thinking','reset'):capture(kind,text)
        _stream_notify(on_delta,kind,text)
    return delta


def _retry_stream(stream_once, messages, tools, cfg, on_retry=None, on_delta=None):
    """带重试窗口的流式调用（三条提供方同一套分类与退避）。

    ★ 429（配额耗尽）**也走重试**：用户 2026-09-20「重试到本回合必须跳过时，再退出，
      而不是马上退——不然玩家要是当场续费呢」。重试窗口内续费成功 ⇒ 无缝继续；
      窗口耗尽 ⇒ 抛给上层终止本局（存档停在上一回合结算后）。
      窗口长度 = api_retries × api_retry_wait（配置项，想给"续费"留更长时间就调它）。
    ★ 4xx（鉴权/模型名/参数，429 除外）直接抛——重试没意义，抛出去由上层终止本局
      （2026-09-20「任何错误都应该直接终止游戏」那条口径，三条提供方一致）。
    ★ 连不上 / 读超时 / SSE 读到一半断（TimeoutError / OSError / HTTPException）
      一律可重试——openai SDK 时代那类**网关回的 HTML 错误页**（裸 APIError、没有
      status_code，2026-09-20 实测 `HTTP 504 …<center>alb</center>`，一次都没重试
      就整局终止）现在由 `_sdk_error` 取出状态码走 5xx 重试；万一再冒出
      没码的，`is_fatal` 对"认不出"也判可重试——**静默绕过重试的后门一个不留**。
    ★ 每次尝试前给 `on_delta` 发一条 reset（展示层把上一把的残片清掉再接新的）。
    """
    retries = max(1, int(cfg.get("api_retries", 3)))
    backoff = float(cfg.get("api_retry_wait", 2.0))
    last: Exception | None = None
    on_delta=_reasoning_stream(cfg,on_delta)
    for attempt in range(1, retries + 1):
        try:
            _stream_notify(on_delta, 'reset', '')
            return stream_once(messages, tools, cfg,
                               **({'on_delta': on_delta} if on_delta else {}))
        except EndpointError as e:
            if is_fatal(e):
                raise
            last = e
        except (TimeoutError, OSError, http.client.HTTPException) as e:
            last = e          # 连不上 / 读超时 / SSE 读到一半断：都可重试
        if attempt < retries:
            if on_retry:
                on_retry(attempt, retry_tag(last), backoff * attempt, retries)
            time.sleep(backoff * attempt)
    assert last is not None
    raise last


_CONTINUE_NUDGE = ("（上一段输出被 max_tokens 截断）请**接着断点继续**："
                   "直接往下写/往下调用，不要重复已经写过的内容，也不要重头再来。")


def _tailing_continue(stream_once, messages, tools, cfg, msg, stats, on_delta=None):
    """`stop_reason="max_tokens"` 的**续写**（message tailing，Anthropic / Responses 共用）。

    只在两种情况续：**没吐工具调用**（工具调用被截断时参数 JSON 只写了一半，续写反而
    更乱——那种残批交给循环"没调工具就催它继续"那条路更稳）且还有次数（
    `anthropic_tail_max`，缺省 2——Anthropic 路起的名字，Responses 路也用它，缺省值
    一样）。每次把已吐出的正文当 assistant 消息发回去、再跟一条"接着断点写"的
    user 消息，把新吐的字并回同一条 msg。

    续写失败时保留已取得的正文。已绑定故障记录的客户端会收到续写异常，
    该次补救结束后仍使用原有回复。
    续写请求里**不带 reasoning_content**：被截断的思考没有签名/加密内容，带着它去
    撞 400 不值得（开思考时 prefill 也是官方明令不许的）。
    """
    on_delta=_reasoning_stream(cfg,on_delta)
    left = int(cfg.get("anthropic_tail_max", 2))
    while (left > 0 and stats.get("stop_reason") == "max_tokens"
           and not msg.get("tool_calls")):
        left -= 1
        partial = dict(msg)
        partial.pop("reasoning_content", None)
        partial.pop(REPLAY_KEY, None)
        partial.setdefault("role", "assistant")
        try:
            more, st2 = stream_once(
                list(messages) + [partial, {"role": "user", "content": _CONTINUE_NUDGE}],
                tools, cfg, **({'on_delta': on_delta} if on_delta else {}))
        except Exception as exc:
            report_error=cfg.get('_on_continuation_error')
            if report_error:report_error(exc)
            break
        msg["content"] = (msg.get("content") or "") + (more.get("content") or "")
        if more.get("reasoning_content"):
            msg["reasoning_content"] = ((msg.get("reasoning_content") or "")
                                        + more["reasoning_content"])
        if more.get(REPLAY_KEY):
            msg[REPLAY_KEY] = more[REPLAY_KEY]      # 签名取最新那份（旧的已被截断作废）
        if more.get("tool_calls"):
            msg["tool_calls"] = more["tool_calls"]
        stats["stop_reason"] = st2.get("stop_reason")
        # 用量按"两次调用之和"记（这次续写也是真花了钱的）；first 保持首调用那次的
        # 语义，maxgap 取两者较大——它们是"看数"用的，不该被求和成假数。
        stats["wall"] = (stats.get("wall") or 0) + (st2.get("wall") or 0)
        stats["stream"] = (stats.get("stream") or 0) + (st2.get("stream") or 0)
        stats["maxgap"] = max(stats.get("maxgap") or 0, st2.get("maxgap") or 0)
        for k in ("out_tokens", "reason_tokens", "hit", "miss"):
            stats[k] = (stats.get(k) or 0) + (st2.get(k) or 0)
        if st2.get("estimated"):
            stats["estimated"] = True
            stats["reason_estimated"] = True
    return msg, stats


class OpenAICompat:
    """任意 OpenAI 兼容端点（DeepSeek / 火山方舟 / vLLM / ...）。

    **行为按 DeepSeek 处理**（用户 2026-09-19）：本类不再区分端点脾气，DeepSeek 系
    语义即默认行为——`reasoning_content` 照收，`thinking` / `reasoning_effort` 照发、
    不因 cfg 没声明就省（见 `_stream_once` / `complete_text` 内注释）。

    2026-11-25 起走 `openai` 官方 SDK（`client.chat.completions`）；DeepSeek 扩展字段经
    `extra_body` 原样发出，增量里的 `reasoning_content` 等扩展字段由 `to_dict` 原样保留。
    SDK 异常在边界上收敛为 `EndpointError` + `is_fatal`（见 `_sdk_error` 与 `_retry_stream`）。"""

    def __init__(self, cfg: dict):
        # 不缓存客户端：每次调用按当次 cfg 现建（逐国覆盖天然生效，也不跨线程共享连接）
        self.cfg = cfg
        _sdk("openai")      # 开局前加载（含原生扩展），缺包在配置阶段就报

    def chat_turn(self, messages, tools, cfg, on_retry=None, on_delta=None):
        return _retry_stream(self._stream_once, messages, tools, cfg, on_retry, on_delta)

    def _stream_once(self, messages, tools, cfg, on_delta=None):
        """一次流式调用 + 聚合：返回 (msg, stats)。

        **超时按流式的语义走**（用户 2026-09-20：「首字3分钟，sse内60秒」）：
        `stream_timeout` 两段看门狗管首字与流内间隔，**没有总时长上限**。
        SDK 客户端的 `timeout=ttft` 是给**没有 SIGALRM 的平台**（Windows）的兜底
        ——它管连接、响应头与每一次读（流内停滞宽到 ttft 才判死，已知差异）。"""
        # deepseek-v4：thinking 开关 + reasoning_effort（low/medium/high）。
        # 一律发（用户 2026-09-19「行为按 deepseek 处理」）：cfg 没写 thinking 就按
        # enabled 走，不再有「没声明推理模型就省掉」的分叉（原 F1 保护已撤销）。
        # （SDK 不认识的 `thinking` 由 `_sdk_call` 放进 extra_body，合并进顶层，逐字段等价。）
        body: dict = {"model": cfg["model"],
                      # 摘掉提供方私有键（`reasoning_signature` 是 Anthropic 那一路的东西，
                      # 严格端点收到不认识的 message 字段会 400；本路发的是 OpenAI 形态）。
                      "messages": _public_messages(messages, vision=cfg.get("vision", False),
                                                   renderer=cfg.get("_ui_expand_message")),
                      "tools": list(tools or []), "tool_choice": "auto",
                      "temperature": cfg.get("temperature", 0.3),
                      # 默认输出上限 16k（2026-09-20 用户口径：「默认改大一点 16k」）。
                      # 原默认 4000 太小：长回合一说话就被截断 ⇒ 模型提前收尾（实测：配置里
                      # 漏写 max_tokens 时，一口气做十几个动作的国家会被 4000 砍在半路）。
                      "max_tokens": cfg.get("max_tokens", 16384),
                      "thinking": {"type": cfg.get("thinking") or "enabled"},
                      "stream": True, "stream_options": {"include_usage": True}}
        if cfg.get("reasoning_effort"):
            body["reasoning_effort"] = cfg["reasoning_effort"]
        # 首字 180s（3 分钟）/ 流内 60s：**都是"等待"，不是总时长**（用户 2026-09-20）。
        ttft = float(cfg.get("api_ttft_timeout", 180))
        gap = float(cfg.get("api_chunk_timeout", 60))
        stream_stats: dict = {}
        c_s, r_s, tool_acc = "", "", {}
        wall0 = time.time()
        with stream_timeout(ttft, gap) as clock, _openai_client(cfg, ttft) as client:
            first_t = None
            last_t = time.time()
            resp = None
            try:
                resp = _sdk_call(client.chat.completions.create, body, timeout=ttft)
                for _name, payload in _sdk_events(resp, ttft):
                    clock.kick()               # 收到块 ⇒ 重新上弦（首字那一段到此结束）
                    now = time.time()
                    if first_t is None and payload.get("choices"):
                        d0 = payload["choices"][0].get("delta") or {}
                        if (d0.get("content") or d0.get("reasoning_content")
                                or d0.get("tool_calls")):
                            first_t = now
                    stream_stats["maxgap"] = max(stream_stats.get("maxgap", 0.0), now - last_t)
                    last_t = now
                    u = payload.get("usage")
                    if u:
                        out_n = int(u.get("completion_tokens") or 0)
                        in_n = int(u.get("prompt_tokens") or 0)
                        miss_n = int(u.get("prompt_cache_miss_tokens") or 0)
                        hit_n = int(u.get("prompt_cache_hit_tokens") or 0)
                        # ★ 2026-10-02：只认 DeepSeek 的 `prompt_cache_hit_tokens` 是不够的——
                        #   一部分网关（标准 OpenAI 拼法）只给 `prompt_tokens_details.cached_tokens`，
                        #   那时命中会被报成 0（看着像缓存整段失效，比不报还坑）。两个都读。
                        if not hit_n:
                            hit_n = _cached_tokens(u)
                        if not miss_n and in_n:
                            miss_n = max(0, in_n - hit_n)
                        # ★ "usage 在不在" **不足以**判断有没有真数：本机 qoder-flash 网关**原先**
                        #   会回一个**全 0 的 usage 对象**——只看"在不在"就会把它当成"报了真数"，
                        #   于是估算分支不触发、显示照旧 `输出0.0tok`（2026-09-20 实测栽过）。
                        #   真调用不可能 prompt/completion 同时为 0 ⇒ **全 0 一律按"没报"处理**。
                        stream_stats["usage_reported"] = bool(out_n or in_n or miss_n or hit_n)
                        stream_stats["out_tokens"] = out_n
                        det = u.get("completion_tokens_details")
                        stream_stats["reason_tokens"] = int((det or {}).get("reasoning_tokens") or 0)
                        stream_stats["hit"] = hit_n
                        stream_stats["miss"] = miss_n
                    choices = payload.get("choices") or []
                    if not choices:
                        continue
                    choice = choices[0] or {}
                    finish_reason = choice.get("finish_reason")
                    if isinstance(finish_reason, str) and finish_reason:
                        stream_stats["stop_reason"] = finish_reason
                    d = choice.get("delta") or {}
                    rd = d.get("reasoning_content")
                    if rd:
                        r_s += rd
                        _stream_notify(on_delta, 'thinking', rd)
                    cd = d.get("content")
                    if cd:
                        c_s += cd
                        _stream_notify(on_delta, 'body', cd)
                    for i, tc in enumerate(d.get("tool_calls") or []):
                        # index 缺失的网关按出现位次排（int 化防字符串下标混进排序）
                        try:
                            slot_key = int(tc.get("index", i))
                        except (TypeError, ValueError):
                            slot_key = i
                        slot = tool_acc.setdefault(slot_key, {"id": None, "type": "function",
                                                              "function": {"name": "", "arguments": ""}})
                        if tc.get("id"):
                            slot["id"] = tc["id"]
                        if tc.get("type"):
                            slot["type"] = tc["type"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            slot["function"]["name"] += fn["name"]
                        if fn.get("arguments"):
                            slot["function"]["arguments"] += fn["arguments"]
            except TimeoutError:
                raise TimeoutError(
                    ("首字" if first_t is None else "流内")
                    + f"等待超过 {(ttft if first_t is None else gap):g}s"
                      f"（一直没等到新的输出块）") from None
            finally:
                if resp is not None:
                    resp.close()
        stream_stats["wall"] = time.time() - wall0
        if first_t:
            stream_stats["first"] = first_t - wall0
            stream_stats["stream"] = max(0.0, last_t - first_t)
        msg = {"content": c_s, "reasoning_content": r_s}
        if tool_acc:
            msg["tool_calls"] = [tool_acc[i] for i in sorted(tool_acc)]
        # ★ 提供方没报用量 ⇒ 用**本地估算**兜底并打 `estimated` 标记。绝不把"没报"当成 0：
        #   那样看海台会打印 `输出0.0tok(思考0.0)`，看起来像"模型一个字都没说"，是骗人的显示
        #   （用户 2026-09-20：「报错误的会导致估价错误……那应该改游戏，而不是改网关」）。
        #   客户端据此把数字显示成 `≈`。
        #   ★ 2026-10-02 更正：本机 qoder-flash 网关**原先**回全 0，但根因不在"上游不给计数"——
        #   上游每块都带 usage（含 cached_tokens/credits），是网关 `_parse_chunk` 把它丢了。
        #   网关已修，现在这条路会带上真数；这里的估算分支留着兜底**没报用量的网关**，
        #   全 0 一律按"没报"处理这条纪律照旧（真调用不可能 prompt/completion 同时为 0）。
        #   注意：这组数只服务**展示**；上下文规划器用的是记录体积（`ctx.size_fn`），不吃它。
        if not stream_stats.get("usage_reported"):
            stream_stats["estimated"] = True
            stream_stats["out_tokens"] = (est_tokens(c_s) + est_tokens(r_s)
                                          + sum(est_tokens(tc["function"]["arguments"])
                                                for tc in msg.get("tool_calls") or []))
            stream_stats["reason_tokens"] = est_tokens(r_s)
        return msg, stream_stats

    def complete_text(self, messages, cfg, max_tokens=None, tools=None):
        """普通**非流式**调用（记忆压缩用）：**总时长**上限（默认 900s，
        用户 2026-09-20「非流式900」）。

        非流式没有"块间隔"可看（整段就一个响应），只能整段计时 ⇒ 用 `hard_timeout`
        而不是流式那套两段看门狗（`stream_timeout`）。900 是"一次压缩能跑多久"的余量，
        跟流式那两个数不是一个量纲，别混。

        `tools`（2026-10-02 加）：**只为前缀缓存**——压缩调用现在接着上一次请求的前缀
        往下发（`clients.llm.LLMClient._compress`），工具声明也在那段前缀里，少发一份就整段不命中。
        ★ **不许改成 `tool_choice="none"`**：真端点实测（`tools/anthropic_prefix_probe.py`，
        冷缓存那一轮）——`none` 会让网关**整个丢掉 tools 段**（prompt 直接少 265 token），
        前缀从 system 之后当场断掉，命中率塌到 40%（只剩 system 那点）；照发
        `tool_choice="auto"`（与主请求逐字一致）则命中 93.6%、miss 只剩尾随指令。
        所以这里发的就是主请求**同一份** tools + auto，靠尾随指令里那句
        "不要调用任何工具"约束模型（DSH 的 compact 也是这么做的）。
        `tools=None` 时请求与旧版逐字段相同。
        返回值改成 `(text, stats)`（2026-10-02）：压缩调用的命中率此前**没有任何统计**
        （📊 只统计 `chat_turn`），改完必须看得到——否则这次改动只能"感觉快了"。
        """
        # 压缩不需要思考：一律发 thinking:disabled（用户 2026-09-19「行为按 deepseek
        #   处理」——和 chat_turn 同源，扩展字段不再按端点能力分化）。
        body: dict = {"model": cfg["model"],
                      "messages": _public_messages(messages, vision=cfg.get("vision", False),
                                                   renderer=cfg.get("_ui_expand_message")),
                      "temperature": 0.3,
                      "thinking": {"type": "disabled"}}
        if max_tokens is NO_OUTPUT_LIMIT:
            # 压缩输出不设上限（见 NO_OUTPUT_LIMIT）：不发 max_tokens，长度交端点。
            # opencode/hy4-flash 网关实测：省略后 13.3k token 以 stop 自然收尾；
            # 端点若回 length（它自己的硬顶）⇒ 上层既有截断纪律照判失败，不收腰斩摘要。
            pass
        else:
            body["max_tokens"] = int(max_tokens if max_tokens is not None
                                     else cfg.get("ctx_compact_tokens", 1500))
        if tools:
            body["tools"] = list(tools)
            body["tool_choice"] = "auto"       # 与 chat_turn 同值：前缀必须逐字节一致
        limit = float(cfg.get("api_timeout", 900))
        wall0 = time.time()
        with hard_timeout(limit, "非流式调用超时"), _openai_client(cfg, limit) as client:
            payload = _as_dict(_sdk_call(client.chat.completions.create, body, timeout=limit))
        choice = (payload.get("choices") or [{}])[0] or {}
        message = choice.get("message") or {}
        text = str(message.get("content") or "").strip()
        stats = _nonstream_stats(payload.get("usage"), text, time.time() - wall0)
        stats["stop_reason"] = "tool_calls" if message.get("tool_calls") else choice.get("finish_reason")
        if reasoning := message.get("reasoning_content"):
            stats["reasoning_content"] = reasoning
        return text, stats


# ---------------------------------------------------------------------------
# OpenAI Responses API（provider="responses"，2026-10-24 接线）
# ---------------------------------------------------------------------------
def _responses_tool(t: dict) -> dict:
    """OpenAI 工具 schema → Responses：`function.{name,description,parameters}`
    拆平到顶层（Responses 的函数工具没有 chat 那层 function 壳）。"""
    fn = t.get("function") or {}
    out = {"type": "function", "name": str(fn.get("name") or ""),
           "parameters": fn.get("parameters") or {"type": "object", "properties": {}}}
    if fn.get("description"):
        out["description"] = str(fn["description"])
    return out


def _responses_input_blocks(content) -> list[dict]:
    """user 内容 → Responses 输入块（`input_text` / `input_image`）。

    Responses 的图片输入就是 `image_url` **字符串**（不是 chat 那层
    `{"url": …}` 嵌套对象），data URL 与 http(s) URL 都照发。"""
    if not isinstance(content, list):
        return [{"type": "input_text", "text": str(content or "")}]
    blocks: list[dict] = []
    for block in content:
        if block.get("type") == "text":
            blocks.append({"type": "input_text", "text": str(block.get("text") or "")})
        elif block.get("type") == "image_url":
            blocks.append({"type": "input_image",
                           "image_url": block["image_url"]["url"]})
        else:
            raise ValueError("不支持的多模态用户块")
    return blocks


def _responses_messages(messages: list[dict], cfg: dict) -> list[dict]:
    """OpenAI 形态 messages → Responses `input` 项（**只读不写**调用方那些 dict）。

    · `role="system"` 提到顶层 `instructions`（`_responses_body` 管），这里跳过；
    · assistant → `output_text` 块 + 每个工具调用一条 `function_call` 项
      （`arguments` 原样发字符串——Responses 本来就是字符串，被截断的 JSON 也照发，
      引擎执行时自己会拒）；
    · `role="tool"` → `function_call_output` 项（与 Anthropic 不同：**不用**合成进
      user 消息，Responses 的 input 本来就按项排列）；
    · **不回放 reasoning**：思考项要连加密内容（encrypted_content）才可跨请求回放，
      本层存的是纯文本思考、没有那玩意——重发必被拒；缺了只是少一段思考（与
      Anthropic 缺签名降级同一条纪律：宁少一段思考，不冒一个 400 终止整局）。
    """
    out: list[dict] = []
    for stored in messages:
        m = _map_message(stored, vision=cfg.get("vision", False),
                         renderer=cfg.get("_ui_expand_message"))
        role = m.get("role")
        if role == "system":
            continue
        if role == "tool":
            out.append({"type": "function_call_output",
                        "call_id": str(m.get("tool_call_id") or ""),
                        "output": str(m.get("content") or "")})
            continue
        if role == "assistant":
            if m.get("content"):
                out.append({"role": "assistant",
                            "content": [{"type": "output_text", "text": str(m["content"])}]})
            for i, tc in enumerate(m.get("tool_calls") or []):
                fn = tc.get("function") or {}
                out.append({"type": "function_call",
                            "call_id": str(tc.get("id") or f"call_{i}"),
                            "name": str(fn.get("name") or ""),
                            "arguments": str(fn.get("arguments") or "{}")})
            continue
        # user（含 role 认不出的）：内容照发，别丢
        out.append({"role": "user", "content": _responses_input_blocks(m.get("content"))})
    return out


def _responses_reasoning(cfg: dict) -> dict:
    """`reasoning` 参数：Responses 路 thinking 开关的对应物。

    enabled（缺省）⇒ `{"effort": reasoning_effort 或 medium, "summary": "auto"}`——
    summary 必须开着：思考正文（reasoning_content）就是从 reasoning summary 的
    流式文本里取的，关了就什么都看不到；
    disabled ⇒ **显式**发 `{"effort": "none"}`（与 Anthropic 路 2026-10-01 那条教训
    同源：「不发」不等于「关掉」——显式关，别赌端点默认）。
    """
    mode = str(cfg.get("thinking") or "enabled").strip().lower()
    if mode in ("disabled", "off", "false", "0", "none", "no"):
        return {"effort": "none"}
    return {"effort": str(cfg.get("reasoning_effort") or "medium"), "summary": "auto"}


def _responses_body(messages: list[dict], tools, cfg: dict, stream: bool) -> dict:
    """拼请求体（默认值都收在这里）。

    `max_output_tokens` 缺省 16384 = 另两条路同一个数（好让 clients/context.py 的
    `ctx_reserve_out` 对三条路都成立）；`store:false`——本层不用
    previous_response_id、回放全靠重发 input，不在服务端留状态（ZDR 端点还强制
    要求它）。`tools` 空就不发这个字段（与另两条路同口径，不发更干净）。
    """
    body: dict = {"model": cfg["model"],
                  "input": _responses_messages(messages, cfg),
                  "max_output_tokens": int(cfg.get("max_tokens", 16384)),
                  "reasoning": _responses_reasoning(cfg),
                  "store": False}
    parts = [str(m.get("content") or "") for m in messages if m.get("role") == "system"]
    text = "\n\n".join(p for p in parts if p)
    if text:
        body["instructions"] = text
    tlist = [_responses_tool(t) for t in (tools or [])]
    if tlist:
        body["tools"] = tlist
        body["tool_choice"] = "auto"
    if cfg.get("temperature") is not None:
        body["temperature"] = float(cfg.get("temperature", 0.3))
    if stream:
        body["stream"] = True
    return body


def _responses_usage_stats(usage: dict, stats: dict) -> None:
    """Responses 的 usage（dict）并进 stats：cached_tokens→hit，input-hit→miss，
    output→out_tokens，reasoning_tokens→reason_tokens（该路**真报**思考 token，
    不用像 Anthropic 路那样本地估算打 ≈）。"""
    det = usage.get("input_tokens_details") or {}
    hit = int(det.get("cached_tokens") or 0)
    in_n = int(usage.get("input_tokens") or 0)
    odet = usage.get("output_tokens_details") or {}
    stats["hit"] = hit
    stats["miss"] = max(0, in_n - hit)
    stats["out_tokens"] = int(usage.get("output_tokens") or 0)
    stats["reason_tokens"] = int(odet.get("reasoning_tokens") or 0)
    stats["usage_reported"] = bool(in_n or stats["out_tokens"] or hit or stats["miss"])


def _responses_stop(status, incomplete_details) -> str | None:
    """Responses 的收尾状态 → 另两条路同义的 stop_reason。

    `incomplete` + `max_output_tokens` → "max_tokens"（与 Anthropic 路同词，续写
    `_tailing_continue` 就靠它触发；`clients.llm.LLMClient._compact` 认 length/
    max_tokens 两个词，也覆盖）。"""
    if status == "completed":
        return "stop"
    if status == "incomplete":
        reason = str((incomplete_details or {}).get("reason") or "")
        return "max_tokens" if reason == "max_output_tokens" else (reason or "incomplete")
    return None            # 没走到收尾事件（流中途断）：stats 照样拼，用量走估算


class ResponsesCompat:
    """OpenAI Responses API（`provider="responses"`）。2026-10-24 接线，2026-11-25 起走
    `openai` 官方 SDK 的 `client.responses`，与另两条路共用 `_retry_stream` 重试
    窗口与 `_tailing_continue` 续写。映射配方：

    ① tools：`{function:{name,description,parameters}}` → 拆平的
       `{type:"function",name,description,parameters}`；`tool_choice` 一律 "auto"；
    ② system 消息 → 顶层 `instructions`（前缀布局：instructions → tools → input）；
    ③ `assistant.tool_calls` → 每个调用一条 `function_call` 项；`role="tool"` →
       `function_call_output` 项（一对一，不用合成 user）；
    ④ `reasoning_content` ↔ reasoning summary 文本：**只收不回放**（思考项要连
       encrypted_content 才可回放，本层没有——宁少一段思考，不冒 400）；
    ⑤ 重试分类与另两条路同一口径（`is_fatal`，429 也算可重试=给"当场续费"留窗口）；
       `incomplete/max_output_tokens` 用 message tailing 续写（只在**没吐工具调用**时续）；
    ⑥ 用量映射：cached_tokens→hit，input-hit→miss，output→out_tokens，
       reasoning_tokens→reason_tokens（真报，不打 ≈）。
    """

    def __init__(self, cfg: dict):
        self.cfg = cfg
        _sdk("openai")      # 开局前加载（含原生扩展），缺包在配置阶段就报

    def chat_turn(self, messages, tools, cfg, on_retry=None, on_delta=None):
        msg, stats = _retry_stream(self._stream_once, messages, tools, cfg,
                                   on_retry, on_delta)
        return _tailing_continue(self._stream_once, messages, tools, cfg,
                                 msg, stats, on_delta)

    def _stream_once(self, messages, tools, cfg, on_delta=None):
        """一次流式调用 + 聚合：返回 (msg, stats)，字段与另两条路**完全同名同义**
        （wall/stream/first/maxgap/out_tokens/reason_tokens/hit/miss/
        usage_reported/estimated），回合循环、看海台与 ctx.record_hit 一行不用改。

        事件流是 Responses 形态（`event: response.xxx`）：
        output_item.added/done、output_text.delta/done、
        reasoning_summary_text.delta、function_call_arguments.delta/done、
        response.completed / incomplete / failed、error。
        聚合按"到达顺序"拍平成 content+reasoning_content 两个字符串（与 Anthropic 路
        同一个简化：多 message 块本就分不回去了）。"""
        body = _responses_body(messages, tools, cfg, stream=True)
        ttft = float(cfg.get("api_ttft_timeout", 180))
        gap = float(cfg.get("api_chunk_timeout", 60))
        usage: dict = {}
        status: str | None = None
        incomplete_details: dict = {}
        c_s, r_s = "", ""
        calls: dict[str, dict] = {}       # item_id → {call_id,name,arguments}（按到达排序）
        stats: dict = {}
        wall0 = time.time()
        first_t = None
        last_t = wall0

        def call_slot(payload: dict, item: dict | None = None) -> dict:
            """按 item_id 取/建 function_call 槽位（added/delta/done 三处都要能补）。"""
            iid = str((item or {}).get("id") or payload.get("item_id") or "")
            slot = calls.setdefault(iid, {"call_id": "", "name": "", "arguments": ""})
            if item:
                if item.get("call_id"):
                    slot["call_id"] = str(item["call_id"])
                if item.get("name"):
                    slot["name"] = str(item["name"])
            return slot

        with stream_timeout(ttft, gap) as clock, _openai_client(cfg, ttft) as client:
            resp = None
            try:
                resp = _sdk_call(client.responses.create, body, timeout=ttft)
                for kind, payload in _sdk_events(resp, ttft):
                    clock.kick()          # 有事件进来就重新上弦
                    now = time.time()
                    stats["maxgap"] = max(stats.get("maxgap", 0.0), now - last_t)
                    last_t = now
                    if kind == "error":
                        err = payload.get("error") or {}   # 官方 error 事件 {code,message,param}
                        raise EndpointError(f"{err.get('code') or 'error'}: "
                                            f"{str(err.get('message'))[:300]}")
                    if kind in ("response.completed", "response.incomplete",
                                "response.failed"):
                        r = payload.get("response") or {}
                        usage.update(r.get("usage") or {})
                        status = r.get("status") or status
                        if kind == "response.failed":
                            err = r.get("error") or {}
                            raise EndpointError(f"response.failed: "
                                                f"{str(err.get('message'))[:300]}")
                        if kind == "response.incomplete":
                            incomplete_details = r.get("incomplete_details") or {}
                        continue
                    item = payload.get("item") or {}
                    if kind == "response.output_item.added":
                        if item.get("type") == "function_call":
                            call_slot(payload, item)
                    elif kind == "response.output_item.done":
                        if item.get("type") == "function_call":
                            slot = call_slot(payload, item)
                            if item.get("arguments") and not slot["arguments"]:
                                slot["arguments"] = str(item["arguments"])
                        elif item.get("type") == "message" and not c_s:
                            # 只发 done 不发 delta 的网关：整条 message 在 done 里
                            parts = "".join(
                                str(p.get("text") or "") for p in (item.get("content") or [])
                                if p.get("type") == "output_text")
                            c_s = c_s or parts
                            if c_s:
                                _stream_notify(on_delta, 'body', c_s)
                        elif item.get("type") == "reasoning" and not r_s:
                            r_s = r_s or "".join(
                                str(p.get("text") or "") for p in (item.get("summary") or [])
                                if p.get("type") == "summary_text")
                            if r_s:
                                _stream_notify(on_delta, 'thinking', r_s)
                    elif kind == "response.output_text.delta":
                        if first_t is None:
                            first_t = now        # "首字"= 第一个真吐字的事件
                        c_s += str(payload.get("delta") or "")
                        _stream_notify(on_delta, 'body', str(payload.get("delta") or ""))
                    elif kind == "response.output_text.done":
                        if not c_s:
                            c_s = str(payload.get("text") or "")
                            _stream_notify(on_delta, 'body', c_s)
                    elif kind in ("response.reasoning_summary_text.delta",
                                  "response.reasoning_text.delta"):
                        if first_t is None:
                            first_t = now
                        piece = str(payload.get("delta") or "")
                        r_s += piece
                        _stream_notify(on_delta, 'thinking', piece)
                    elif kind == "response.function_call_arguments.delta":
                        if first_t is None:
                            first_t = now
                        call_slot(payload)["arguments"] += str(payload.get("delta") or "")
                    elif kind == "response.function_call_arguments.done":
                        slot = call_slot(payload)
                        if not slot["arguments"]:
                            slot["arguments"] = str(payload.get("arguments") or "")
            except TimeoutError:
                raise TimeoutError(
                    ("首字" if first_t is None else "流内")
                    + f"等待超过 {(ttft if first_t is None else gap):g}s"
                      f"（一直没等到新的输出块）") from None
            finally:
                if resp is not None:
                    resp.close()

        msg: dict = {"content": c_s, "reasoning_content": r_s}
        tool_calls = []
        for iid, slot in calls.items():
            if not slot["name"]:
                continue         # 连名字都没有的项：认不出是什么工具，别造必败的调用
            tool_calls.append({"id": str(slot["call_id"] or iid or f"call_{len(tool_calls)}"),
                               "type": "function",
                               "function": {"name": slot["name"],
                                            "arguments": slot["arguments"] or "{}"}})
        if tool_calls:
            msg["tool_calls"] = tool_calls

        _responses_usage_stats(usage, stats)
        stats["stop_reason"] = _responses_stop(status, incomplete_details)
        stats["wall"] = time.time() - wall0
        if first_t:
            stats["first"] = first_t - wall0
            stats["stream"] = max(0.0, last_t - first_t)
        if not stats["usage_reported"]:
            # 与另两条路同一条纪律：没报就当"没报"（本地估算 + 打 ≈），绝不把没报当 0
            stats["estimated"] = True
            stats["out_tokens"] = (est_tokens(c_s) + est_tokens(r_s)
                                   + sum(est_tokens(c["function"]["arguments"])
                                         for c in tool_calls))
            stats["reason_tokens"] = est_tokens(r_s)
        return msg, stats

    def complete_text(self, messages, cfg, max_tokens=None, tools=None):
        """普通**非流式**调用（记忆压缩用）：**总时长**上限（默认 900s）。

        与另两条路同一口径：思考**显式关**（`reasoning.effort="none"`，不发 summary）；
        `tools` 只为前缀缓存照发（`tool_choice` 保持 auto——别改 none，那条实测
        教训见 `OpenAICompat.complete_text` 的注）。返回 (text, stats)，usage
        口径与 `chat_turn` 相同。**不重试**：压缩失败由 mp_ai 兜住。"""
        body = _responses_body(messages, tools, cfg, stream=False)
        body["reasoning"] = {"effort": "none"}
        if max_tokens is NO_OUTPUT_LIMIT:
            # 压缩输出不设上限（见 NO_OUTPUT_LIMIT）：`_responses_body` 从 cfg.max_tokens
            # 带了一个缺省顶（16384），这里摘掉，长度交端点自己的默认；
            # 回 max_tokens 即端点硬顶 ⇒ 上层照判失败，不收腰斩摘要。
            body.pop("max_output_tokens", None)
        else:
            body["max_output_tokens"] = int(max_tokens if max_tokens is not None
                                             else cfg.get("ctx_compact_tokens", 1500))
        limit = float(cfg.get("api_timeout", 900))
        wall0 = time.time()
        with hard_timeout(limit, "非流式调用超时"), _openai_client(cfg, limit) as client:
            payload = _as_dict(_sdk_call(client.responses.create, body, timeout=limit))
        r = payload.get("response") or payload
        output = r.get("output") or []
        text = "".join(str(p.get("text") or "")
                       for item in output if item.get("type") == "message"
                       for p in (item.get("content") or [])
                       if p.get("type") == "output_text").strip()
        stats: dict = {"wall": time.time() - wall0}
        _responses_usage_stats(r.get("usage") or {}, stats)
        if not stats["usage_reported"]:
            stats["estimated"] = True               # 同 chat_turn：没报就当没报，别装成 0
            stats["out_tokens"] = est_tokens(text)
        if any(item.get("type") == "function_call" for item in output):
            stats["stop_reason"] = "tool_calls"
        else:
            stats["stop_reason"] = _responses_stop(r.get("status"), r.get("incomplete_details") or {})
        reasoning = ''.join(str(part.get('text') or '')
                            for item in output if item.get('type')=='reasoning'
                            for part in (item.get('summary') or []))
        if reasoning:stats['reasoning_content']=reasoning
        return text, stats


# ---------------------------------------------------------------------------
# Anthropic Messages 协议（provider="anthropic"，2026-10-01 接线）
# ---------------------------------------------------------------------------
ANTHROPIC_VERSION = "2023-06-01"


# `AnthropicError` 已上移为共用层 `EndpointError` 的别名（三条提供方一套错误分类），
# 定义见文件前部 `AnthropicError = EndpointError`。


def anthropic_base_url(base_url: str) -> str:
    """`base_url` → 交给 SDK 的 base（SDK 自己补 `/v1/messages`）。**已带 `/v1` 的先摘掉**，
    免得拼出 `/v1/v1/messages`。

    两种 base 都要对：`https://api.deepseek.com/anthropic` → `…/anthropic/v1/messages`；
    Claude Code 形态的 `https://…/apps/anthropic` → `…/apps/anthropic/v1/messages`。
    """
    base = str(base_url or "").rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


def _anthropic_headers(cfg: dict) -> dict:
    """请求头。

    · 鉴权缺省 `authorization: Bearer <key>`——.claude 里各家网关用的都是
      `ANTHROPIC_AUTH_TOKEN` 那条；实测 `x-api-key` **单独发**也收，用 `anthropic_auth`
      切到 `x-api-key` / `both`（官方 Anthropic 的 API key 就是 x-api-key 那套）。
    · `anthropic_beta` 原样透传（如 `context-1m-2025-08-07` 这类 beta 头；不配就不发）。
    """
    key = str(cfg.get("api_key") or "")
    if not key:
        raise ValueError("provider=anthropic 需要 api_key")
    headers = {"anthropic-version": str(cfg.get("anthropic_version") or ANTHROPIC_VERSION)}
    mode = str(cfg.get("anthropic_auth") or "bearer").strip().lower()
    if mode in ("bearer", "both"):
        headers["authorization"] = "Bearer " + key
    if mode in ("x-api-key", "both"):
        headers["x-api-key"] = key
    beta = cfg.get("anthropic_beta")
    if beta:
        headers["anthropic-beta"] = (beta if isinstance(beta, str)
                                     else ",".join(str(b) for b in beta))
    return headers


def _anthropic_thinking(cfg: dict) -> dict | None:
    """`thinking` 参数：开关与 OpenAI 那路同源（`enabled`/`disabled`），缺省 enabled
    （2026-09-19「行为按 deepseek 处理」的同一口径，不按端点能力分化）。

    `budget_tokens` **默认不发**：官方 Anthropic 必填它，但本实现实际服务的两条网关
    （DeepSeek 官方 anthropic 路由 / Aliyun token-plan）都不要求（实测不带也 200），
    而**发了就是给思考设上限**——会砍掉长思考。要发就配 `anthropic_thinking_budget`。
    """
    mode = str(cfg.get("thinking") or "enabled").strip().lower()
    if mode in ("disabled", "off", "false", "0", "none", "no"):
        return None
    out: dict = {"type": "enabled"}
    budget = cfg.get("anthropic_thinking_budget")
    if budget:
        out["budget_tokens"] = max(1024, int(budget))
    return out


def _anthropic_tool(t: dict) -> dict:
    """OpenAI 工具 schema → Anthropic：`function.parameters` → **顶层** `input_schema`。"""
    fn = t.get("function") or {}
    out = {"name": str(fn.get("name") or ""),
           "input_schema": fn.get("parameters") or {"type": "object", "properties": {}}}
    if fn.get("description"):
        out["description"] = str(fn["description"])
    return out


def _anthropic_assistant_blocks(m: dict, model: str) -> list[dict]:
    """一条 OpenAI 形态的 assistant 消息 → Anthropic content blocks
    （顺序固定：thinking → text → tool_use，Anthropic 要求 thinking 在最前）。

    thinking **只在签名齐全且模型对得上时才回放**：签名由提供方产出、绑死在具体模型上
    （跨模型不可移植），缺了就整块不发——官方 API 对"签名缺失/被改"直接 400，
    而 400 在本项目里等于**终止整局**（用户 2026-09-20 口径），宁少一段思考。
    （实测 DeepSeek 那条路由既不校验签名也不强制回放，但这是端点脾气，不是协议保证。）
    """
    blocks: list[dict] = []
    reasoning = str(m.get("reasoning_content") or "").strip()
    sig = m.get(REPLAY_KEY) or {}
    if (reasoning and isinstance(sig, dict) and sig.get("signature")
            and str(sig.get("model") or "") == str(model)):
        blocks.append({"type": "thinking", "thinking": reasoning,
                       "signature": str(sig["signature"])})
    if m.get("content"):
        blocks.append({"type": "text", "text": str(m["content"])})
    for i, tc in enumerate(m.get("tool_calls") or []):
        fn = tc.get("function") or {}
        raw = fn.get("arguments")
        try:
            parsed = tool_arguments(raw)
        except ValueError:
            # A historical rejection still needs a protocol-valid tool-use block.
            parsed = {}
        blocks.append({"type": "tool_use", "id": str(tc.get("id") or f"call_{i}"),
                       "name": str(fn.get("name") or ""), "input": parsed})
    return blocks


def _anthropic_system(messages: list[dict], cfg: dict) -> list[dict] | None:
    """把 role="system" 提到顶层 `system` 参数（前缀布局不变：system 依旧在最前）。

    `anthropic_cache_control` 为真时在末尾打一个显式缓存断点
    （`cache_control:{type:"ephemeral"}`）——实测这条网关收、且与隐式缓存表现一致；
    缺省不打（隐式缓存已经够用，少一个字段少一分 400 的面）。
    """
    parts = [str(m.get("content") or "") for m in messages if m.get("role") == "system"]
    text = "\n\n".join(p for p in parts if p)
    if not text:
        return None
    block: dict = {"type": "text", "text": text}
    if cfg.get("anthropic_cache_control"):
        block["cache_control"] = {"type": "ephemeral"}
    return [block]


def _anthropic_messages(messages: list[dict], model: str, cfg: dict) -> list[dict]:
    """OpenAI 形态 messages → Anthropic messages（**只读不写**调用方那些 dict）。

    三条规则：
      · 连续的 `role="tool"` **合成一条 user 消息里的多个 tool_result**——Anthropic 的
        工具结果就该长这样（一条 user 里跟 N 个 block），不是每个调用一条消息；
      · `role="system"` 由 `_anthropic_system` 提到顶层，这里跳过；
      · assistant 若一个 block 都拼不出来（正文空、没调工具、thinking 又因缺签名被丢）
        ⇒ **整条跳过**：Anthropic 不收空 content。

    工具结果那条 user 后面紧跟"最新状态"那条 user，是**连续两条 user**——实测这条网关收
    （不必为了交替角色把状态并进 tool_result 里，那反而会把状态面板塞进工具结果）。
    """
    out: list[dict] = []
    pending: list[dict] = []

    def flush() -> None:
        if pending:
            out.append({"role": "user", "content": list(pending)})
            pending.clear()

    for stored in messages:
        m = _map_message(stored, vision=cfg.get("vision", False), renderer=cfg.get("_ui_expand_message"))
        role = m.get("role")
        if role == "system":
            continue
        if role == "tool":
            tid = str(m.get("tool_call_id") or "")
            text = str(m.get("content") or "")
            # 没有 tool_call_id 的（配不上 tool_use）当普通文本发：造一个空 id 出去必 400
            pending.append({"type": "tool_result", "tool_use_id": tid, "content": text}
                           if tid else {"type": "text", "text": text})
            continue
        flush()
        if role == "assistant":
            blocks = _anthropic_assistant_blocks(m, model)
            if blocks:
                out.append({"role": "assistant", "content": blocks})
        else:
            # user（含 role 认不出的）：内容照发，别丢
            out.append({"role": "user",
                        "content": _anthropic_user_blocks(m.get("content"))})
    flush()
    return out


def _anthropic_body(messages: list[dict], tools, cfg: dict, stream: bool) -> dict:
    """拼请求体（默认值都收在这里）。

    `max_tokens` 缺省 16384 = OpenAI 那路的同一个数，好让 clients/context.py 的 `ctx_reserve_out`
    对两条路都成立；`temperature` **夹到 [0,1]**（OpenAI 兼容那路允许 0~2，Anthropic
    只到 1；实测这条网关 1.5 也照收，但官方 API 会 400——夹一下比崩一局便宜）。
    `tools` 空就不发这个字段（`tools: []` 实测也收，但不发更干净）。
    """
    body: dict = {"model": cfg["model"],
                  "max_tokens": int(cfg.get("max_tokens", 16384)),
                  "messages": _anthropic_messages(messages, cfg["model"], cfg)}
    system = _anthropic_system(messages, cfg)
    if system:
        body["system"] = system
    tlist = [_anthropic_tool(t) for t in (tools or [])]
    if tlist:
        body["tools"] = tlist
        # 一律 auto：**开思考时 Anthropic 只许 auto/none**，而循环本来也只发 auto
        body["tool_choice"] = {"type": "auto"}
    thinking = _anthropic_thinking(cfg)
    if thinking:
        body["thinking"] = thinking
        effort = cfg.get("reasoning_effort")
        if effort:
            body["output_config"] = {"effort": str(effort)}
    else:
        # Omission does not disable thinking on DeepSeek's compatible endpoint.
        body["thinking"] = {"type": "disabled"}
    if cfg.get("temperature") is not None:
        body["temperature"] = min(1.0, max(0.0, float(cfg.get("temperature", 0.3))))
    if stream:
        body["stream"] = True
    return body


def _block_index(payload: dict) -> int:
    """content block 的下标归一成 int（认不出就 0）。

    聚合与 `sorted(blocks.items())` 都靠它——真端点上 `index` 是整数，但**不能让一个字符串
    下标混进来**：那会让排序抛 TypeError，而这里抛异常＝整局终止，代价完全不对等。
    """
    try:
        return int(payload.get("index") or 0)
    except (TypeError, ValueError):
        return 0


def _absorb_delta(blocks: dict, payload: dict) -> None:
    """把一条 `content_block_delta` 并进对应 index 的块。

    四种 delta（实测这条网关都会发）：text_delta / thinking_delta / signature_delta /
    input_json_delta。**签名是流末尾单独一条 signature_delta 给的**（content_block_start
    里签名是空串）⇒ 必须按 index 累积，只看 start 拿不到签名。
    """
    idx = _block_index(payload)
    delta = payload.get("delta") or {}
    kind = delta.get("type")
    b = blocks.setdefault(idx, {})
    if kind == "text_delta":
        b.setdefault("type", "text")
        b["text"] = (b.get("text") or "") + (delta.get("text") or "")
    elif kind == "thinking_delta":
        b.setdefault("type", "thinking")
        b["thinking"] = (b.get("thinking") or "") + (delta.get("thinking") or "")
    elif kind == "signature_delta":
        b.setdefault("type", "thinking")
        b["signature"] = (b.get("signature") or "") + (delta.get("signature") or "")
    elif kind == "input_json_delta":
        b.setdefault("type", "tool_use")
        b["partial_json"] = (b.get("partial_json") or "") + (delta.get("partial_json") or "")


def _anthropic_client(cfg: dict, timeout: float):
    """Anthropic 官方客户端。请求头以 `_anthropic_headers` 为准，逐项钉住：

    · 凭据**显式**传 `auth_token`：SDK 不再去读 ANTHROPIC_API_KEY / AUTH_TOKEN 等环境变量
      （本机常有 Claude Code 自己的凭据，不能串用）；
    · `anthropic_auth=x-api-key` 时把 SDK 的 `Authorization` 头整条去掉，只发 x-api-key；
    · `anthropic-version` 覆盖 SDK 自带的新版本号，缺省仍是本层实测过的 2023-06-01。
    """
    headers = _anthropic_headers(cfg)
    anthropic = _sdk("anthropic")
    custom: dict = {k: v for k, v in headers.items() if k != "authorization"}
    if "authorization" not in headers:
        custom["Authorization"] = anthropic.omit
    return anthropic.Anthropic(auth_token=str(cfg["api_key"]),
                               base_url=anthropic_base_url(cfg["base_url"]),
                               default_headers=custom, **_client_kwargs(timeout))


class AnthropicCompat:
    """Anthropic Messages 协议（`provider="anthropic"`）。2026-10-01 接线，实测依据见模块
    docstring「Anthropic 那一路」。映射配方（即旧版"预留接口"注释的 ①~⑥）：

    ① tools：`{function:{name,description,parameters}}` → `{name,description,input_schema}`；
       `tool_choice` 一律 `{"type":"auto"}`（开思考时只许 auto/none，正合循环所发）；
    ② system 消息 → 顶层 `system`（前缀布局不变，要显式缓存断点就配 `anthropic_cache_control`）；
    ③ `assistant.tool_calls` → tool_use block；连续 `role="tool"` → **一条** user 消息里的
       多个 tool_result（`_anthropic_messages`）；
    ④ `reasoning_content` ↔ thinking block：回放要连签名，签名缺失/换了模型就整块不发
       （`_anthropic_assistant_blocks`），本路把签名顺手存回 assistant 消息的 `REPLAY_KEY`；
    ⑤ 重试分类与 OpenAI 那路同一口径（`is_fatal`，429 也算可重试=给"当场续费"留窗口）；
       `stop_reason="max_tokens"` 用 message tailing 续写（只在**没吐工具调用**时续）；
    ⑥ 用量映射：cache_read→hit，input+creation→miss，output→out_tokens；思考 token 该路
       不单独报 ⇒ 本地估算并打 `reason_estimated`（显示成 ≈）。

    传输走 `anthropic` 官方 SDK（2026-11-25 起，见 `_anthropic_client`）。
    """

    def __init__(self, cfg: dict):
        # 不缓存客户端：每次调用按当次 cfg 现建（逐国覆盖天然生效，也不跨线程共享连接）
        self.cfg = cfg
        _sdk("anthropic")   # 开局前加载（含原生扩展），缺包在配置阶段就报

    def chat_turn(self, messages, tools, cfg, on_retry=None, on_delta=None):
        msg, stats = self._call(messages, tools, cfg, on_retry, on_delta)
        return self._tail(messages, tools, cfg, msg, stats, on_delta)

    def _call(self, messages, tools, cfg, on_retry=None, on_delta=None):
        """带重试窗口的流式调用——2026-10-24 起三条提供方同一套实现（`_retry_stream`）。

        ★ 429（配额耗尽）**也走重试**：用户 2026-09-20「重试到本回合必须跳过时，再退出，
          而不是马上退——不然玩家要是当场续费呢」。窗口 = api_retries × api_retry_wait。
        ★ 4xx（鉴权/模型名/参数）直接抛——重试没意义，而抛出去由上层终止本局
          （这是"任何错误都应该直接终止游戏"那条口径，三条提供方一致）。
        """
        return _retry_stream(self._stream_once, messages, tools, cfg, on_retry, on_delta)

    def _tail(self, messages, tools, cfg, msg, stats, on_delta=None):
        """`stop_reason="max_tokens"` 的**续写**（message tailing）——2026-10-24 起
        与 Responses 路共用同一套实现（`_tailing_continue`），口径见其 docstring。"""
        return _tailing_continue(self._stream_once, messages, tools, cfg,
                                 msg, stats, on_delta)

    def _stream_once(self, messages, tools, cfg, on_delta=None):
        """一次流式调用 + 聚合：返回 `(msg, stats)`。

        字段与 `OpenAICompat._stream_once` **完全同名同义**（wall/stream/first/maxgap/
        out_tokens/reason_tokens/hit/miss/usage_reported/estimated），这样回合循环、
        看海台与 `ctx.record_hit` 一行都不用改。

        超时也照流式语义：`stream_timeout` 看"首字（第一个 content_block_delta）"与
        "流内间隔"，**没有总时长上限**；Windows 上它空转，靠 socket timeout 兜
        （那边 `first_t` 的判定把超时消息补成"首字/流内"，不然状态区看不出卡在哪）。
        """
        body = _anthropic_body(messages, tools, cfg, stream=True)
        ttft = float(cfg.get("api_ttft_timeout", 180))
        gap = float(cfg.get("api_chunk_timeout", 60))
        usage: dict = {}
        stop: str | None = None
        blocks: dict = {}
        stats: dict = {}
        wall0 = time.time()
        first_t = None
        last_t = wall0
        with stream_timeout(ttft, gap) as clock, _anthropic_client(cfg, ttft) as client:
            resp = None
            try:
                resp = _sdk_call(client.messages.create, body, timeout=ttft)
                for kind, payload in _sdk_events(resp, ttft):
                    clock.kick()          # 有事件进来就重新上弦
                    now = time.time()
                    stats["maxgap"] = max(stats.get("maxgap", 0.0), now - last_t)
                    last_t = now
                    if kind == "error":
                        err = payload.get("error") or {}
                        raise AnthropicError(f"{err.get('type') or 'error'}: "
                                             f"{str(err.get('message'))[:300]}")
                    if kind == "message_start":
                        usage.update(((payload.get("message") or {}).get("usage") or {}))
                    elif kind == "content_block_start":
                        block = dict(payload.get("content_block") or {})
                        blocks[_block_index(payload)] = block
                        # 有网关把整段文本直接放在 start 里（delta 一条不发）：照发一条
                        if block.get('type') == 'text':
                            _stream_notify(on_delta, 'body', block.get('text') or '')
                        elif block.get('type') == 'thinking':
                            _stream_notify(on_delta, 'thinking', block.get('thinking') or '')
                    elif kind == "content_block_delta":
                        if first_t is None:
                            first_t = now        # "首字"= 第一个真吐字的块，不是响应头
                        _absorb_delta(blocks, payload)
                        fragment = payload.get('delta') or {}
                        if fragment.get('type') == 'text_delta':
                            _stream_notify(on_delta, 'body', fragment.get('text') or '')
                        elif fragment.get('type') == 'thinking_delta':
                            _stream_notify(on_delta, 'thinking', fragment.get('thinking') or '')
                    elif kind == "message_delta":
                        stop = (payload.get("delta") or {}).get("stop_reason") or stop
                        usage.update(payload.get("usage") or {})   # ★ 累计用量在这条上
            except TimeoutError:
                raise TimeoutError(
                    ("首字" if first_t is None else "流内")
                    + f"等待超过 {(ttft if first_t is None else gap):g}s"
                      f"（一直没等到新的输出块）") from None
            finally:
                if resp is not None:
                    resp.close()

        text = "".join(str(b.get("text") or "") for _, b in sorted(blocks.items())
                       if b.get("type") == "text")
        think = "".join(str(b.get("thinking") or "") for _, b in sorted(blocks.items())
                        if b.get("type") == "thinking")
        # 签名只留"最后一块带签名的"那份：本层把整条 assistant 压平成 content+reasoning_content
        # 一个字符串，多 thinking 块（罕见）本就分不回去了——多块时回放的是合并文本+末块签名，
        # 这点简化写在 `_anthropic_assistant_blocks` 的注释里（该路由不校验，官方路由会拒，
        # 但那种请求本来就该走"分块存"的重构，不在这次接线的范围内）。
        signature = ""
        for _, b in sorted(blocks.items()):
            if b.get("type") == "thinking" and b.get("signature"):
                signature = str(b["signature"])
        calls = []
        for idx, b in sorted(blocks.items()):
            if b.get("type") != "tool_use":
                continue
            args = b.get("partial_json")
            if not args:                     # 有些网关直接在 block_start 里给完整 input
                inp = b.get("input")
                args = json.dumps(inp, ensure_ascii=False) if inp else "{}"
            calls.append({"id": str(b.get("id") or f"call_{idx}"), "type": "function",
                          "function": {"name": str(b.get("name") or ""), "arguments": args}})

        msg: dict = {"content": text, "reasoning_content": think}
        if signature and think:
            msg[REPLAY_KEY] = {"model": str(cfg["model"]), "signature": signature}
        if calls:
            msg["tool_calls"] = calls

        hit = int(usage.get("cache_read_input_tokens") or 0)
        miss = (int(usage.get("input_tokens") or 0)
                + int(usage.get("cache_creation_input_tokens") or 0))
        out_n = int(usage.get("output_tokens") or 0)
        stats["usage_reported"] = bool(hit or miss or out_n)
        stats["out_tokens"] = out_n
        stats["reason_tokens"] = est_tokens(think) if think else 0
        stats["hit"] = hit
        stats["miss"] = miss
        stats["stop_reason"] = stop
        stats["wall"] = time.time() - wall0
        if first_t:
            stats["first"] = first_t - wall0
            stats["stream"] = max(0.0, last_t - first_t)
        if not stats["usage_reported"]:
            # 与 OpenAI 那路同一条纪律：没报就当"没报"（本地估算 + 打 ≈），绝不把没报当 0
            stats["estimated"] = True
            stats["out_tokens"] = (est_tokens(text) + est_tokens(think)
                                   + sum(est_tokens(c["function"]["arguments"]) for c in calls))
            stats["reason_tokens"] = est_tokens(think)
        elif think:
            # 这条路不单独报思考 token（在 output_tokens 里，分不出来）⇒ 本地估、显示打 ≈
            stats["reason_estimated"] = True
        return msg, stats

    def complete_text(self, messages, cfg, max_tokens=None, tools=None):
        """普通**非流式**调用（记忆压缩用）：**总时长**上限（默认 900s）。

        与 `OpenAICompat.complete_text` 同一口径：**显式发 `thinking:{"type":"disabled"}`**。
        ★ **不能只是"不发这个字段"**：2026-10-01 真端点冒烟实测——这条网关**不声明时默认开
        思考**，于是 1500 的压缩预算被思考吃光、正文返回**空字符串**（压缩白跑一次）。
        探针里 `{"type":"disabled"}` 单发是 200（只回 text block），照 OpenAI 那路的写法发即可。
        **不重试**：压缩失败由 mp_ai 兜住（归档退回逐回合小结），与 OpenAI 那路一致。

        `tools`（2026-10-02 加）：这条协议的请求前缀顺序是 **tools → system → messages**，
        压缩调用要复用上一次请求的缓存前缀，工具声明就必须**一模一样地照发**——少发一份
        等于整个前缀从第一个字节就对不上。`tool_choice` 保持 `_anthropic_body` 默认的
        `{"type": "auto"}`（与主请求同值）；**别改 none**：真端点实测 `none` 会让网关丢掉
        tools 段，前缀从 system 之后断掉（详见 `OpenAICompat.complete_text` 那段注）。
        返回值改成 `(text, stats)`，usage 口径与 `chat_turn` 那条路相同。
        """
        body = _anthropic_body(messages, tools, cfg, stream=False)
        body["thinking"] = {"type": "disabled"}
        # thinking 已被强制 disabled ⇒ effort 透传那个键不该再跟着发
        # （`_anthropic_body` 是按"开思考"分支塞的 output_config，这里整段关掉，
        # 留着它就是给一个不思考的请求塞思考配置——实测网关不挑，但没必要带）。
        body.pop("output_config", None)
        if max_tokens is NO_OUTPUT_LIMIT:
            # 压缩输出不设上限（见 NO_OUTPUT_LIMIT）。这条协议**必填** max_tokens，
            # "无上限"只能落成大常数：8047（antigravity→Gemini）实测接受 65536
            # 并正常 end_turn；更严的端点若按模型上限拒绝会直接 400 抛出 ⇒
            # 压缩走失败回退，绝不静默收下截断摘要。
            body["max_tokens"] = 65536
        else:
            body["max_tokens"] = int(max_tokens if max_tokens is not None
                                     else cfg.get("ctx_compact_tokens", 1500))
        limit = float(cfg.get("api_timeout", 900))
        wall0 = time.time()
        with hard_timeout(limit, "非流式调用超时"), _anthropic_client(cfg, limit) as client:
            payload = _as_dict(_sdk_call(client.messages.create, body, timeout=limit))
        text = "".join(str(b.get("text") or "") for b in (payload.get("content") or [])
                       if b.get("type") == "text").strip()
        usage = payload.get("usage") or {}
        hit = int(usage.get("cache_read_input_tokens") or 0)
        miss = (int(usage.get("input_tokens") or 0)
                + int(usage.get("cache_creation_input_tokens") or 0))
        out_n = int(usage.get("output_tokens") or 0)
        stats: dict = {"wall": time.time() - wall0, "out_tokens": out_n, "reason_tokens": 0,
                       "hit": hit, "miss": miss,
                       "usage_reported": bool(hit or miss or out_n)}
        if not stats["usage_reported"]:
            stats["estimated"] = True               # 同 chat_turn：没报就当没报，别装成 0
            stats["out_tokens"] = est_tokens(text)
        stats['stop_reason'] = payload.get('stop_reason')
        reasoning = ''.join(str(b.get('thinking') or '') for b in (payload.get('content') or [])
                            if b.get('type')=='thinking')
        if reasoning:stats['reasoning_content']=reasoning
        return text, stats


def make_backend(cfg: dict):
    """按配置里的 provider 字段选提供方，**不按 base_url 猜**（2026-09-13：猜 URL 会
    踩代理/网关地址）。
      openai    -> OpenAICompat（任意 OpenAI 兼容端点，**行为按 DeepSeek 处理**）
      responses -> ResponsesCompat（OpenAI Responses API，2026-10-24 接线完成）
      anthropic -> AnthropicCompat（Anthropic Messages 协议，2026-10-01 接线完成）
    **provider 缺省即 openai**（不再强制显式声明），deepseek / ark / vLLM /
    openai-compat / claude 这些厂家名一律不再接受——它们本就是「OpenAI 兼容」，
    写 `openai` 即可。其它值 -> ValueError。"""
    prov = str(cfg.get("provider") or "openai").strip().lower()
    if prov == "openai":
        return OpenAICompat(cfg)
    if prov == "responses":
        return ResponsesCompat(cfg)
    if prov == "anthropic":
        return AnthropicCompat(cfg)
    if prov == "gemini":
        from clients.gemini import GeminiNative
        return GeminiNative(cfg)
    raise ValueError(f"未知 provider：{prov!r}（支持 openai / responses / anthropic / gemini；"
                     f"deepseek、ark、vLLM 等 OpenAI 兼容端点一律写 openai）")

