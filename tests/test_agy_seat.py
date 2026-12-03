import json
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
import unittest

from host import GameHost
from scenarios.eight_nations import build_config


FAKE_CLI = r'''
import json
import os
from pathlib import Path
import subprocess
import sys

conversation = '00000000-0000-4000-8000-000000000001'
cleanup_marker = Path(sys.argv[0]).with_suffix('.cleaned')
if sys.argv[1:4] == ['conversations', 'clean', '--yes']:
    assert sys.argv[4:] == [conversation]
    cleanup_marker.touch()
    sys.exit(0)
print(json.dumps({'event': 'init', 'conversation_id': conversation}), flush=True)
packet = json.loads(sys.stdin.readline())
assert packet['event'] == 'user'
assert 'scenario:qin' in packet['message']['content']
assert '--model' in sys.argv
assert 'GEMINI_API_KEY' not in os.environ
assert 'GOOGLE_GEMINI_BASE_URL' not in os.environ
config = json.loads(Path('.agents/mcp_config.json').read_text())
server = config['mcpServers']['zhanguo_turn']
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
    if 'BROKEN_TEST' in packet['message']['content']:
        mcp.stdin.close()
        sys.exit(1)
    response = tool('submit', action='end_turn', arguments={'summary': '整理完财政国策'})
    assert json.loads(response['content'][0]['text'])['ok']
    assert tool('submit', action='plan', arguments={'text': '回合后不可提交'})['isError']
    mcp.stdin.close()
print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS'}}))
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
        self.cleanup_marker = executable.with_suffix('.cleaned')
        self.save = directory / 'session.json'
        self.cfg = build_config({'nations': [{'client': 'rule'}], 'planning_workers': 1})
        self.qin = next(item for item in self.cfg['nations'] if item['id'] == 'scenario:qin')
        self.qin.update(client='agy', agy_executable=str(executable), agy_timeout=10)

    def test_ordinary_games_keep_their_existing_dependency_manifest(self):
        normal = build_config({'nations': [{'client': 'rule'}]})
        unconfigured = GameHost.prepare(normal).runtime
        self.assertEqual(list(unconfigured.distribution['ClientFactories']), ['llm', 'rule', 'human'])
        self.assertIn('agy', GameHost.prepare(self.cfg).runtime.distribution['ClientFactories'])

    def test_agent_plays_turn_and_restores_as_same_seat(self):
        host = GameHost.new(self.cfg)
        receipts = host.cycle()
        self.assertTrue(self.cleanup_marker.exists())
        own = [row for row in receipts if row['actor'] == 'scenario:qin']
        self.assertEqual([(row['action'], row['ok']) for row in own],
                         [('plan', True), ('end_turn', True)])
        self.assertEqual(host.clock(), 1)
        host.save(self.save)
        restored = GameHost.load(self.save, self.cfg)
        self.assertEqual(restored.clients['scenario:qin'].to_save(),
                         host.clients['scenario:qin'].to_save())
        self.assertEqual(restored.clock(), 1)

    def test_failed_process_cannot_checkpoint_partial_turn(self):
        self.qin['extra_prompt'] = 'BROKEN_TEST'
        host = GameHost.new(self.cfg)
        host.save(self.save)
        previous = self.save.read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'Antigravity CLI 回合失败'):
            host.cycle()
        self.assertTrue(self.cleanup_marker.exists())
        self.assertEqual(self.save.read_bytes(), previous)
        restored = GameHost.load(self.save, self.cfg)
        self.assertEqual(restored.clock(), 0)
