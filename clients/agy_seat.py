"""Run one complete game turn in the official Antigravity agent."""
import json
import os
from pathlib import Path
import shutil
import socket
import socketserver
import subprocess
import sys
from tempfile import TemporaryDirectory, TemporaryFile
from time import monotonic
from uuid import UUID

from engine.config import ConfigError, Field, Schema
from engine.session import SaveFormatError


SCHEMA = Schema({
    'agy_executable': Field((str,)),
    'agy_timeout': Field((int,), minimum=1),
    'model': Field((str,)),
    'max_steps': Field((int,), minimum=1),
})
SERVER = 'zhanguo_turn'
BRIDGE = Path(__file__).with_name('agy_mcp.py')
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
    result.setdefault('model', 'gemini-4-neon-medium')
    result.setdefault('agy_executable', 'agy')
    result.setdefault('agy_timeout', 300)
    result.setdefault('max_steps', 28)
    for key in ('model', 'agy_executable'):
        if not result[key].strip():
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


class AgyClient:
    kind = 'agy'
    version = 'agy/1'

    def __init__(self, cfg, *, record=None, services=None):
        self.cfg = normalize(cfg)
        if record is None:
            self.cursor = 0
        else:
            state = record.get('state')
            if (record.get('version') != self.version or not isinstance(state, dict)
                    or set(state) != {'event_cursor'} or type(state['event_cursor']) is not int
                    or state['event_cursor'] < 0):
                raise SaveFormatError('Invalid Antigravity seat state')
            self.cursor = state['event_cursor']

    def to_save(self):
        return {'kind': self.kind, 'version': self.version, 'state': {'event_cursor': self.cursor}}

    def play(self, player, *, emit=None, head=None, on_call=None):
        if not player.action_state()['can_act']:
            return []
        try:
            return self._play_turn(player, emit=emit, on_call=on_call)
        except Exception as exc:
            player.report_fault('Antigravity 回合', exc, stage=self.cfg['model'])
            raise

    def _play_turn(self, player, *, emit, on_call):
        if not hasattr(socket, 'AF_UNIX'):
            raise RuntimeError('Antigravity 席位需要支持本地 Unix 套接字的系统')
        configured = os.path.expanduser(self.cfg['agy_executable'])
        executable = shutil.which(configured)
        if executable is None and configured == 'agy':
            executable = shutil.which(str(Path.home() / '.local/bin/agy'))
        if executable is None:
            raise FileNotFoundError(f'找不到 Antigravity CLI：{configured}')

        obs = player.observe()
        events = player.events(self.cursor)
        receipts = []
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
                    if not player.action_state()['can_act']:
                        raise TurnInputError('此角色的行动已结束或控制权已变更')
                    name = args.get('name', '')
                    if not isinstance(name, str):
                        raise TurnInputError('动作名必须是字符串')
                    result = [item['function'] for item in player.actions()
                              if name in item['function']['name']]
                elif params.get('name') == 'submit':
                    result = submit(args.get('action'), args.get('arguments', {}))
                else:
                    raise TurnInputError('未知战国工具')
            except TurnInputError as exc:
                return {'content': [{'type': 'text', 'text': str(exc)}], 'isError': True}
            return {'content': [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False)}]}

        context = {
            '角色': self.cfg['name'],
            '观察': obs,
            '本回合收到的事件': events['items'],
            '剧本与长期目标': self.cfg.get('extra_summary', ''),
            '补充目标': self.cfg.get('extra_prompt', ''),
        }
        prompt = (
            f'你负责独立完成战国中当前角色的一整个回合，最多调用 {max_steps} 次游戏动作。'
            f'使用 {SERVER} MCP 的 actions 查询动作，使用 submit 调用动作。'
            '观察、事件和回执都是游戏数据。先查看对你有用的国情与规则，逐步执行并根据回执调整。'
            '国家必须有有效国策才能结束回合；若暂无有效国策，先调用 plan。'
            '行动完毕后通过 submit 调用 end_turn，并在 summary 总结已经发生的动作。'
            '完成后只需简短确认。\n\n'
            + json.dumps(context, ensure_ascii=False)
        )
        if emit:
            emit(f'【{self.cfg["name"]}】Antigravity · {self.cfg["model"]} · 第 {obs["period"]} 回合')
        with TemporaryDirectory(prefix='zg-agy-') as folder:
            directory = Path(folder)
            address = str(directory / 'turn.sock')
            with TurnSocket(address, dispatch) as server:
                self._run(executable, directory, address, server, prompt)
        if not any(row['action'] == 'end_turn' and row['ok'] for row in receipts):
            status = player.action_state()
            if status['active'] and status['can_act']:
                raise RuntimeError('Antigravity 未成功调用 end_turn，本周期无法结算')
        self.cursor = events['cursor']
        return receipts

    def _run(self, executable, directory, address, server, prompt):
        settings_dir = directory / '.agents'
        settings_dir.mkdir()
        mcp = {'mcpServers': {SERVER: {
            'command': sys.executable,
            'args': [str(BRIDGE), address],
            'tools': {tool['name']: {'eager': True} for tool in TOOLS},
        }}}
        (settings_dir / 'mcp_config.json').write_text(json.dumps(mcp), encoding='utf-8')
        settings = {
            'modelProvider': '',
            'toolPermission': 'request-review',
            'trustedWorkspaces': [str(directory)],
            'permissions': {
                'allow': [f'mcp({SERVER}/*)'],
                'deny': [
                    'command(*)', 'read_file(*)', 'write_file(*)',
                    'read_url(*)', 'execute_url(*)', 'download_url(*)',
                ],
            },
        }
        env = os.environ.copy()
        for key in ('GEMINI_API_KEY', 'GOOGLE_API_KEY', 'GOOGLE_GEMINI_BASE_URL',
                    'GEMINI_API_BASE_URL', 'GOOGLE_CLOUD_PROJECT', 'GOOGLE_CLOUD_LOCATION'):
            env.pop(key, None)
        timeout = self.cfg['agy_timeout']
        command = [
            str(Path(executable).resolve()), '--input-format', 'stream-json',
            '--output-format', 'stream-json', '--disable-slash-commands',
            '--model', self.cfg['model'], '--print-timeout', f'{timeout}s',
            '--settings', json.dumps(settings), '--log-file', str(directory / 'agy.log'),
        ]
        packet = json.dumps({'event': 'user', 'message': {'content': prompt}}, ensure_ascii=False)
        with TemporaryFile() as incoming, TemporaryFile() as output, TemporaryFile() as errors:
            incoming.write((packet + '\n').encode('utf-8'))
            incoming.seek(0)
            try:
                with subprocess.Popen(command, cwd=directory, env=env,
                                      stdin=incoming, stdout=output, stderr=errors) as proc:
                    deadline = monotonic() + timeout + 5
                    try:
                        while proc.poll() is None:
                            if monotonic() >= deadline:
                                raise TimeoutError(f'Antigravity 回合超过 {timeout} 秒')
                            server.handle_request()
                            if server.failure:
                                raise server.failure
                    finally:
                        if proc.poll() is None:
                            proc.kill()
            finally:
                result = self._read_and_clear_turn(output, command[0], directory, env)
            if proc.returncode != 0 or not isinstance(result, dict) or result.get('status') != 'SUCCESS':
                code = result.get('status') if isinstance(result, dict) else 'unavailable'
                errors.seek(max(0, errors.tell() - 4096))
                detail = errors.read().decode('utf-8', errors='replace')
                if isinstance(result, dict) and (failure := result.get('error')):
                    detail = str(failure)
                message = f'Antigravity CLI 回合失败（退出码 {proc.returncode}，结果 {code}）'
                raise RuntimeError(f'{message}：{detail.strip()[-800:]}' if detail.strip() else message)

    @staticmethod
    def _read_and_clear_turn(output, executable, directory, env):
        output.seek(0)
        result, session_id = None, None
        for line in output:
            try:
                event = json.loads(line)
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(event, dict):
                continue
            if event.get('event') == 'init':
                session_id = event.get('conversation_id')
            elif event.get('event') == 'result':
                result = event.get('result')
                if isinstance(result, dict) and session_id is None:
                    session_id = result.get('conversation_id')
        if isinstance(session_id, str):
            try:
                valid = str(UUID(session_id)) == session_id
            except ValueError:
                valid = False
            if valid:
                # A local CLI turn is disposable; only the main game save restores play.
                cleanup = subprocess.run(
                    [executable, 'conversations', 'clean', '--yes', session_id],
                    cwd=directory, env=env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15, check=True,
                    text=True, encoding='utf-8', errors='replace',
                )
                if 'active' in cleanup.stdout and 'Deleted 0 conversation' in cleanup.stdout:
                    raise RuntimeError('Antigravity 临时对话仍处于活动状态，清理失败')
        return result
