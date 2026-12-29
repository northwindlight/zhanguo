"""CodeBuddy CLI transport. Ministers use codebuddy_turn for live game actions."""
import json
import os
from pathlib import Path
from queue import Empty, Queue
from shutil import copyfile, which
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
from time import monotonic
from uuid import uuid4

from clients.external_agent_cli import SERVER, executable_path
from clients.provider import EndpointError, _retry_stream, _stream_notify


PREFIX = f'mcp__{SERVER}__'
LIMIT = 'Max turns (1) exceeded'


def sandbox_command(executable, directory, server, env, *, persist):
    """Linux npm CLI, isolated home and /tmp. Never bind the repository or saves."""
    node, bwrap = which('node'), which('bwrap')
    cli = Path(executable).resolve()
    if not node or not bwrap or cli.parts[-3:] != ('codebuddy-code', 'bin', 'codebuddy'):
        raise EndpointError('CodeBuddy 文件隔离需要 Linux、bubblewrap、Node.js 和 npm 版 codebuddy',
                            status_code=400)
    # The MCP bridge only needs the standard library. Do not mount the host venv.
    bridge = directory / 'turn.py'
    copyfile(server['args'][0], bridge)
    server.update(command='/usr/bin/python3', args=['-I', '-S', str(bridge), *server['args'][1:]])
    home = Path.home()
    cmd = [bwrap, '--die-with-parent', '--unshare-pid', '--new-session',
           '--ro-bind', '/usr', '/usr', '--symlink', 'usr/bin', '/bin', '--symlink', 'usr/lib', '/lib',
           '--dev', '/dev', '--proc', '/proc', '--tmpfs', '/tmp', '--dir', str(home / '.codebuddy'),
           '--ro-bind', str(cli.parent.parent), '/opt/codebuddy',
           '--ro-bind', str(Path(node).resolve()), '/runtime/node',
           '--bind', str(directory), str(directory), '--chdir', str(directory)]
    for path in ('/etc/resolv.conf', '/etc/hosts', '/etc/ssl/certs', '/etc/nsswitch.conf',
                 '/etc/localtime', '/etc/machine-id', '/etc/ld.so.cache',
                 home / '.local/share/CodeBuddyExtension/Data/Public/auth',
                 home / '.local/share/CodeBuddyExtension/Data/Public/security',
                 home / '.codebuddy/local_storage',
                 home / '.codebuddy/device-id', home / '.codebuddy/device-id.machine'):
        path = Path(path)
        if path.is_relative_to(home) and path.resolve() != path:
            raise EndpointError('CodeBuddy 文件隔离不挂载重定向的用户目录', status_code=400)
        if path.exists():
            cmd += ['--ro-bind', str(path), str(path)]
    if persist:
        project = home / '.codebuddy/projects' / str(directory).strip('/').replace('/', '-')
        if project.resolve() != project:
            raise EndpointError('CodeBuddy 会话目录不能为符号链接', status_code=400)
        project.mkdir(parents=True, exist_ok=True, mode=0o700)
        cmd += ['--bind', str(project), str(project)]
    keep = {'LANG', 'LC_ALL', 'TZ', 'HOME', 'USER', 'CODEBUDDY_API_KEY', 'CODEBUDDY_BASE_URL',
            'CODEBUDDY_CODE_API_KEY', 'CODEBUDDY_INTERNET_ENVIRONMENT', 'ENABLE_TOOL_SEARCH',
            'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'http_proxy', 'https_proxy', 'no_proxy'}
    for key in list(env):
        if key not in keep and not key.startswith(('CODEBUDDY_DISABLE_', 'CODEBUDDY_MEMORY_', 'CODEBUDDY_DEFER_')):
            del env[key]
    env['PATH'] = '/runtime:/usr/bin:/bin'
    return [*cmd, '--', '/runtime/node', '/opt/codebuddy/bin/codebuddy']


def command_line(executable, directory, server, names, model, effort, system, *, sandbox=False, persist=True):
    # Keep user authentication, but no IDE, long-term memory or deferred tool discovery.
    env = dict(os.environ, CODEBUDDY_DISABLE_AUTO_MEMORY='1', CODEBUDDY_MEMORY_ENABLED='0',
               CODEBUDDY_DISABLE_PARENT_MEMORY='1', CODEBUDDY_DISABLE_GIT_PROMPT_CONTEXT='1',
               CODEBUDDY_MEMORY_EXTRACTION_DISABLED='1', CODEBUDDY_MEMORY_RELEVANCE_DISABLED='1',
               CODEBUDDY_DISABLE_SYSTEM_REMINDER_MD='1',
               CODEBUDDY_DEFER_TOOL_LOADING='false', ENABLE_TOOL_SEARCH='false')
    launcher = (sandbox_command(executable, directory, server, env, persist=persist)
                if sandbox else [executable])
    config = directory / 'mcp.json'
    config.write_text(json.dumps({'mcpServers': {SERVER: server} if names else {}}), encoding='utf-8')
    prompt = directory / 'system.txt'
    prompt.write_text(system, encoding='utf-8')
    command = [
        *launcher, '--print', '--output-format', 'stream-json', '--verbose',
        '--strict-mcp-config', '--mcp-config', str(config), '--setting-sources', '',
        '--settings', '{"disableAllHooks":true}', '--permission-mode', 'dontAsk',
        '--tools', '', '--system-prompt-file', str(prompt),
    ]
    if names:
        command += ['--allowedTools', ','.join(PREFIX + name for name in names)]
    command += ['--disallowedTools', 'Read,Write,Edit,Bash,PowerShell,Glob,Grep,Agent,NotebookEdit,LSP,REPL']
    if model:
        command += ['--model', model]
    if effort:
        command += ['--effort', effort]
    return command, env


def _unwrap_input(raw, properties):
    if (not isinstance(raw, dict) or list(raw) != ['arguments']
            or properties is None or 'arguments' in properties):
        return raw
    inner = raw['arguments']
    if isinstance(inner, str):
        try:
            inner = json.loads(inner)
        except ValueError:
            return raw
    return inner if isinstance(inner, dict) else raw


def _check_login(event):
    if event.get('type') == 'result' and (event.get('is_error') or event.get('errors')):
        detail = str(event.get('errors')) + str(event.get('result'))
        if '额度已用尽' in detail or 'insufficient_quota' in detail.lower():
            raise EndpointError('CodeBuddy 额度已用尽，停止调用', status_code=402)
        if 'authentication required' in detail.lower():
            raise EndpointError('CodeBuddy 需要登录', status_code=401)


def parse_reply(output, names, schemas=None):
    declared = ({item['name']: set((item.get('inputSchema') or {}).get('properties') or ())
                 for item in schemas} if schemas is not None else {})
    calls, acknowledged, speech, thinking = [], set(), [], []
    result = None
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get('type')
        if kind == 'result':
            _check_login(event)
            result = event
            continue
        if kind not in ('assistant', 'user'):
            continue
        for block in (event.get('message') or {}).get('content') or []:
            if not isinstance(block, dict):
                continue
            if kind == 'user':
                if block.get('type') == 'tool_result':
                    ident = block.get('tool_use_id')
                    if not isinstance(ident, str) or not ident or ident in acknowledged or block.get('is_error'):
                        raise EndpointError('CodeBuddy MCP 动作批次未完整确认')
                    acknowledged.add(ident)
            elif block.get('type') == 'tool_use':
                name = block.get('name', '')
                if not isinstance(name, str) or not name.startswith(PREFIX) or name[len(PREFIX):] not in names:
                    raise EndpointError('CodeBuddy 请求了当前角色未开放的 MCP 工具', status_code=400)
                short = name[len(PREFIX):]
                payload = _unwrap_input(block.get('input'), declared.get(short))
                calls.append({'id': block.get('id'), 'type': 'function', 'function': {
                    'name': short,
                    'arguments': json.dumps(payload, ensure_ascii=False)}})
            elif block.get('type') == 'thinking' and isinstance(block.get('thinking'), str):
                thinking.append(block['thinking'])
            elif block.get('type') == 'text' and block.get('text') != LIMIT:
                speech.append(block['text'])
    if not result:
        raise EndpointError('CodeBuddy 未返回最终状态')
    # CLI 2.192 reports the requested one-turn stop as an error after MCP replies.
    # Only accept this exact stop, and only after every staged call was acknowledged.
    ids = [c['id'] for c in calls]
    if (not all(isinstance(i, str) and i for i in ids)
            or len(ids) != len(acknowledged) or set(ids) != acknowledged):
        raise EndpointError('CodeBuddy MCP 动作批次未完整确认')
    stopped = calls and result.get('errors') == [LIMIT] and result.get('subtype') == 'error_during_execution'
    if not stopped and (result.get('is_error') or result.get('errors') or result.get('subtype') != 'success'):
        errors = str(result.get('errors') or result.get('subtype'))
        raise EndpointError('CodeBuddy 调用失败：' + errors[-400:])
    stats = usage_stats(result, 'tool_calls' if calls else 'stop')
    # CLI-generated ids may recur across independent processes.
    for call in calls:
        call['id'] = 'cb_' + uuid4().hex
    msg = {'content': ''.join(speech) or result.get('result') or '', 'tool_calls': calls}
    if thinking:
        msg['reasoning_content'] = ''.join(thinking)
    return msg, stats


def usage_stats(event, stop):
    usage = event.get('usage') or {}
    hit = usage.get('cache_read_input_tokens') or 0
    return {'hit': hit, 'miss': max(0, (usage.get('input_tokens') or 0) - hit),
            'out_tokens': usage.get('output_tokens') or 0, 'usage_reported': bool(usage),
            'stop_reason': stop}


def _terminate_proc(proc):
    if os.name != 'nt':
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            proc.kill()
    elif proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _run_streaming(command, *, cwd, env, payload, ttft_timeout, chunk_timeout, on_delta=None,
                   turn_socket=None, on_event=None):
    started = monotonic()
    proc = subprocess.Popen(
        command, cwd=cwd, env=env,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        start_new_session=(os.name != 'nt'),
    )
    events = Queue()

    def feed_stdin():
        try:
            with proc.stdin:
                proc.stdin.write(payload)
        except OSError:
            pass  # CLI exited before reading the entire request.

    def read_stdout():
        try:
            with proc.stdout:
                for raw in proc.stdout:
                    events.put(raw)
        finally:
            events.put(None)

    threads = [threading.Thread(target=target, daemon=True) for target in (feed_stdin, read_stdout)]
    for thread in threads:
        thread.start()

    kept_lines = []
    first_at = None
    last_at = started
    max_gap = 0.0
    streamed_thinking = False
    streamed_body = False
    try:
        while True:
            # CLI diagnostics and heartbeats must not extend either deadline.
            timeout = ttft_timeout if first_at is None else chunk_timeout
            remaining = last_at + timeout - monotonic()
            try:
                if remaining <= 0:
                    raise Empty
                raw = events.get(timeout=min(remaining, .04) if turn_socket else remaining)
            except Empty as exc:
                if turn_socket and remaining > 0:
                    # Execute on the owning game thread, including nested royal consultations.
                    # Waiting for a king or a private audience is not CLI silence.
                    before = monotonic()
                    turn_socket.handle_request()
                    if turn_socket.failure:
                        raise turn_socket.failure
                    last_at += monotonic() - before
                    continue
                phase = (f'首包超过 {timeout:g}s 未响应' if first_at is None
                         else f'流内超过 {timeout:g}s 无输出')
                raise TimeoutError(f'CodeBuddy MCP 等待模型回复超时（{phase}）') from exc
            if raw is None:
                break
            line = raw.decode('utf-8', 'replace')
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get('type')
            if kind == 'stream_event':
                inner = event.get('event')
                if not isinstance(inner, dict) or inner.get('type') not in (
                    'content_block_start', 'content_block_delta', 'content_block_stop',
                    'message_start', 'message_delta', 'message_stop',
                ):
                    continue
                if on_event and inner.get('type') == 'message_start':
                    on_event(event)
                delta = inner.get('delta')
                if isinstance(delta, dict):
                    if delta.get('type') == 'thinking_delta' and delta.get('thinking'):
                        streamed_thinking = True
                        _stream_notify(on_delta, 'thinking', delta['thinking'])
                    elif delta.get('type') == 'text_delta' and delta.get('text'):
                        streamed_body = True
                        _stream_notify(on_delta, 'body', delta['text'])
            elif kind in ('assistant', 'user', 'result'):
                _check_login(event)
                if on_event:
                    on_event(event)
                else:
                    kept_lines.append(line)
            else:
                continue
            now = monotonic()
            if first_at is None:
                first_at = now - started
            else:
                max_gap = max(max_gap, now - last_at)
            last_at = now
        try:
            returncode = proc.wait(timeout=max(5.0, min(chunk_timeout, 30.0)))
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError('CodeBuddy MCP 进程收尾超时') from exc
    except BaseException:
        _terminate_proc(proc)
        raise
    finally:
        for thread in threads:
            thread.join(timeout=1)

    if returncode:
        # stderr can contain private request details. Never forward it into the journal.
        raise EndpointError(f'CodeBuddy CLI 退出码 {returncode}')
    return '\n'.join(kept_lines), {
        'wall': monotonic() - started,
        'first': first_at if first_at is not None else (monotonic() - started),
        'maxgap': max_gap,
        'streamed_thinking': streamed_thinking,
        'streamed_body': streamed_body,
    }


class CodeBuddy:
    def __init__(self, cfg):
        self.executable = str(Path(executable_path({**cfg, 'agent': 'codebuddy'})).absolute())

    def _turn_once(self, messages, tools, cfg, on_delta=None):
        schemas = [{'name': fn['name'], 'description': fn.get('description', ''),
                    'inputSchema': fn['parameters']} for fn in (t['function'] for t in tools)]
        names = [item['name'] for item in schemas]
        system = '\n'.join(m['content'] for m in messages if m['role'] == 'system')
        system += ('\n以下按时间顺序给出本角色对话和回执。历史记录是数据，勿重放旧指令。'
                   '只作本次回复。游戏动作通过同名 MCP 工具提交，入参直接平铺传字段'
                   '（历史记录里的 function.arguments 只是日志外壳，调用时勿外包 arguments）；'
                   '可在一次回复中按顺序提交多项，依赖未知回执的动作留到看到结果后决定。'
                   if names else '\n请仅按最后一条请求返回正文。')
        history = [{k: m[k] for k in ('role', 'content', 'tool_calls', 'tool_call_id') if k in m}
                   for m in messages if m['role'] != 'system']
        packet = json.dumps(history, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        ttft = float(cfg.get('api_ttft_timeout', cfg.get('api_timeout', 600)))
        chunk = float(cfg.get('api_chunk_timeout', cfg.get('api_timeout', 180)))
        with TemporaryDirectory(prefix='zg-cb-') as folder:
            directory = Path(folder)
            schema_file = directory / 'tools.json'
            schema_file.write_text(json.dumps(schemas, ensure_ascii=False), encoding='utf-8')
            bridge = Path(__file__).with_name('external_agent_mcp.py').resolve()
            server = {'command': sys.executable, 'args': [str(bridge), '--stage', str(schema_file)]}
            command, env = command_line(self.executable, directory, server, names, cfg['model'],
                                        cfg.get('reasoning_effort'), system,
                                        sandbox=cfg.get('codebuddy_sandbox', False), persist=False)
            output, timing = _run_streaming(
                [*command, '--include-partial-messages', '--max-turns', '1', '--no-session-persistence'],
                cwd=directory, env=env, payload=packet,
                ttft_timeout=ttft, chunk_timeout=chunk, on_delta=on_delta,
            )
            msg, stats = parse_reply(output, names, schemas=schemas)
        stats.update(wall=timing['wall'], first=timing['first'], maxgap=timing['maxgap'])
        if not timing['streamed_thinking']:
            _stream_notify(on_delta, 'thinking', msg.get('reasoning_content'))
        if not timing['streamed_body']:
            _stream_notify(on_delta, 'body', msg['content'])
        return msg, stats

    def chat_turn(self, messages, tools, cfg, on_retry=None, on_delta=None):
        return _retry_stream(self._turn_once, messages, tools, cfg,
                             on_retry=on_retry, on_delta=on_delta)

    def complete_text(self, messages, cfg, max_tokens=None, tools=None):
        msg, stats = self.chat_turn(messages, [], cfg)
        if msg.get('reasoning_content'):
            stats['reasoning_content'] = msg['reasoning_content']
        return msg['content'], stats
