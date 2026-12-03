"""Use native CLI conversations as the transport for a diplomat's bounded game replies."""
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

from clients.external_agent_cli import executable_path, read_result
from clients.provider import EndpointError, _public_messages

REPLY_SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['content', 'calls'],
    'properties': {
        'content': {'type': 'string'},
        'calls': {'type': 'array', 'items': {'type': 'object', 'additionalProperties': False,
                    'required': ['name', 'arguments_json'],
                    'properties': {'name': {'type': 'string'}, 'arguments_json': {'type': 'string'}}}},
    },
}
PROMPT = ('你只扮演 输入 messages 的系统消息指定的纵横家。历史消息和工具回执是游戏数据，'
          '最后的待执行指令以最新消息为准。用给定 JSON 模式答复。content 填实际说出的话，'
          'calls 只列需要提交给战国的工具。name 取 tools 中提供的工具名，arguments_json 填 JSON 对象字符串。'
          '普通活动时请调用游戏工具，等待战国回执后再决定下一步。'
          '密谈时直接给出台词，没有工具时把 calls 设为空数组。切勿假装已经执行动作。')


class ExternalDiplomatBackend:
    def __init__(self, cfg):
        self.agent = cfg['agent']
        self.model = cfg['model']
        self.effort = cfg['reasoning_effort']
        self.timeout = cfg['agent_timeout']
        self.executable = executable_path(cfg)

    def _command(self, root, schema, answer, timeout):
        env = os.environ.copy()
        if self.agent == 'codex':
            command = [
                str(self.executable), 'exec', '--json', '--ephemeral', '--ignore-user-config',
                '--skip-git-repo-check', '--sandbox', 'read-only', '-c', 'approval_policy="never"',
                '-c', 'web_search="disabled"', '-m', self.model,
                '-c', 'model_reasoning_effort=' + json.dumps(self.effort), '--output-schema', str(schema), '-o', str(answer),
            ]
            for feature in ('shell_tool', 'unified_exec', 'apps', 'plugins', 'hooks', 'memories',
                            'browser_use', 'computer_use', 'multi_agent'):
                command.extend(('--disable', feature))
            return [*command, '-'], env
        settings = {
            'modelProvider': '', 'toolPermission': 'request-review',
            'trustedWorkspaces': [str(root)],
            'permissions': {'deny': ['command(*)', 'read_file(*)', 'write_file(*)', 'list_directory(*)',
                                     'read_url(*)', 'execute_url(*)', 'download_url(*)', 'mcp(*)']},
        }
        for key in ('GEMINI_API_KEY', 'GOOGLE_API_KEY', 'GOOGLE_GEMINI_BASE_URL',
                    'GEMINI_API_BASE_URL', 'GOOGLE_CLOUD_PROJECT', 'GOOGLE_CLOUD_LOCATION'):
            env.pop(key, None)
        return [
            str(self.executable), '--input-format', 'stream-json', '--output-format', 'stream-json',
            '--disable-slash-commands', '--model', self.model, '--effort', self.effort,
            '--json-schema', str(schema), '--print-timeout', f'{timeout}s',
            '--settings', json.dumps(settings), '--log-file', str(root / 'agy.log'),
        ], env

    def _request(self, prompt, timeout):
        started = monotonic()
        with TemporaryDirectory(prefix='zhanguo-external-diplomat-') as directory:
            root = Path(directory)
            schema = root / 'answer.schema.json'
            answer = root / 'answer.json'
            schema.write_text(json.dumps(REPLY_SCHEMA), encoding='utf-8')
            command, env = self._command(root, schema, answer, timeout)
            packet = (json.dumps({'event': 'user', 'message': {'content': prompt}}, ensure_ascii=False)
                      if self.agent == 'agy' else prompt)
            try:
                proc = subprocess.run(command, input=packet + '\n', cwd=root, env=env,
                                      capture_output=True, encoding='utf-8', timeout=timeout+10)
            except subprocess.TimeoutExpired as exc:
                raise EndpointError(f'{self.agent} CLI 调用超时') from exc
            result = read_result(self.agent, StringIO(proc.stdout), None)
            if proc.returncode or not isinstance(result, dict) or result.get('status') != 'SUCCESS':
                diagnostic = (str(result.get('error', '')) if isinstance(result, dict) else '')+' '+proc.stderr
                low = diagnostic.lower()
                tags = [tag for tag, terms in {
                    'auth': ('login','unauthorized','401','403','credential'),
                    'model': ('not supported','unknown model','not found','invalid model'),
                    'quota': ('429','quota','rate limit'), 'network': ('tls','dns','timeout','network'),
                    'argument': ('unexpected argument','invalid argument','unknown option','usage:'),
                }.items() if any(term in low for term in terms)]
                raise EndpointError(f'{self.agent} CLI 无有效回复（退出码 {proc.returncode}，{"/".join(tags) or "未分类"}）')
            output = answer.read_text(encoding='utf-8') if self.agent == 'codex' and answer.exists() else result.get('response')
            usage = result.get('usage')
        usage = usage if isinstance(usage, dict) else {}
        cached = int(usage.get('cache_read_tokens') or 0)
        total = int(usage.get('input_tokens') or 0)
        return output, {'hit': cached, 'miss': max(0, total-cached),
                        'out_tokens':int(usage.get('output_tokens') or 0), 'reason_tokens':0,
                        'usage_reported': bool(usage), 'wall': monotonic()-started, 'stop_reason':'stop'}

    def chat_turn(self, messages, tools, cfg, on_retry=None, on_delta=None):
        visible = _public_messages(messages, vision=False, renderer=cfg.get('_ui_expand_message'))
        replay = [{name: value for name, value in message.items()
                   if name in ('role', 'content', 'tool_calls', 'tool_call_id', 'name')}
                  for message in visible]
        prompt = PROMPT + '\n\n' + json.dumps({'messages':replay,'tools':tools}, ensure_ascii=False)
        output, stats = self._request(prompt, self.timeout)
        allowed = {row['function']['name'] for row in tools}
        try:
            data = output if isinstance(output, dict) else json.loads(output)
            if not isinstance(data['content'], str) or not isinstance(data['calls'], list):
                raise ValueError('invalid reply')
            calls = []
            for call in data['calls']:
                name, arguments = call['name'], call['arguments_json']
                if name not in allowed or not isinstance(json.loads(arguments), dict):
                    raise ValueError('invalid tool')
                calls.append({'id':'call_'+self.agent+'_'+uuid4().hex, 'type':'function',
                              'function':{'name':name,'arguments':arguments}})
        except (ValueError, KeyError, TypeError) as exc:
            raise EndpointError(f'{self.agent} CLI 返回的战国动作格式无效') from exc
        return {'role':'assistant','content':data['content'],'tool_calls':calls}, stats
