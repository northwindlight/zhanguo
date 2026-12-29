"""Typed CodeBuddy MCP batches must pass the regular LLM role and save gates."""
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from clients.codebuddy import LIMIT, PREFIX, command_line, parse_reply
from clients.config import model_issues
from clients.external_agent_context import context_file
from clients.provider import EndpointError
from engine.config import ConfigError, require_ready
from host import GameHost
from tests.test_orchestration import QIN, RecordingBackend, call, cfg, policy_calls, reply


CLI = r'''
import json, os, sys, subprocess
from pathlib import Path
def arg(flag):
    return sys.argv[sys.argv.index(flag)+1]
assert not any(a.split('=', 1)[0] == '--context-window' for a in sys.argv)
assert '--no-session-persistence' not in sys.argv and int(arg('--max-turns')) > 1
assert os.environ['CODEBUDDY_MEMORY_ENABLED'] == '0' and os.environ['CODEBUDDY_DISABLE_AUTO_MEMORY'] == '1'
assert os.environ['CODEBUDDY_DISABLE_SYSTEM_REMINDER_MD'] == '1'
assert arg('--setting-sources') == '' and arg('--tools') == '' and arg('--permission-mode') == 'dontAsk'
assert arg('--model') == 'hy4.1-flash-paid' and arg('--effort') == 'high'
assert '只有君主有权' in Path(arg('--system-prompt-file')).read_text()
prompt = sys.stdin.read()
assert 'local-test' not in prompt and 'PRIVATE_OLD_REPLAY' not in prompt and 'FAKE_THINKING' not in prompt
fixture=Path(__file__)
session=arg('--resume') if '--resume' in sys.argv else arg('--session-id')
project = Path(os.environ['CODEBUDDY_CONFIG_DIR'])/'projects'/str(Path.cwd()).strip('/').replace('/', '-')
project.mkdir(parents=True,exist_ok=True)
history=project/(session+'.jsonl')
assert history.exists() == ('--resume' in sys.argv)
with fixture.with_suffix('.calls').open('a') as f:
    print(json.dumps([session,'--resume' in sys.argv,str(Path.cwd())]),file=f)
with history.open('a') as f:
    print('FAKE_THINKING',file=f)
server = json.loads(Path(arg('--mcp-config')).read_text())['mcpServers']['zhanguo_turn']
with subprocess.Popen([server['command'], *server['args']], stdin=subprocess.PIPE,
                      stdout=subprocess.PIPE, text=True) as p:
    def request(method, **params):
        print(json.dumps(dict(jsonrpc='2.0',id=1,method=method,params=params)),file=p.stdin,flush=True)
        return json.loads(p.stdout.readline())['result']
    def submit(name, **args):
        return request('tools/call',name='submit',arguments=dict(action=name,arguments=args))
    def read(res):
        return json.loads(res['content'][0]['text'])
    request('initialize',protocolVersion='2025-06-18')
    assert {t['name'] for t in request('tools/list')['tools']} == {'actions','submit'}
    catalog = read(request('tools/call', name='actions'))
    assert all(set(item)=={'name','required'} for item in catalog)
    detail = read(request('tools/call', name='actions', arguments={'name':'ask_monarch'}))
    assert len(detail)==1 and 'reason' in detail[0]['parameters']['properties']
    tools = {t['name'] for t in catalog}
    assert 'ask_monarch' in tools and 'plan' not in tools and 'set_direction' not in tools
    assert submit('plan',text='越权')['isError']
    def start():
        tokens=60 if '第 0 回合，' in prompt else 120
        print(json.dumps(dict(type='assistant',message={'usage':dict(input_tokens=tokens,cache_read_input_tokens=tokens*2//3),'content':[{'type':'thinking','thinking':'FAKE_THINKING'}]})),flush=True)
    start()
    takeover=False
    if '第 0 回合，' in prompt:
        returned = read(submit('ask_monarch', reason='请发国策'))
        takeover=returned['control_returned']
        if not takeover:assert '先发展后择机' in returned['message'], returned
        start()
    if not takeover:
        assert read(submit('economy',action='buy',resource='wood',quantity=2))['ok']
        if fixture.with_suffix('.fail').exists():
            p.stdin.close()
            sys.exit(1)
        assert read(submit('economy',action='buy',resource='food',quantity=1))['ok']
        assert read(submit('end_turn',summary='本期完成粮木采购'))['ok']
    assert submit('economy',action='buy',resource='wood',quantity=5)['isError']
    p.stdin.close()
print(json.dumps(dict(type='result',subtype='success',session_id=session,
                      usage=dict(input_tokens=960,cache_read_input_tokens=640))))
'''


class CodeBuddyTest(unittest.TestCase):
    def test_only_complete_acknowledged_batches_can_run(self):
        tool = dict(type='tool_use', id='a', name=PREFIX+'query', input={})
        ack = dict(type='tool_result', tool_use_id='a', is_error=False)
        end = dict(type='result', subtype='error_during_execution', errors=[LIMIT], is_error=True)

        def parse(*blocks):
            events = [dict(type='user' if b is ack else 'assistant', message={'content':[b]}) for b in blocks]
            return parse_reply('\n'.join(map(json.dumps, [*events,end])), ['query'])

        with self.assertRaises(EndpointError):
            parse(tool)
        with self.assertRaises(EndpointError):
            parse(tool,tool,ack)
        with self.assertRaises(EndpointError):
            parse(tool,ack,ack)
        with self.assertRaises(EndpointError):
            parse(ack)
        with self.assertRaises(EndpointError):
            parse({**tool,'name':PREFIX+'plan'},ack)
        end['errors'].append('quota')
        with self.assertRaises(EndpointError):
            parse(tool,ack)

    def test_unwraps_accidental_arguments_envelope_unless_declared_in_schema(self):
        end = dict(type='result', subtype='error_during_execution', errors=[LIMIT], is_error=True)

        def run(raw_input, properties):
            tool = dict(type='tool_use', id='a', name=PREFIX+'query', input=raw_input)
            ack = dict(type='tool_result', tool_use_id='a', is_error=False)
            events = [dict(type='assistant', message={'content': [tool]}),
                      dict(type='user', message={'content': [ack]}), end]
            schemas = [{'name': 'query', 'inputSchema': {'type': 'object', 'properties': properties}}]
            msg, _ = parse_reply('\n'.join(map(json.dumps, events)), ['query'], schemas=schemas)
            return json.loads(msg['tool_calls'][0]['function']['arguments'])

        minister_props = {'panel': {'type': 'string'}, 'x': {'type': 'integer'}, 'y': {'type': 'integer'}}
        self.assertEqual(run({'arguments': {'panel': 'site_planning', 'x': 7, 'y': 7}}, minister_props),
                         {'panel': 'site_planning', 'x': 7, 'y': 7})
        self.assertEqual(run({'arguments': '{"panel":"market"}'}, minister_props),
                         {'panel': 'market'})
        diplomat_props = {'panel': {'type': 'string'}, 'arguments': {'type': 'object'}}
        self.assertEqual(run({'arguments': {'target': 'scenario:qin'}}, diplomat_props),
                         {'arguments': {'target': 'scenario:qin'}})

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Executable Python CLI fixture')
    def test_streaming_chunks_extend_watchdog_and_transient_timeouts_retry(self):
        from clients.codebuddy import CodeBuddy
        script = r'''
import json, pathlib, sys, time
counter_file = pathlib.Path(__file__).with_name('attempts.txt')
attempt = int(counter_file.read_text()) + 1 if counter_file.exists() else 1
counter_file.write_text(str(attempt))
_ = sys.stdin.read()
if attempt == 1:
    time.sleep(10)
    sys.exit(0)
for piece in ('思考一', '思考二', '思考三'):
    time.sleep(0.18)
    print(json.dumps({'type': 'stream_event', 'event': {
        'type': 'content_block_delta', 'delta': {'type': 'thinking_delta', 'thinking': piece}
    }}), flush=True)
time.sleep(0.18)
print(json.dumps({'type': 'stream_event', 'event': {
    'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': '已就绪'}
}}), flush=True)
print(json.dumps({'type': 'assistant', 'message': {'content': [
    {'type': 'thinking', 'thinking': '思考一思考二思考三'},
    {'type': 'text', 'text': '已就绪'},
]}}), flush=True)
print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,
                  'result': '已就绪', 'usage': {'input_tokens': 50, 'output_tokens': 10}}), flush=True)
'''
        with TemporaryDirectory() as temp:
            exe = Path(temp) / 'codebuddy'
            exe.write_text(f'#!{sys.executable}\n' + script, encoding='utf-8')
            exe.chmod(0o700)
            cb = CodeBuddy({'agent_executable': str(exe)})
            retries, deltas = [], []
            msg, stats = cb.chat_turn(
                [{'role': 'system', 'content': 'sys'}, {'role': 'user', 'content': 'hi'}],
                [],
                {'model': 'hy4.1-flash-paid', 'api_ttft_timeout': 0.35, 'api_chunk_timeout': 0.4,
                 'api_retries': 3, 'api_retry_wait': 0.05},
                on_retry=lambda attempt, tag, wait, total: retries.append((attempt, tag)),
                on_delta=lambda kind, text: deltas.append((kind, text)),
            )
            self.assertEqual(len(retries), 1)
            self.assertIn('首包超过', retries[0][1])
            self.assertEqual(msg['content'], '已就绪')
            self.assertEqual(msg['reasoning_content'], '思考一思考二思考三')
            # Total streamed time (~0.72s) exceeded single chunk_timeout (0.4s) without dying,
            # and deltas were emitted exactly once after the retry reset.
            after_last_reset = deltas[len(deltas) - 1 - deltas[::-1].index(('reset', '')) + 1:]
            self.assertEqual(after_last_reset, [
                ('thinking', '思考一'), ('thinking', '思考二'), ('thinking', '思考三'),
                ('body', '已就绪'),
            ])
            self.assertGreater(stats['wall'], 0.65)

    def test_login_failure_on_nonzero_exit_does_not_retry(self):
        from clients.codebuddy import CodeBuddy, _run_streaming
        script = """import sys
print('{"type":"result","is_error":true,"result":"Authentication required"}')
sys.exit(1)
"""
        with TemporaryDirectory() as directory:
            def login(*args, **kwargs):
                return _run_streaming([sys.executable, '-c', script], cwd=directory, env=os.environ.copy(),
                                      payload=b'', ttft_timeout=3, chunk_timeout=1)
            cb = CodeBuddy({'agent_executable': sys.executable})
            with patch.object(cb, '_turn_once', side_effect=login) as attempt:
                with self.assertRaisesRegex(EndpointError, '需要登录'):
                    cb.chat_turn([], [], {'api_retries': 3, 'api_retry_wait': 0})
                self.assertEqual(attempt.call_count, 1)

    def test_quota_does_not_retry(self):
        from clients.codebuddy import CodeBuddy
        cb = CodeBuddy({'agent_executable': sys.executable})
        def exhausted(*args, **kwargs):
            return parse_reply(json.dumps(dict(type='result', is_error=True, errors=['429 额度已用尽'])), [])
        with patch.object(cb, '_turn_once', side_effect=exhausted) as attempt:
            with self.assertRaisesRegex(EndpointError, '额度已用尽'):
                cb.chat_turn([], [], {'api_retries': 30, 'api_retry_wait': 0})
            self.assertEqual(attempt.call_count, 1)

    def test_cli_noise_does_not_renew_watchdog(self):
        from clients.codebuddy import _run_streaming
        script = """
import time
for _ in range(16):
    print('{"type":"system"}', flush=True)
    print('{"type":"stream_event","event":{"type":"ping"}}', flush=True)
    time.sleep(.05)
"""
        with TemporaryDirectory() as directory:
            for start, phase in [('', '首包'), ("""print('{"type":"assistant"}', flush=True)""", '流内')]:
                with self.subTest(phase=phase), self.assertRaisesRegex(TimeoutError, phase):
                    _run_streaming([sys.executable, '-c', start + script], cwd=directory,
                                   env=os.environ.copy(), payload=b'', ttft_timeout=1 if start else .3,
                                   chunk_timeout=.3)

    def test_file_sandbox_mounts_only_private_turn_and_runtime(self):
        with TemporaryDirectory() as root, patch('clients.codebuddy.which',return_value='/usr/bin/node'):
            base = Path(root).resolve()
            home, seat = base/'account', base/'turn'
            home.mkdir()
            public = home/'.local/share/CodeBuddyExtension/Data/Public'
            for folder in ('auth', 'security', 'other'):
                (public/folder).mkdir(parents=True)
            (home/'.codebuddy-session.json').touch()
            seat.mkdir()
            cli = home/'npm/codebuddy-code/bin/codebuddy'
            server = {'command':sys.executable,'args':[__file__,'--stage','tools.json']}
            with patch('pathlib.Path.home',return_value=home), patch.dict(os.environ, OTHER_KEY='private'):
                cmd, env = command_line(str(cli),seat,server,['query'],'model','high','system',
                                        sandbox=True,persist=False)
            self.assertNotIn('OTHER_KEY',env)
            self.assertNotIn(str(home), cmd)
            for folder in ('auth', 'security'):
                self.assertEqual(cmd[cmd.index(str(public/folder))-1], '--ro-bind')
            for path in (public, public/'other', home/'.codebuddy-session.json'):
                self.assertNotIn(str(path), cmd)
            self.assertNotIn(str(home/'.codebuddy/projects'),cmd)
            self.assertNotIn(str(Path(__file__).parent),cmd)
            self.assertIn('--unshare-pid',cmd)
            self.assertIn('Read',cmd[cmd.index('--disallowedTools')+1].split(','))
            self.assertEqual(server['args'][2],str(seat/'turn.py'))
            with self.assertRaises(EndpointError):
                command_line(str(home/'bin/codebuddy'),seat,server,[],None,None,'',sandbox=True)

    def test_missing_cli_fails_before_start(self):
        options = cfg()
        options['nations'][0].update(provider='codebuddy',agent_executable='/no/such/codebuddy')
        with self.assertRaisesRegex(ConfigError, 'CodeBuddy'):
            require_ready(GameHost.prepare(options))

    def test_config_and_project_transcript(self):
        profile = {'provider':'codebuddy','model':'hy4.1-flash-paid'}
        nation = {**profile,'client':'llm','monarch':{'model':'king'}}
        self.assertEqual(model_issues({'nations':[nation]})[0][0], 'config.nations[0].monarch')
        with TemporaryDirectory() as home, patch.dict(os.environ, CODEBUDDY_CONFIG_DIR=home):
            path = Path(home)/'projects'/'test'/'saved.jsonl'
            path.parent.mkdir(parents=True)
            path.touch()
            self.assertEqual(context_file('codebuddy','saved'), path)

    def minister(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        env = patch.dict(os.environ, CODEBUDDY_CONFIG_DIR=temp.name)
        env.start()
        self.addCleanup(env.stop)
        self.exe = self.folder/'codebuddy'
        self.exe.write_text(f'#!{sys.executable}\n'+CLI, encoding='utf-8')
        self.exe.chmod(0o700)
        self.options = cfg()
        self.options['nations'][0].update(provider='codebuddy', agent_executable=str(self.exe),
                                         reasoning_effort='high', model='hy4.1-flash-paid',
                                         api_retries=30, api_retry_wait=0, ctx_window=300000)
        self.save = self.folder/'session.json'
        host = GameHost.new(self.options)
        seat = host.clients[QIN]
        seat.monarch._backend = RecordingBackend([
            reply(*policy_calls(),call('hand','hand_back',summary='照此执行'))])
        return host, seat

    def calls(self):
        return [json.loads(l) for l in self.exe.with_suffix('.calls').read_text().splitlines()]

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Executable Python CLI fixture')
    def test_minister_asks_king_batches_and_reloads(self):
        host, seat = self.minister()
        self.assertNotIn('api_key', require_ready(GameHost.prepare(self.options)).data['nations'][0])
        seat.state.replay.append({'turn': 0, 'messages': [{'role':'user','content':'PRIVATE_OLD_REPLAY'}]})
        with patch.object(seat, '_compact', side_effect=AssertionError('paid compaction')):
            batches = []
            def record(actor, step, results):
                if actor == QIN:
                    batches.append((step, len(results)))
            actions = [r for r in host.cycle(on_call=record) if r['actor']==QIN]
            self.assertEqual(batches, [(0, 1), (1, 4)])
            self.assertEqual([r['action'] for r in actions],['ask_monarch','economy','economy','end_turn'])
            self.assertTrue(all(r['ok'] for r in actions))
            trades = [r['arguments']['resource'] for r in seat.action_log if r['action']=='economy']
            self.assertEqual(trades,['wood','food'])
            self.assertEqual((seat.state.usage['hit'],seat.state.usage['miss']),(80,40))
            host.cycle()
        host.save(self.save)
        # Changing the game's generic context settings must not reset the CLI session.
        self.options['nations'][0].update(ctx_window=32000, ctx_fill=0.5)
        loaded = GameHost.load(self.save,self.options)
        loaded.cycle()
        self.assertEqual(loaded.clients[QIN].requests,[0,None,None])
        self.assertEqual(loaded.clients[QIN].state.usage['hit'],240)
        first,second,third=self.calls()
        self.assertFalse(first[1])
        self.assertEqual(second, [first[0], True, first[2]])
        self.assertEqual(second,third)
        self.assertEqual(len(loaded.clients[QIN].state.replay),1)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Executable Python CLI fixture')
    def test_failure_never_retries_live_orders_or_resumes_uncommitted_history(self):
        host,seat=self.minister()
        host.cycle()
        host.save(self.save)
        previous=self.save.read_bytes()
        flag=self.exe.with_suffix('.fail')
        flag.touch()
        with self.assertRaises(EndpointError):
            host.cycle()
        self.assertEqual(len(self.calls()),2)
        self.assertEqual(self.save.read_bytes(),previous)
        flag.unlink()
        loaded=GameHost.load(self.save,self.options)
        loaded.cycle()
        first,failed,after=self.calls()
        self.assertTrue(failed[1])
        self.assertFalse(after[1])
        self.assertNotEqual(first[0],after[0])
        self.assertEqual(sum(r['action']=='economy' for r in loaded.clients[QIN].action_log),4)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Executable Python CLI fixture')
    def test_royal_control_interrupts_agent_then_returns_to_same_minister(self):
        host,seat=self.minister()
        seat.monarch._backend=RecordingBackend([
            reply(call('request','request_control',reason='亲自主持')),
            reply(*policy_calls()), *[reply(call('end','end_turn',summary='亲政')) for _ in range(5)]])
        for _ in range(5):
            host.cycle()
        self.assertEqual(len(self.calls()),1)
        self.assertFalse(any(r['action']=='economy' for r in seat.action_log))
        host.cycle()
        self.assertTrue(self.calls()[1][1])

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Executable Python CLI fixture')
    def test_two_ministers_have_separate_histories(self):
        self.minister()
        nations = self.options['nations']
        nations[1] = dict(nations[0], id='scenario:chu', name='楚')
        host = GameHost.new(self.options)
        for seat in host.clients.values():
            seat.monarch._backend = RecordingBackend([
                reply(*policy_calls(), call('hand', 'hand_back', summary='照此执行'))])
        host.cycle()
        a, b = self.calls()
        self.assertNotEqual(a[0], b[0])
        self.assertNotEqual(a[2], b[2])
        host.cycle()
        self.assertEqual({row[0] for row in self.calls()[2:] if row[1]}, {a[0], b[0]})

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Executable Python CLI fixture')
    def test_private_tasks_do_not_inject_national_history(self):
        from mods.dlc.diplomats.session import _meeting_history
        host, seat = self.minister()
        seat._backend = RecordingBackend([reply(call('ok', 'accept_handback'))])
        seat._remember_thought(0, '行动', 'FAKE_THINKING')
        old = [{'role': 'user', 'content': 'PRIVATE_OLD_REPLAY'}]
        seat.state.replay.append({'turn': 0, 'messages': old})
        seat._action_messages = seat._meeting_actions = old
        seat._audience_messages = []
        opening = [{'role': 'user', 'content': '本场密谈'}]
        messages = _meeting_history(seat, '密谈规则', [], opening)
        self.assertEqual(messages, [{'role': 'system', 'content': '密谈规则'}, *opening])
        self.assertEqual(seat._review_handback(host.player(QIN), '本次路线', '本次交接'), (True, ''))
        sent = str(seat._backend.requests)
        self.assertIn('本次路线', sent)
        self.assertNotIn('PRIVATE_OLD_REPLAY', sent)
        self.assertNotIn('FAKE_THINKING', sent)
