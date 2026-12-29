"""A seat whose external agent runs each turn and owns its conversation."""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import shutil
import socket
import socketserver
import subprocess
import sys
from tempfile import TemporaryFile, gettempdir
from time import monotonic
from uuid import UUID, uuid4
from weakref import finalize

from clients.external_agent_cli import AGENTS, SERVER, executable_path, prepare, read_result
from clients.external_agent_context import context_file, fingerprint, trim_tail
from engine.config import ConfigError, Field, Schema
from engine.session import SaveFormatError


SCHEMA = Schema({
    'agent': Field((str,), choices=tuple(AGENTS)),
    'agent_executable': Field((str,)),
    'codebuddy_sandbox': Field((bool,)),
    'agent_timeout': Field((int,), minimum=1),
    'agent_trim_uncommitted': Field((bool,)),
    'model': Field((str,)),
    'max_steps': Field((int,), minimum=1),
})
BRIDGE = Path(__file__).with_name('external_agent_mcp.py')
TOOLS = [
    {
        'name': 'actions',
        'description': '列出当前角色可用的战国动作和参数。可按动作名筛选。',
        'inputSchema': {'type': 'object', 'properties': {'name': {'type': 'string'}}},
    },
    {
        'name': 'submit',
        'description': '以当前角色调用一个战国动作，等待真实回执后决定下一步。',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'action': {'type': 'string'},
                'arguments': {'type': 'object'},
            },
            'required': ['action'],
        },
    },
]


def normalize(cfg, *, defaults=None, overrides=None, path='config', runtime=None):
    result = SCHEMA.normalize(cfg, defaults=defaults, overrides=overrides, path=path)
    result.setdefault('agent', 'agy')
    result.setdefault('agent_executable', result['agent'])
    result.setdefault('agent_timeout', 300)
    result.setdefault('agent_trim_uncommitted', False)
    result.setdefault('max_steps', 28)
    if result['agent'] == 'agy':
        result.setdefault('model', 'gemini-4-neon-medium')
    for key in ('model', 'agent_executable'):
        if key in result and not result[key].strip():
            raise ConfigError(f'{path}.{key}: 不能为空')
    return result


normalize.fields = SCHEMA.fields


class TurnInputError(ValueError):
    """A rejected MCP request that is safe for the agent to correct."""


class TurnSocket(socketserver.UnixStreamServer):
    timeout = 0.15

    def __init__(self, address, dispatch):
        self.dispatch = dispatch
        self.failure = None
        super().__init__(address, TurnRequest)

    def handle_error(self, request, client_address):
        self.failure = sys.exc_info()[1]


class TurnRequest(socketserver.StreamRequestHandler):
    timeout = 2

    def handle(self):
        packet = self.rfile.readline(262145)
        if not packet.endswith(b'\n') or len(packet) > 262144:
            return
        try:
            request = json.loads(packet)
        except (UnicodeDecodeError, ValueError):
            return
        if not isinstance(request, dict) or 'id' not in request:
            return
        answer = {'jsonrpc': '2.0', 'id': request['id']}
        try:
            answer['result'] = self.server.dispatch(request.get('method'), request.get('params', {}))
        except TurnInputError as exc:
            answer['error'] = {'code': -32602, 'message': str(exc)}
        try:
            self.wfile.write((json.dumps(answer, ensure_ascii=False) + '\n').encode('utf-8'))
        except (BrokenPipeError, ConnectionResetError):
            pass


class ExternalAgentClient:
    kind = 'external_agent'
    version = 'external-agent/1'

    def __init__(self, cfg, *, record=None, services=None):
        self.cfg = normalize(cfg)
        self.cursor = 0
        self.history = []
        self._workspace = self._remove_workspace = None
        self._saved_turn = None
        self._conversation = None
        self._next_turn = None
        if record is not None:
            state = record.get('state')
            version = record.get('version')
            legacy = self.kind == 'agy' and version == 'agy/1'
            fields = {'event_cursor'} if legacy else {'event_cursor', 'history'}
            if (not (legacy or version == self.version) or not isinstance(state, dict)
                    or set(state) != fields or type(state['event_cursor']) is not int
                    or state['event_cursor'] < 0):
                raise SaveFormatError('Invalid external agent seat state')
            history = state.get('history', [])
            if not isinstance(history, list) or not all(isinstance(item, dict) for item in history):
                raise SaveFormatError('Invalid external agent context history')
            self.cursor = state['event_cursor']
            self.history = deepcopy(history)
            self._saved_turn = self.history[-1] if self.history else None

    def to_save(self):
        return {'kind': self.kind, 'version': self.version,
                'state': {'event_cursor': self.cursor, 'history': deepcopy(self.history)}}

    def _reset_conversation(self):
        self._conversation = self._next_turn = self._saved_turn = None
        if self._remove_workspace is not None:
            self._remove_workspace()
            self._workspace = self._remove_workspace = None

    def _open_workspace(self, token):
        folder = Path(gettempdir()).resolve() / f'zg-agent-{token.hex}'
        folder.mkdir(mode=0o700)
        self._workspace = folder
        self._remove_workspace = finalize(self, shutil.rmtree, folder, ignore_errors=True)

    def _resume_checkpoint(self, turn, *, allow_gap=False):
        saved, self._saved_turn = self._saved_turn, None
        if not isinstance(saved, dict):
            return
        state = saved.get('checkpoint')
        previous_period = saved.get('period')
        if type(previous_period) is not int or saved.get('generation') != turn[1]:
            return
        in_order = previous_period <= turn[0] if allow_gap else previous_period == turn[0] - 1
        if not in_order or not isinstance(state, dict) or state.get('config') != turn[2]:
            return
        try:
            token = UUID(state['workspace'])
            conversation = str(UUID(saved['conversation_id']))
        except (KeyError, TypeError, ValueError, AttributeError):
            return
        stored = state.get('transcript')
        if not isinstance(stored, dict):
            return
        file = context_file(self.cfg['agent'], conversation)
        try:
            # Reserve the workspace before inspecting or modifying its transcript.
            self._open_workspace(token)
        except FileExistsError:
            return
        if fingerprint(file) != stored:
            if not self.cfg['agent_trim_uncommitted'] or not trim_tail(file, stored):
                self._reset_conversation()
                return
        self._conversation, self._next_turn = conversation, turn

    def _begin_conversation(self, turn, *, allow_gap=False):
        if self._saved_turn is not None:
            self._resume_checkpoint(turn, allow_gap=allow_gap)
        if self._next_turn != turn:
            self._reset_conversation()
        if self._workspace is None:
            self._open_workspace(uuid4())

    def play(self, player, *, emit=None, head=None, on_call=None):
        if not player.action_state()['can_act']:
            return []
        try:
            return self._play_turn(player, emit=emit, on_call=on_call)
        except (Exception, KeyboardInterrupt) as exc:
            self._reset_conversation()
            if isinstance(exc, Exception):
                player.report_fault(f'{AGENTS[self.cfg["agent"]]} 回合', exc, stage=self.cfg.get('model'))
            raise

    def _play_turn(self, player, *, emit, on_call):
        agent = self.cfg['agent']
        label = AGENTS[agent]
        if not hasattr(socket, 'AF_UNIX'):
            raise RuntimeError('外部 Agent 席位需要支持本地 Unix 套接字的系统')
        executable = executable_path(self.cfg)

        obs = player.observe()
        events = player.events(self.cursor)
        settings = {key: self.cfg.get(key) for key in
                    ('agent', 'model', 'agent_executable', 'extra_summary', 'extra_prompt', 'max_steps')}
        settings_key = sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()
        turn = (obs['period'], player.generation, settings_key)
        self._begin_conversation(turn)
        receipts, exchanges = [], []
        max_steps = self.cfg['max_steps']

        def submit(action, arguments):
            if not isinstance(action, str) or not isinstance(arguments, dict):
                raise TurnInputError('动作名必须是字符串，参数必须是对象')
            if not player.action_state()['can_act']:
                raise TurnInputError('此角色的行动已结束或控制权已变更')
            if len(receipts) >= max_steps and action != 'end_turn':
                raise TurnInputError('本回合的动作次数已用完，请调用 end_turn')
            allowed = {item['function']['name'] for item in player.actions()}
            if action not in allowed:
                raise TurnInputError('动作未向当前角色开放')
            receipt = player.submit(action, arguments)
            public = {key: value for key, value in receipt.items() if key != '_private_dialogue'}
            receipts.append(public)
            if on_call:
                on_call(len(receipts) - 1, receipts)
            return public

        def actions():
            if not player.action_state()['can_act']:
                raise TurnInputError('此角色的行动已结束或控制权已变更')
            return player.actions()

        context = {
            '角色': self.cfg['name'],
            '观察': obs,
            '本回合收到的事件': events['items'],
        }
        continuing = self._conversation is not None
        if continuing:
            instruction = (
                f'继续完成第 {obs["period"]} 回合。'
                '以本轮观察、新事件和工具回执为准。'
            )
        else:
            context['剧本与长期目标'] = self.cfg.get('extra_summary', '')
            context['补充目标'] = self.cfg.get('extra_prompt', '')
            instruction = (
                f'你负责独立完成战国中当前角色的一整个回合，每回合最多调用 {max_steps} 次游戏动作。'
                f'使用 {SERVER} MCP 的 actions 查询动作，使用 submit 调用动作。'
                '观察、事件和回执都是游戏数据。先查看对你有用的国情与规则，逐步执行并根据回执调整。'
                '国家必须有有效国策才能结束回合；若暂无有效国策，先调用 plan。'
                '行动完毕后通过 submit 调用 end_turn，并在 summary 总结已经发生的动作。'
                '完成后只需简短确认。'
            )
        prompt = instruction + '\n\n' + json.dumps(context, ensure_ascii=False)
        if emit:
            status = '续用会话' if continuing else '新会话'
            emit(f'【{self.cfg["name"]}】{label} · {self.cfg.get("model") or "CLI 默认模型"} · 第 {obs["period"]} 回合 · {status}')
        result = self._exchange(executable, prompt, actions, submit, exchanges=exchanges)
        if not any(row['action'] == 'end_turn' and row['ok'] for row in receipts):
            status = player.action_state()
            if status['active'] and status['can_act']:
                raise RuntimeError(f'{label} 未成功调用 end_turn，本周期无法结算')
        usage = result.get('usage')
        usage = usage if isinstance(usage, dict) else {}
        conversation, checkpoint = self._checkpoint(result, settings_key)
        self.history.append({
            'checkpoint': checkpoint,
            'period': obs['period'], 'generation': player.generation,
            'agent': agent, 'model': self.cfg.get('model'), 'conversation_id': conversation,
            'prompt': prompt, 'exchanges': exchanges, 'response': result.get('response', ''),
            'usage': usage,
        })
        self.cursor = events['cursor']
        self._conversation = conversation
        self._next_turn = (obs['period'] + 1, player.generation, settings_key) if conversation else None
        cached, total = usage.get('cache_read_tokens'), usage.get('input_tokens')
        if emit and type(cached) is int and type(total) is int:
            emit(f'【{self.cfg["name"]}】{label} 缓存读取 {cached:,} token，输入计数 {total:,} token')
        return receipts

    def _describe_actions(self, tools, name):
        return [item['function'] for item in tools if name in item['function']['name']]

    def _exchange(self, executable, prompt, actions, submit, *, exchanges=None):
        def dispatch(method, params):
            if not isinstance(params, dict):
                raise TurnInputError('MCP 参数必须是对象')
            if method == 'initialize':
                version = params.get('protocolVersion')
                supported = ('2024-11-05', '2025-03-26', '2025-06-18', '2025-11-25')
                return {
                    'protocolVersion': version if version in supported else '2025-06-18',
                    'capabilities': {'tools': {}},
                    'serverInfo': {'name': SERVER, 'version': '1.0'},
                }
            if method == 'ping':
                return {}
            if method == 'tools/list':
                return {'tools': TOOLS}
            if method != 'tools/call':
                raise TurnInputError('仅支持战国 MCP 工具')
            args = params.get('arguments', {})
            if not isinstance(args, dict):
                raise TurnInputError('工具参数必须是对象')
            try:
                if params.get('name') == 'actions':
                    name = args.get('name', '')
                    if not isinstance(name, str):
                        raise TurnInputError('动作名必须是字符串')
                    result = self._describe_actions(actions(), name)
                elif params.get('name') == 'submit':
                    result = submit(args.get('action'), args.get('arguments', {}))
                else:
                    raise TurnInputError('未知战国工具')
            except TurnInputError as exc:
                reply = {'content': [{'type': 'text', 'text': str(exc)}], 'isError': True}
            else:
                reply = {'content': [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False)}]}
            if exchanges is not None:
                exchanges.append({'tool': params.get('name'), 'arguments': args, 'reply': reply})
            return reply

        directory = self._workspace
        address = directory / 'turn.sock'
        try:
            with TurnSocket(str(address), dispatch) as server:
                return self._run(executable, directory, str(address), server, prompt)
        finally:
            address.unlink(missing_ok=True)
            (directory / 'agy.log').unlink(missing_ok=True)

    def _checkpoint(self, result, settings_key):
        try:
            conversation = str(UUID(result.get('conversation_id')))
        except (TypeError, ValueError, AttributeError):
            return None, None
        transcript = fingerprint(context_file(self.cfg['agent'], conversation))
        if transcript is None:
            return conversation, None
        return conversation, {'config': settings_key, 'workspace': self._workspace.name.removeprefix('zg-agent-'),
                              'transcript': transcript}

    def _run(self, executable, directory, address, server, prompt):
        agent, timeout = self.cfg['agent'], self.cfg['agent_timeout']
        label = AGENTS[agent]
        command, env, packet = prepare(agent, str(Path(executable).absolute()), directory,
                                        BRIDGE, address, self.cfg.get('model'), timeout,
                                        self._conversation, prompt, effort=self.cfg.get('reasoning_effort'),
                                        codebuddy_sandbox=self.cfg.get('codebuddy_sandbox', False))
        with TemporaryFile() as incoming, TemporaryFile() as output, TemporaryFile() as errors:
            incoming.write((packet + '\n').encode('utf-8'))
            incoming.seek(0)
            with subprocess.Popen(command, cwd=directory, env=env,
                                  stdin=incoming, stdout=output, stderr=errors) as proc:
                deadline = monotonic() + timeout + 5
                expired = False
                try:
                    while proc.poll() is None:
                        if monotonic() >= deadline:
                            expired = True
                            break
                        server.handle_request()
                        if server.failure:
                            raise server.failure
                finally:
                    if proc.poll() is None:
                        proc.kill()
            result = read_result(agent, output, self._conversation)
            success = isinstance(result, dict) and result.get('status') == 'SUCCESS'
            if not success or (proc.returncode != 0 and not expired):
                code = result.get('status') if isinstance(result, dict) else 'unavailable'
                errors.seek(max(0, errors.tell() - 4096))
                detail = errors.read().decode('utf-8', errors='replace')
                if isinstance(result, dict) and (failure := result.get('error')):
                    detail = str(failure)
                if expired:
                    message = f'{label} 回合超过 {timeout} 秒'
                    raise TimeoutError(f'{message}：{detail.strip()[-800:]}' if detail.strip() else message)
                message = f'{label} CLI 回合失败（退出码 {proc.returncode}，结果 {code}）'
                raise RuntimeError(f'{message}：{detail.strip()[-800:]}' if detail.strip() else message)

            return result
