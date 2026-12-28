import json
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from host import GameHost
from scenarios.eight_nations import build_config


FAKE_CLI = r'''
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

fixture = Path(sys.argv[0])
agent = fixture.name.split('-')[0]
if agent == 'agy':
    flag = '--conversation'
    packet = json.loads(sys.stdin.readline())
    assert packet['event'] == 'user'
    prompt = packet['message']['content']
    config = json.loads(Path('.agents/mcp_config.json').read_text())
    server = config['mcpServers']['zhanguo_turn']
elif agent == 'codex':
    assert '--ignore-user-config' in sys.argv
    flag = None
    prompt = sys.stdin.read()
    values = dict(value.split('=', 1) for value in sys.argv if value.startswith('mcp_servers.'))
    assert all(values[f'mcp_servers.zhanguo_turn.tools.{tool}.approval_mode'] == '"approve"'
               for tool in ('actions','submit'))
    server = {key.rsplit('.', 1)[-1]: json.loads(value) for key, value in values.items()}
else:
    assert '--strict-mcp-config' in sys.argv
    if agent == 'codebuddy':
        assert os.environ['CODEBUDDY_MEMORY_ENABLED'] == '0'
        assert os.environ['CODEBUDDY_DISABLE_AUTO_MEMORY'] == '1'
        assert os.environ['CODEBUDDY_DEFER_TOOL_LOADING'] == 'false'
        assert sys.argv[sys.argv.index('--tools')+1] == ''
        assert '--no-session-persistence' not in sys.argv
    flag = '--resume'
    prompt = sys.stdin.read()
    config = json.loads(Path('mcp.json').read_text())
    server = config['mcpServers']['zhanguo_turn']

if flag:
    continued = sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else None
else:
    continued = sys.argv[-2] if 'resume' in sys.argv else None
conversation = continued or str(uuid4())
assert 'scenario:qin' in prompt
if agent == 'agy':
    assert 'GEMINI_API_KEY' not in os.environ
    assert 'GOOGLE_GEMINI_BASE_URL' not in os.environ
with fixture.with_suffix('.calls').open('a') as stream:
    print(json.dumps({'continued': continued, 'session': conversation,
                      'cwd': str(Path.cwd()), 'prompt': prompt}), file=stream)
store = fixture.parent / 'sessions'
store.mkdir(exist_ok=True)
suffix = '.db' if agent == 'agy' else '.jsonl'
with (store / (conversation + suffix)).open('a') as transcript:
    print(json.dumps({'prompt': prompt}), file=transcript)
with subprocess.Popen([server['command'], *server['args']], stdin=subprocess.PIPE,
                      stdout=subprocess.PIPE, text=True) as mcp:
    def request(method, **params):
        message = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}
        mcp.stdin.write(json.dumps(message) + '\n')
        mcp.stdin.flush()
        return json.loads(mcp.stdout.readline())['result']

    def tool(name, **arguments):
        return request('tools/call', name=name, arguments=arguments)

    assert request('initialize')['capabilities'] == {'tools': {}}
    assert [item['name'] for item in request('tools/list')['tools']] == ['actions', 'submit']
    assert tool('submit', action='observer_snapshot')['isError']
    response = tool('submit', action='plan', arguments={'text': '稳住财政'})
    assert json.loads(response['content'][0]['text'])['ok']
    if fixture.with_suffix('.fail').exists():
        mcp.stdin.close()
        sys.exit(1)
    response = tool('submit', action='end_turn', arguments={'summary': '整理完财政国策'})
    assert json.loads(response['content'][0]['text'])['ok']
    assert tool('submit', action='plan', arguments={'text': '回合后不可提交'})['isError']
    mcp.stdin.close()
cached = 25 if continued else 14
response = 'ARCHIVED_ONLY_RESPONSE'
if agent == 'agy':
    print(json.dumps({'event': 'result', 'result': {
        'status': 'SUCCESS', 'conversation_id': conversation, 'response': response,
        'usage': {'cache_read_tokens': cached, 'input_tokens': 50},
    }}))
elif agent == 'codex':
    print(json.dumps({'type': 'thread.started', 'thread_id': conversation}))
    print(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': response}}))
    print(json.dumps({'type': 'turn.completed', 'usage': {'cached_input_tokens': cached, 'input_tokens': 50}}))
else:
    print(json.dumps({'type': 'result', 'subtype': 'success', 'session_id': conversation,
                      'result': response, 'usage': {'cache_read_input_tokens': cached,
                                                   'cache_creation_input_tokens': 5,
                                                   'input_tokens': 50 if agent == 'codebuddy' else 45 - cached}}))
'''


@unittest.skipUnless(sys.platform.startswith('linux') and hasattr(socket, 'AF_UNIX'),
                     'The Antigravity subprocess fixture targets Linux')
class AntigravitySeatTest(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        directory = Path(self.directory.name)
        executable = directory / 'agy-fixture'
        executable.write_text(f'#!{sys.executable}\n{FAKE_CLI}', encoding='utf-8')
        executable.chmod(0o700)
        self.calls = executable.with_suffix('.calls')
        self.failure = executable.with_suffix('.fail')
        self.save = directory / 'session.json'
        self.cfg = build_config({'nations': [{'client': 'rule'}], 'planning_workers': 1})
        self.qin = next(item for item in self.cfg['nations'] if item['id'] == 'scenario:qin')
        self.qin.update(client='agy', agy_executable=str(executable), agy_timeout=10)

    def test_ordinary_games_keep_their_existing_dependency_manifest(self):
        normal = build_config({'nations': [{'client': 'rule'}]})
        unconfigured = GameHost.prepare(normal).runtime
        self.assertEqual(list(unconfigured.distribution['ClientFactories']), ['llm', 'rule', 'human'])
        self.assertIn('agy', GameHost.prepare(self.cfg).runtime.distribution['ClientFactories'])

    def calls_made(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def new_game(self):
        host = GameHost.new(self.cfg)
        self.addCleanup(host.clients['scenario:qin']._reset_conversation)
        return host

    def test_agent_manages_context_and_the_game_records_without_replay(self):
        self.qin['extra_prompt'] = 'INITIAL_ROLE_CONTEXT'
        host = self.new_game()
        first = host.cycle()
        own = [row for row in first if row['actor'] == 'scenario:qin']
        self.assertEqual([(row['action'], row['ok']) for row in own],
                         [('plan', True), ('end_turn', True)])
        host.cycle()
        first, second = self.calls_made()
        self.assertEqual(second['continued'], first['session'])
        self.assertEqual(second['cwd'], first['cwd'])
        self.assertIn('INITIAL_ROLE_CONTEXT', first['prompt'])
        self.assertNotIn('INITIAL_ROLE_CONTEXT', second['prompt'])
        self.assertNotIn('ARCHIVED_ONLY_RESPONSE', second['prompt'])
        host.save(self.save)
        restored = GameHost.load(self.save, self.cfg)
        seat = restored.clients['scenario:qin']
        self.addCleanup(seat._reset_conversation)
        self.assertEqual(seat.to_save(), host.clients['scenario:qin'].to_save())
        history = seat.to_save()['state']['history']
        self.assertEqual([row['period'] for row in history], [0, 1])
        self.assertEqual(history[0]['prompt'], first['prompt'])
        self.assertEqual(history[0]['exchanges'][-2]['arguments']['action'], 'end_turn')
        self.assertEqual(history[0]['response'], 'ARCHIVED_ONLY_RESPONSE')
        self.assertEqual(history[1]['usage']['cache_read_tokens'], 25)
        restored.cycle()
        after_reload = self.calls_made()[-1]
        self.assertIsNone(after_reload['continued'])
        self.assertNotIn('ARCHIVED_ONLY_RESPONSE', after_reload['prompt'])

    def test_failed_process_cannot_checkpoint_partial_turn(self):
        host = self.new_game()
        host.cycle()
        host.save(self.save)
        previous = self.save.read_bytes()
        self.failure.touch()
        with self.assertRaisesRegex(RuntimeError, 'Antigravity CLI 回合失败'):
            host.cycle()
        self.assertEqual(self.save.read_bytes(), previous)
        restored = GameHost.load(self.save, self.cfg)
        self.assertEqual(restored.clock(), 1)
        self.assertEqual(len(restored.clients['scenario:qin'].history), 1)
        first, failed = self.calls_made()
        self.assertEqual(failed['continued'], first['session'])
        self.assertIsNone(host.clients['scenario:qin']._conversation)

    def test_legacy_seat_record_still_loads(self):
        host = self.new_game()
        host.save(self.save)
        data = json.loads(self.save.read_text())
        data['clients']['scenario:qin'] = {
            'kind': 'agy', 'version': 'agy/1', 'state': {'event_cursor': 0},
        }
        self.save.write_text(json.dumps(data))
        restored = GameHost.load(self.save, self.cfg)
        self.assertEqual(restored.clients['scenario:qin'].history, [])


    def test_each_external_agent_resumes_after_a_saved_boundary(self):
        self.qin.pop('agy_timeout')
        self.qin.pop('agy_executable')
        self.qin.update(client='external_agent', agent_timeout=10, extra_prompt='FIRST_ONLY')
        for agent in ('agy', 'codex', 'claude', 'codebuddy'):
            with self.subTest(agent=agent):
                directory = self.save.parent
                fixture = directory / f'{agent}-fixture'
                fixture.write_text(f'#!{sys.executable}\n{FAKE_CLI}', encoding='utf-8')
                fixture.chmod(0o700)
                self.qin.update(agent=agent, agent_executable=str(fixture))
                kind = '.db' if agent == 'agy' else '.jsonl'
                with patch('clients.external_agent.context_file',
                           side_effect=lambda provider, ident: directory/'sessions'/f'{ident}{kind}'):
                    host = self.new_game()
                    host.cycle()
                    host.save(self.save)
                    first = host.clients['scenario:qin']
                    self.assertIsNotNone(first.history[-1]['checkpoint'])
                    first._reset_conversation()
                    resumed = GameHost.load(self.save, self.cfg)
                    seat = resumed.clients['scenario:qin']
                    self.addCleanup(seat._reset_conversation)
                    resumed.cycle()
                    before, after = seat.history
                    self.assertEqual(before['conversation_id'], after['conversation_id'])
                    self.assertNotIn('FIRST_ONLY', after['prompt'])
                    self.assertNotIn('ARCHIVED_ONLY_RESPONSE', after['prompt'])
                    self.assertEqual(after['usage']['cache_read_tokens'], 25)
                    self.assertEqual(after['usage']['input_tokens'], 50)

    def test_codex_trims_only_the_verified_extra_suffix_and_backs_it_up(self):
        directory = self.save.parent
        fixture = directory / 'codex-fixture'
        fixture.write_text(f'#!{sys.executable}\n{FAKE_CLI}', encoding='utf-8')
        fixture.chmod(0o700)
        self.qin.update(client='external_agent', agent='codex', agent_executable=str(fixture),
                        agent_timeout=10, agent_trim_uncommitted=True)
        with patch('clients.external_agent.context_file',
                   side_effect=lambda agent, ident: directory/'sessions'/f'{ident}.jsonl'):
            host = self.new_game()
            host.cycle()
            host.save(self.save)
            seat = host.clients['scenario:qin']
            conversation = seat.history[-1]['conversation_id']
            seat._reset_conversation()
            transcript = directory/'sessions'/f'{conversation}.jsonl'
            committed = transcript.read_bytes()
            extra = b'{"incomplete":"UNCOMMITTED"}\n'
            transcript.write_bytes(committed + extra)
            resumed = GameHost.load(self.save, self.cfg)
            restored = resumed.clients['scenario:qin']
            self.addCleanup(restored._reset_conversation)
            resumed.cycle()
            self.assertEqual(restored.history[-1]['conversation_id'], conversation)
            self.assertTrue(transcript.read_bytes().startswith(committed))
            self.assertNotIn(extra, transcript.read_bytes())
            backup, = list((directory/'zhanguo-session-backups').glob('*.jsonl'))
            self.assertEqual(backup.read_bytes(), committed + extra)
