"""Live CodeBuddy minister. Reuse the external agent's socket and verified conversation."""
from hashlib import sha256
import json
import sys
from uuid import UUID, uuid4

from clients import context as ctx, memory
from clients.codebuddy import command_line, usage_stats, _run_streaming
from clients.external_agent import BRIDGE, ExternalAgentClient, TurnInputError
from clients.external_agent_cli import NAMES
from clients.provider import EndpointError
from clients.tool_io import tool_arguments


def validate_checkpoint(saved):
    try:
        if (not isinstance(saved, dict) or set(saved) != {'conversation_id', 'checkpoint', 'period', 'generation'}
                or any(type(saved[k]) is not int or saved[k] < 0 for k in ('period', 'generation'))):
            raise ValueError
        if str(UUID(saved['conversation_id'])) != saved['conversation_id']:
            raise ValueError
        state = saved['checkpoint']
        if (set(state) != {'workspace', 'config', 'transcript'}
                or UUID(state['workspace']).hex != state['workspace']):
            raise ValueError
        stamp = state['transcript']
        if (set(stamp) != {'size', 'sha256'} or type(stamp['size']) is not int or stamp['size'] <= 0
                or any(len(bytes.fromhex(v)) != 32 for v in (state['config'], stamp['sha256']))):
            raise ValueError
    except (AttributeError, TypeError, ValueError, KeyError) as exc:
        raise ValueError('Invalid CodeBuddy minister checkpoint') from exc


class MinisterAgent(ExternalAgentClient):
    """One CLI process per action phase. Never repeat a partially executed phase."""

    def __init__(self, seat, player, limit, on_stream, on_call):
        cfg = seat.cfg
        super().__init__({'agent': 'codebuddy', 'agent_executable': seat._provider().executable,
                          'model': cfg['model'], 'max_steps': limit,
                          'codebuddy_sandbox': cfg.get('codebuddy_sandbox', False)})
        self.seat, self.player = seat, player
        self.period = seat._observed_period
        self.limit = limit
        self.on_stream = on_stream
        self.on_call = on_call
        self.receipts = []
        self.delivered = 0
        self.step = 0
        self.result = None
        self.reported = False
        self.in_response = False
        self.system = seat._system(player) + (
            '\n你通过战国 MCP 执行本回合首辅职务。actions() 只列动作名和必填项，用 actions(name=动作名) 按需查详细参数，'
            '用 submit(action=动作名, arguments=参数对象) 执行，可在同一批发多项。'
            '例如 submit(action="query", arguments={"panel":"market"})。'
            '以当前战情、国策和新回执为准。end_turn 成功或君主接管后停止调用，只答已完成。')
        self.window = min(cfg.get('ctx_window') or 65536, cfg.get('codebuddy_context_window', 65536))
        settings = [player.actor, self.cfg, self.window, cfg.get('reasoning_effort'),
                    cfg.get('system_prompt'), cfg.get('extra_summary'), cfg.get('extra_prompt')]
        self.key = sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
        self._saved_turn = seat.state.codebuddy

    def _describe_actions(self, tools, name):
        if self.seat._yield_seat() or not self.player.action_state()['can_act']:
            raise TurnInputError('已结束或已交权，请停止调用')
        if name:
            return super()._describe_actions(tools, name)
        # A full catalog would be carried forward by the CLI on every later request.
        return [{'name': fn['name'], 'required': fn['parameters'].get('required', [])}
                for fn in (tool['function'] for tool in tools)]

    def _stream(self, event, **fields):
        if self.on_stream:
            try:
                self.on_stream(self.player.actor, dict(event=event, call=max(self.step, 1),
                                                      period=self.period, **fields))
            except Exception:
                pass  # A presentation issue must never abort live actions.

    def _flush_batch(self):
        if self.on_call and len(self.receipts) > self.delivered:
            self.on_call(self.step - 1, self.receipts)
            self.delivered = len(self.receipts)

    def _begin_response(self):
        if self.in_response:
            return
        self._flush_batch()
        self.in_response = True
        self.step += 1
        self.player.report_model('request', count=self.step, limit=self.limit)
        self._stream('begin')

    def _record_usage(self, event, stop, phase):
        stats = usage_stats(event, stop)
        self.seat._usage(stats)
        ctx.record_hit(self.player.actor, stats['hit'], stats['miss'])
        self.player.report_model('usage', **self.seat.request_usage(
            stats, period=self.period, phase=phase, step=self.step))

    def _event(self, event):
        if event['type'] == 'stream_event':
            self._begin_response()
            return
        if event['type'] == 'result':
            self._flush_batch()
            self.result = event
            return
        if event['type'] != 'assistant':
            return
        self._begin_response()
        self.in_response = False
        message = event.get('message') or {}
        # CodeBuddy 2.192 result.usage includes earlier turns on --resume.
        # Individual assistant messages report just the current model request.
        if message.get('usage'):
            self.reported = True
            self._record_usage(message, message.get('stop_reason'), 'opening' if self.step == 1 else 'followup')
        blocks = message.get('content') or []
        thinking = ''.join(b.get('thinking', '') for b in blocks if b.get('type') == 'thinking')
        body = ''.join(b.get('text', '') for b in blocks if b.get('type') == 'text')
        self.seat._remember_thought(self.period, '行动', thinking)
        for key, text in [('llm.thinking', thinking), ('llm.speech', body)]:
            if text:
                self.player.report_model('text', text=self.seat.ui.text(key, actor=self.player.actor, text=text))
        self._stream('complete', thinking=thinking, body=body,
                     tokens=(message.get('usage') or {}).get('output_tokens'), estimated=False, seconds=None)

    def _run(self, executable, directory, address, server, prompt):
        cfg = self.seat.cfg
        bridge = {'command': sys.executable, 'args': [str(BRIDGE), '--live', address]}
        command, env = command_line(executable, directory, bridge, NAMES, cfg['model'],
                                    cfg.get('reasoning_effort'), self.system,
                                    sandbox=self.cfg['codebuddy_sandbox'], persist=True)
        ident = self._conversation or str(uuid4())
        command += ['--resume' if self._conversation else '--session-id', ident,
                    '--include-partial-messages', '--max-turns', str(self.limit),
                    '--context-window', str(self.window)]
        server.timeout = 0
        self._begin_response()
        _, timing = _run_streaming(
            command, cwd=directory, env=env, payload=prompt.encode(),
            ttft_timeout=float(cfg.get('api_ttft_timeout', cfg.get('api_timeout', 600))),
            chunk_timeout=float(cfg.get('api_chunk_timeout', cfg.get('api_timeout', 180))),
            turn_socket=server, on_event=self._event,
            on_delta=lambda kind, text: self._stream('delta', kind=kind, text=text))
        result = self.result or {}
        if result.get('session_id') != ident:
            raise EndpointError('CodeBuddy 未确认本席会话，已停止')
        self.seat._usage({key: timing[key] for key in ('first', 'wall', 'maxgap')})
        if not self.reported:
            # No reliable delta on resume. Mark as unknown rather than double billing.
            self._record_usage({} if self._conversation else result, result.get('subtype'), 'agent_turn')
        if result.get('subtype') != 'success' or result.get('is_error') or result.get('errors'):
            raise EndpointError('CodeBuddy 首辅调用失败：' + str(result.get('errors') or result.get('subtype'))[-240:])
        return {'conversation_id': ident}

    def run(self, board, tools, submit, emit):
        turn = (self.period, self.player.generation, self.key)
        self._begin_conversation(turn, allow_gap=True)
        try:
            mode = '续用会话' if self._conversation else '新会话'
            text = (f'CodeBuddy 首辅 · {mode} · CLI 管理历史 · 窗口 {self.window} · '
                    f'最多 {self.limit} 轮，模型仍可能计入上下文费用')
            observed = self.player.report_model('context', text=text, period=self.period, role='minister',
                                                model=self.cfg['model'], protocol='codebuddy')
            if emit and not observed:
                emit(text)
            prompt = f'第 {self.period} 回合，{self.seat.cfg["name"]}国首辅。\n{board}'
            result = self._exchange(self.cfg['agent_executable'], prompt, lambda: tools, submit)
            ident, checkpoint = self._checkpoint(result, self.key)
            if not checkpoint:
                raise EndpointError('无法校验 CodeBuddy 首辅会话，已停止，未重复请求')
            saved = dict(conversation_id=ident, checkpoint=checkpoint, period=self.period, generation=turn[1])
            validate_checkpoint(saved)
            return saved
        except BaseException:
            self._stream('failed')
            raise
        finally:
            # Release the private socket workspace. Verify the CLI file at every boundary,
            # even after a failed save, a ruler's term, or a load in the same process.
            self._reset_conversation()


def play_minister(seat, player, *, max_steps=None, emit=None, head=None,
                  on_call=None, on_result=None, on_stream=None):
    seat._prepare(player)
    seat.ui.rules(player.rules('all'))
    obs = player.observe()
    if not obs['can_act']:
        return []
    period = seat._observed_period = obs['period']
    tools = seat.ui.actions(seat._schemas(player))
    seat._allowed_actions = {t['function']['name'] for t in tools}
    events = player.events(seat.state.event_cursor)
    board, _ = seat._tail(obs, events, 0)
    limit = int(max_steps if max_steps is not None else seat.cfg.get('max_steps', 28))
    agent = MinisterAgent(seat, player, limit, on_stream, on_call)
    messages = seat._action_messages = [{'role': 'system', 'content': agent.system},
                                        {'role': 'user', 'content': board}]
    seat._audience_messages = []
    seat._dialogue(player, messages)
    receipts = agent.receipts
    finished = False

    def submit(action, arguments):
        nonlocal finished
        if finished or seat._yield_seat() or not player.action_state()['can_act']:
            raise TurnInputError('已结束或已交权，请停止调用')
        if not isinstance(action, str) or action not in seat._allowed_actions:
            raise TurnInputError('当前首辅未开放此动作')
        if not isinstance(arguments, dict):
            raise TurnInputError('arguments 须为对象')
        try:
            args = tool_arguments(arguments)
        except ValueError as exc:
            raise TurnInputError(str(exc)) from exc
        step = max(agent.step, 1)
        if hasattr(player, 'note_step'):
            player.note_step(step, limit)
        call = {'id': uuid4().hex, 'type': 'function',
                'function': {'name': action, 'arguments': json.dumps(args, ensure_ascii=False)}}
        assistant = {'role': 'assistant', 'content': '', 'tool_calls': [call]}
        messages.append(assistant)
        seat._dialogue(player, [assistant])
        try:
            if action == 'court':
                seat._meeting_actions = messages[2:]
            receipt = seat._submit(player, action, args)
        finally:
            seat._meeting_actions = []
        private = receipt.pop('_private_dialogue', None)
        public = seat.ui.receipt(receipt, args)
        content = public + ('\n' + (private if isinstance(private, str) else json.dumps(private, ensure_ascii=False))
                            if private is not None else '')
        reply = {'role': 'tool', 'tool_call_id': call['id'], 'content': content}
        seat._dialogue(player, [{**reply, 'content': public}])
        messages.append(reply)
        receipts.append(receipt)
        memory.record(seat.state.history, period, memory.action_text(assistant, [call], [receipt], [content]))
        seat._receipt(player, action, call['function']['arguments'], receipt)
        if on_result:
            on_result(action, call['function']['arguments'], receipt)
        summary = seat._completion_summary(action, receipt)
        if summary is not None:
            finished = True
            seat.state.summaries.append({'turn': period, 'text': summary})
            agent._stream('summary', text=summary)
        seat._after_batch(player, messages, emit)
        return {'ok': receipt['ok'], 'message': content, 'control_returned': seat._yield_seat()}

    saved = agent.run(board, tools, submit, head or emit)
    if not finished and not seat._yield_seat() and player.action_state()['can_act']:
        raise EndpointError('CodeBuddy 未成功结束回合或交权，已停止，未重复请求')
    seat.state.codebuddy = saved
    seat.state.event_cursor = events['cursor']
    seat.state.summaries = seat.state.summaries[-240:]
    return receipts
