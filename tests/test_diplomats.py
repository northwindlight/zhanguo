"""Offline careers and court audiences through the released host entry points."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from copy import deepcopy
import json
from pathlib import Path
from queue import Queue
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from clients.provider import EndpointError
from engine.config import ConfigError, require_ready
from engine.session import SaveFormatError
from host import GameHost
from mp_run import Observer, command
from mods.dlc.diplomats.client import DiplomatTurn, GUIDE, GUIDE_ORIGINAL, GUIDE_REVISION, LIBRARY_TOOLS, STRATEGY, TOOLS
from mods.dlc.diplomats.library import _INSERT_BOOK, _SCHEMA
from mods.dlc.diplomats.office import letter_fee, town_centers
from tests.test_orchestration import POLICY, policy_calls, reply
from tests.test_player_clients import call

ZHOU = 'scenario:zhou'
QIN = 'scenario:qin'
CHU = 'scenario:chu'
QI = 'scenario:qi'
SU = 'diplomat:su'
ZHANG = 'diplomat:zhang'


def profile(model):
    return {'provider': 'openai', 'model': model, 'base_url': 'https://mock.example/v1', 'api_key': 'offline'}


def config(*, ministers=False):
    zhou = {'id': ZHOU, 'name': '周', 'client': 'llm', **profile('zhou')}
    dlc = ['diplomats']
    if ministers:
        zhou['monarch'] = {**profile('king'), 'provider': 'anthropic'}
        dlc.append('model_orchestration')
    return {'dlc': dlc, 'map_size': 18, 'seed': 73, 'diplomat_strategy_book': False,
            'nations': [zhou, {'id': QIN, 'name': '秦', 'client': 'rule'},
                        {'id': CHU, 'name': '楚', 'client': 'rule'},
                        {'id': QI, 'name': '齐', 'client': 'rule'}],
            'diplomats': [{'id': SU, 'name': '苏秦', **profile('su')},
                          {'id': ZHANG, 'name': '张仪', **profile('zhang')}]}


def speech(text='', *, award=0, done=False):
    calls = [call('speech', 'speak', text=text)] if text else []
    if award:
        calls.append(call('award', 'award', amount=award))
    if done:
        calls.append(call('done', 'end_audience'))
    return reply(*calls, content="")


def transcript_entries(messages):
    return [json.loads(row['content'])['public_transcript_entry'] for row in messages
            if (row.get('content') or '').startswith('{"public_transcript_entry":')]


def current_panels(messages):
    board = next(m['content'] for m in messages if (m.get('content') or '').startswith('[0] '))
    pieces = [part.split('] ', 1)[1] for part in board.split('\n\n')]
    for change in reversed(json.loads(messages[-1]['content'])['panel_changes']):
        pieces[change['from']:change['to']] = change['text']
    return '\n\n'.join(pieces)


def idle_court(*_):
    return reply(call('plan', 'plan', text='维持国策'), call('end', 'end_turn', summary='国事已经办完。'))


def idle_diplomat(*_):
    return reply(call('end', 'end_turn'))


def idle_handlers():
    return {'zhou': idle_court, 'su': idle_diplomat, 'zhang': idle_diplomat}


class Backend:
    def __init__(self, handler):
        self.handler = handler

    def chat_turn(self, messages, tools, cfg, **kwargs):
        action = self.handler(messages, [row['function']['name'] for row in tools])
        return action, {}


class TestDiplomats(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict('os.environ', {'ZHANGUO_DIPLOMAT_LIBRARY': str(Path(directory) / 'books.sqlite3')}))

    def start(self, cfg, handlers, *, opening_rules=False, debut_rules=False):
        # Most tests set up one specific transaction in a short scenario.
        if not opening_rules:
            self.enterContext(patch('mods.dlc.diplomats.office.COURT_OPENS', 0))
        if not debut_rules:
            self.enterContext(patch('mods.dlc.diplomats.office.DEBUT_TURN', 0))
        def factory(profile):
            return Backend(handlers[profile['model']])
        patcher = patch('clients.llm.make_backend', side_effect=factory)
        patcher.start()
        self.addCleanup(patcher.stop)
        return GameHost.new(cfg)

    def test_removing_monarch_config_migrates_court_roles_to_single_monarch(self):
        cfg=config(ministers=True)
        host=self.start(cfg, {**idle_handlers(),'king':idle_court})
        data=host.to_save()
        options=deepcopy(cfg);del options['nations'][0]['monarch']
        restored=GameHost(GameHost.prepare(options))
        restored.session.restore(data)
        self.assertEqual(restored.diplomat_call('status',ZHOU)['roles'],['monarch'])
        self.assertEqual(restored.to_save()['modules']['native:diplomats']['roles'][ZHOU],['monarch'])

    def test_failed_diplomat_aborts_before_settlement_and_resumes_from_save(self):
        for count, error in ((1, TimeoutError('timeout')), (2, EndpointError('quota', status_code=429))):
            with self.subTest(count=count), TemporaryDirectory() as directory:
                cfg = config()
                cfg['diplomats'] = cfg['diplomats'][:count]
                handlers = idle_handlers()
                handlers['su' if count == 1 else 'zhang'] = Mock(side_effect=error)
                host = self.start(cfg, handlers)
                path = Path(directory) / 'session.json'
                host.save(path)
                previous = path.read_bytes()
                period = host.clock()
                with patch.object(host.session.world, 'resolve_turn') as settle:
                    with self.assertRaises(type(error)) as caught:
                        host.cycle()
                    self.assertIs(caught.exception, error)
                    settle.assert_not_called()
                self.assertEqual(host.clock(), period)
                with self.assertRaises(SaveFormatError):
                    host.save(path)
                self.assertEqual(path.read_bytes(), previous)
                handlers.update(idle_handlers())
                restored = GameHost.load(path, cfg)
                self.assertEqual(restored.clock(), period)
                restored.cycle()
                self.assertEqual(restored.clock(), period + 1)

    def test_agy_failure_during_activity_or_invitation_aborts_cycle(self):
        import sys
        from mods.dlc.diplomats.external import ExternalDiplomatAgent

        for invited in (False, True):
            with self.subTest(invited=invited):
                cfg = config()
                cfg['diplomats'][0].update(client='external_agent', agent='agy', agent_executable=sys.executable)
                handlers = idle_handlers()
                if invited:
                    handlers['zhou'] = lambda *_: reply(call('invite', 'court', action='invite', diplomat=SU))
                host = self.start(cfg, handlers)
                failure = RuntimeError('agy quota exhausted')
                with (patch.object(ExternalDiplomatAgent, '_run', side_effect=failure) as run,
                      patch.object(host.session.world, 'resolve_turn') as settle,
                      self.assertRaises(EndpointError) as caught):
                    host.cycle()
                self.assertIs(caught.exception.__cause__, failure)
                run.assert_called_once()
                settle.assert_not_called()
                self.assertEqual('decide_invitation' in run.call_args.args[-1], invited)

    def test_monarch_consultation_cannot_swallow_diplomat_failure(self):
        def minister(*_):
            return reply(call('ask', 'ask_monarch', reason='商议国策'),
                         call('end', 'end_turn', summary='已经完成本期需要的国事。'))

        def monarch(*_):
            return reply(call('summon', 'court', action='invite', diplomat=SU, text='请苏秦面谈'),
                         *policy_calls(), call('delegate', 'hand_back', summary='请按国策执行'))

        def su(messages, tools):
            if 'decide_invitation' in tools:
                return reply(call('consent', 'decide_invitation', accept=True))
            if 'end_audience' in tools:
                raise EndpointError('guest unavailable')
            return idle_diplomat()

        host = self.start(config(ministers=True), {**idle_handlers(), 'zhou': minister, 'king': monarch, 'su': su})
        with patch.object(host.session.world, 'resolve_turn') as settle:
            with self.assertRaisesRegex(EndpointError, 'guest unavailable'):
                host.cycle()
            settle.assert_not_called()

    def test_peer_invitation_failure_is_not_a_refusal(self):
        def su(*_):
            return reply(call('ask', 'request_meeting', target=ZHANG, text='谈连横'), call('end', 'end_turn'))

        def zhang(messages, tools):
            if 'decide_invitation' in tools:
                raise TimeoutError('peer invitation')
            return idle_diplomat()

        host = self.start(config(), {**idle_handlers(), 'su': su, 'zhang': zhang})
        with patch.object(host.session.world, 'resolve_turn') as settle:
            with self.assertRaisesRegex(TimeoutError, 'peer invitation'):
                host.cycle()
            settle.assert_not_called()

    def test_request_requires_explicit_role_and_pending_monarch_blocks_end(self):
        for dual in (False, True):
            with self.subTest(dual=dual):
                host = self.start(config(ministers=dual), {name: lambda *_: reply() for name in ('zhou','king','su','zhang')})
                turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
                schema = turn.tools['request_audience'].schema()['function']
                self.assertIn('role', schema['parameters']['required'])
                role_schema = schema['parameters']['properties']['role']
                self.assertEqual(role_schema['enum'], ['monarch', 'minister'])
                self.assertIn('重大', role_schema['description'])
                self.assertNotIn('重大', schema['description'])
                for args in ({}, {'role':''}, {'role':'other'}):
                    bad = turn.submit('request_audience', {**args, 'text':'两国共同防御'})
                    self.assertFalse(bad['ok'])
                    self.assertIn('君主', bad['message'])
                    self.assertIsNone(host.diplomat_call('read', SU)['audience'])
                self.assertTrue(turn.submit('request_audience', {'role':'monarch','text':'两国共同防御'})['ok'])
                palace = host.player(ZHOU)
                if dual:
                    host.clients[ZHOU].requests = [0, 0, 0]
                    self.assertEqual(palace.submit('court', {'action':'accept','diplomat':SU})['code'], 'help_limit')
                self.assertEqual(palace.submit('end_turn', {'summary':'结束国事'})['code'], 'unanswered_audience')
                self.assertEqual(palace.call_api('native:government','end_turn',{'summary':'结束国事'})['code'], 'unanswered_audience')
                self.assertTrue(palace.submit('court', {'action':'decline','diplomat':SU})['ok'])
                self.assertNotEqual(palace.submit('end_turn', {'summary':'结束国事'}).get('code'), 'unanswered_audience')

    def test_monarch_control_can_resolve_both_requests_without_impersonating_minister(self):
        host = self.start(config(ministers=True), {**idle_handlers(), 'king': idle_court})
        self.enterContext(patch.object(host.clients[ZHOU], 'monarch_in_control', return_value=True))
        for actor, role in ((SU, 'minister'), (ZHANG, 'monarch')):
            turn = DiplomatTurn(host.session, host.diplomat_clients[actor], actor, ZHOU)
            self.assertTrue(turn.submit('request_audience', {'role':role, 'text':'合纵攻齐'})['ok'])
        palace = host.player(ZHOU)
        self.assertEqual(palace.submit('court', {'action':'accept','diplomat':SU})['code'], 'audience_role')
        self.assertTrue(palace.submit('court', {'action':'decline','diplomat':SU})['ok'])
        pending = palace.submit('end_turn', {'summary':'国事已经办完。'})
        self.assertEqual(pending['code'], 'unanswered_audience')
        self.assertEqual([row['id'] for row in pending['data']], [ZHANG])
        self.assertTrue(palace.submit('court', {'action':'decline','diplomat':ZHANG})['ok'])
        self.assertFalse(host.diplomat_call('pending_audiences', ZHOU))

    def test_future_persona_cutoff_keeps_current_turn_strategy_visible(self):

        cfg = config()
        cfg['diplomat_strategy_book'] = True
        cfg['diplomats'][1]['persona_since'] = 17
        host = self.start(cfg, {model: lambda *_: reply() for model in ('zhou','su','zhang')})
        turn = DiplomatTurn(host.session, host.diplomat_clients[ZHANG], ZHANG, ZHOU)
        answers = {'text':'本期核对国情'}
        written = turn.submit('revise_strategy', answers)
        self.assertTrue(written['ok'])
        self.assertEqual(written['data']['book']['period'], 0)
        self.assertEqual(turn.query('strategy'), written['data'])
        self.assertTrue(turn.submit('end_turn', {})['ok'])

    def test_external_diplomat_can_finish_mandatory_revision_after_action_limit(self):
        import sys
        from uuid import uuid4
        from mods.dlc.diplomats.external import ExternalDiplomatAgent

        cfg = config()
        cfg['diplomat_strategy_book'] = True
        cfg['diplomats'][1].update(client='external_agent',agent='agy',agent_executable=sys.executable)
        host = self.start(cfg, {model: lambda *_: reply() for model in ('zhou','su','zhang')})
        player = host.diplomat_clients[ZHANG]
        turn = DiplomatTurn(host.session, player, ZHANG, ZHOU)
        answers = {'text':'本期核对国情'}

        def run(agent, executable, directory, address, server, prompt):
            def submit(action, arguments):
                return server.dispatch('tools/call', {'name':'submit','arguments':{'action':action,'arguments':arguments}})

            self.assertFalse(submit('query', {'panel':'state'}).get('isError'))
            self.assertTrue(submit('query', {'panel':'state'}).get('isError'))
            required = submit('revise_strategy', answers)
            self.assertFalse(required.get('isError'), required)
            self.assertTrue(submit('revise_strategy', answers).get('isError'))
            self.assertFalse(submit('end_turn', {}).get('isError'))
            return {'conversation_id':str(uuid4()),'response':''}

        with patch.object(ExternalDiplomatAgent, '_run', autospec=True, side_effect=run):
            receipts = player.play(turn,max_steps=1)
        self.assertEqual([row['action'] for row in receipts], ['query','revise_strategy','end_turn'])
        self.assertTrue(turn.ended)

    def test_external_diplomat_without_end_turn_auto_ends_activity(self):
        import sys
        from uuid import uuid4
        from mods.dlc.diplomats.external import ExternalDiplomatAgent

        cfg = config()
        cfg['diplomats'][1].update(client='external_agent', agent='agy', agent_executable=sys.executable)
        host = self.start(cfg, {model: lambda *_: reply() for model in ('zhou', 'su', 'zhang')})
        player = host.diplomat_clients[ZHANG]
        turn = DiplomatTurn(host.session, player, ZHANG, ZHOU)
        events = []

        def run(agent, executable, directory, address, server, prompt):
            receipt = server.dispatch('tools/call', {
                'name': 'submit', 'arguments': {'action': 'query', 'arguments': {'panel': 'state'}}})
            self.assertFalse(receipt.get('isError'), receipt)
            return {'conversation_id': str(uuid4()), 'response': '先看看形势，没有调用 end_turn。'}

        with patch.object(ExternalDiplomatAgent, '_run', autospec=True, side_effect=run):
            receipts = player.play(turn, on_result=lambda action, arguments, receipt: events.append((action, receipt)))
        self.assertTrue(turn.ended)
        self.assertEqual([row['action'] for row in receipts], ['query', 'end_turn'])
        self.assertTrue(receipts[-1]['ok'])
        self.assertIn('自动结束', receipts[-1]['data']['text'])
        self.assertEqual([action for action, _ in events], ['query', 'end_turn'])

    def test_external_diplomat_auto_end_bypasses_due_strategy_review(self):
        import sys
        from uuid import uuid4
        from mods.dlc.diplomats.external import ExternalDiplomatAgent

        cfg = config()
        cfg['diplomat_strategy_book'] = True
        cfg['diplomats'][1].update(client='external_agent', agent='agy', agent_executable=sys.executable)
        host = self.start(cfg, {model: lambda *_: reply() for model in ('zhou', 'su', 'zhang')})
        player = host.diplomat_clients[ZHANG]
        turn = DiplomatTurn(host.session, player, ZHANG, ZHOU)
        self.assertTrue(turn.strategy_review_due())
        self.assertEqual(turn.submit('end_turn', {'summary': '抢先结束'})['code'], 'invalid_arguments')

        def run(agent, executable, directory, address, server, prompt):
            return {'conversation_id': str(uuid4()), 'response': '无暇修订战略书。'}

        with patch.object(ExternalDiplomatAgent, '_run', autospec=True, side_effect=run):
            receipts = player.play(turn)
        self.assertTrue(turn.ended)
        self.assertEqual([row['action'] for row in receipts], ['end_turn'])
        self.assertTrue(receipts[-1]['ok'])
        self.assertIn('自动结束', receipts[-1]['data']['text'])
        self.assertTrue(host.diplomat_call('strategy_status', ZHANG)['review_due'])

    def test_incomplete_external_diplomat_does_not_abort_cycle(self):
        import sys
        from uuid import uuid4
        from mods.dlc.diplomats.external import ExternalDiplomatAgent

        cfg = config()
        for row in cfg['diplomats']:
            for key in ('api_key', 'base_url', 'provider'):
                row.pop(key)
            row.update(client='external_agent', agent='agy', model='gemini-4-neon-high',
                       agent_executable=sys.executable, reasoning_effort='high')
        host = self.start(cfg, {'zhou': idle_court})
        require_ready(GameHost.prepare(cfg))

        def run(agent, executable, directory, address, server, prompt):
            return {'conversation_id': str(uuid4()), 'response': '本轮未调用任何动作。'}

        with patch.object(ExternalDiplomatAgent, '_run', autospec=True, side_effect=run):
            host.cycle()
        self.assertEqual(host.clock(), 1)
        for client in host.diplomat_clients.values():
            self.assertEqual(len(client.external_agent.history), 1)
            self.assertTrue(any('自动结束' in row['text'] for row in client.state.history))

    def test_external_diplomats_use_national_mcp_session_without_sending_old_history(self):
        import sys
        from uuid import uuid4
        from mods.dlc.diplomats.external import ExternalDiplomatAgent
        from mods.dlc.diplomats.session import AudienceReplay, reply as audience_reply

        cfg = config()
        for row, agent, model in zip(cfg['diplomats'], ('codex', 'agy'), ('gpt-6.1-sol', 'gemini-4-neon-high')):
            for key in ('api_key', 'base_url', 'provider'):
                row.pop(key)
            row.update(client='external_agent', agent=agent, model=model, agent_executable=sys.executable,
                       reasoning_effort='high', agent_trim_uncommitted=True)

        def court(*_):
            return reply(call('plan', 'plan', text='保障正常收支'), call('end', 'end_turn', summary='本回合国事完成'))

        host = self.start(cfg, {'zhou': court})
        require_ready(GameHost.prepare(cfg))
        conversations = {agent:str(uuid4()) for agent in ('codex','agy')}
        observed = []
        su = host.diplomat_clients[SU]
        su.state.replay.append({'turn':0,'messages':[{'role':'user','content':'早期隐藏回放'}]})
        su._remember_thought(0, '密谈', '早期隐藏推理')

        def run(agent, executable, directory, address, server, prompt):
            self.assertNotIn('早期隐藏', prompt)
            payload = json.loads(prompt.split('\n\n')[-1])
            name = agent.cfg['agent']
            observed.append((name, payload, agent._conversation))

            def submit(action, arguments):
                receipt = server.dispatch('tools/call', {'name':'submit','arguments':{'action':action,'arguments':arguments}})
                self.assertFalse(receipt.get('isError'), receipt)
                return json.loads(receipt['content'][0]['text'])

            response = ''
            if 'personal_panel' in payload and 'invitation' not in payload:
                self.assertTrue(submit('query', {'panel':'state'})['ok'])
                self.assertTrue(submit('end_turn', {})['ok'])
            elif 'invitation' in payload:
                self.assertIn('remaining', submit('review_invitation', {'panel':'history'}))
                self.assertTrue(submit('decide_invitation', {'accept':True})['accept'])
            else:
                self.assertTrue(submit('speak', {'text':'请核查今期税收。'})['spoken'])
                self.assertTrue(submit('end_audience', {})['done'])
                response = '私人草稿'
            return {'conversation_id':conversations[name],'response':response}

        transcript = [{'speaker':'monarch','text':'早期隐藏发言'},{'speaker':'monarch','text':'今日请核查税收'}]
        history = AudienceReplay(transcript_cursor=1)
        with patch.object(ExternalDiplomatAgent, '_run', autospec=True, side_effect=run), patch(
                'clients.external_agent.fingerprint', return_value={'sha256':'opaque','size':1}):
            host.cycle()
            self.assertTrue(all(len(c.external_agent.history) == 1 for c in host.diplomat_clients.values()))
            with TemporaryDirectory() as directory:
                path = Path(directory) / 'external.json'
                host.save(path)
                for c in host.diplomat_clients.values():
                    c.external_agent._reset_conversation()
                loaded = GameHost.load(path, cfg)
                visitor = DiplomatTurn(loaded.session, loaded.diplomat_clients[SU], SU, ZHOU)
                transcript_path = Path(directory) / 'agent.jsonl'
                checkpoint = {'sha256':'opaque','size':1}
                with (patch('clients.external_agent.context_file', return_value=transcript_path),
                      patch('clients.external_agent.fingerprint',
                            side_effect=[{'sha256':'extended','size':2}, checkpoint]),
                      patch('clients.external_agent.trim_tail', return_value=True) as trim):
                    self.assertTrue(loaded.session._invite_consent(
                        visitor, {'role':'monarch','text':'请来议税'}, lambda *a,**kw:None))
                    trim.assert_called_once_with(transcript_path, checkpoint)
                result = audience_reply(visitor.client, '你是纵横家', {'period':visitor.period,'role':'monarch'},
                                        transcript, panels=lambda:['本轮面板'], round_number=2, court=False,
                                        report_retry=lambda exc,_: self.fail(str(exc)), replay=history)
                self.assertTrue(result['done'])
                self.assertEqual(result['text'], '请核查今期税收。')
        first = [item for item in observed if 'invitation' not in item[1] and 'latest_speech' not in item[1]]
        self.assertCountEqual([name for name, payload, prior in first], ['codex','agy'])
        self.assertTrue(all(prior is None for name, payload, prior in first))
        self.assertEqual(observed[-2][2], conversations['codex'])
        self.assertEqual(observed[-1][2], conversations['codex'])
        self.assertEqual(observed[-1][1]['latest_speech'], [transcript[1]])

    def test_legacy_host_plan_is_not_replayed_or_exposed_via_personal_memory(self):
        from mods.dlc.diplomats.client import DiplomatClient

        host = self.start(config(), {'zhou': idle_court, 'su': idle_diplomat, 'zhang': idle_diplomat})
        client = host.diplomat_clients[SU]
        leaked = '【周首辅面板】\n\n【国策规划】\n未公开的粮运改道。'
        client.state.replay.extend([
            {'turn': 0, 'messages': [{'role': 'user', 'content': leaked}]},
            {'turn': 1, 'messages': [{'role': 'user', 'content': '个人回执清点钱袋。'}]},
        ])
        client.state.history.extend([
            {'period': 0, 'text': leaked},
            {'period': 1, 'text': '个人回执清点钱袋。'},
        ])
        restored = DiplomatClient(client.cfg, client.to_save(), ui=host.ui)
        turn = DiplomatTurn(host.session, restored, SU, ZHOU)
        self.assertEqual([row['turn'] for row in restored.state.replay], [1])
        self.assertEqual(turn.query('memory'), [{'period': 1, 'context': '个人回执清点钱袋。'}])
        self.assertEqual(turn.query('memory', {'query': '粮运改道'}), [])
        self.assertEqual(restored.state.history[0]['text'], leaked)

    def test_legacy_external_diplomat_checkpoint_is_not_resumed_after_visibility_change(self):
        from hashlib import sha256
        import sys
        from uuid import uuid4

        from mods.dlc.diplomats.external import ExternalDiplomatAgent

        cfg = {'name': '苏秦', 'agent': 'codex', 'model': 'gpt-6.1-sol', 'agent_executable': sys.executable}
        agent = ExternalDiplomatAgent(cfg)
        legacy_settings = {key: agent.cfg.get(key) for key in
                           ('agent', 'model', 'agent_executable', 'reasoning_effort', 'max_steps', 'private_persona')}
        legacy_key = sha256(json.dumps(legacy_settings, sort_keys=True).encode()).hexdigest()
        past = {'checkpoint': {'config': legacy_key, 'workspace': str(uuid4()), 'transcript': {'size': 1}},
                'period': 12, 'generation': 0, 'conversation_id': str(uuid4())}
        record = agent.to_save()
        record['state']['history'].append(past)
        restored = ExternalDiplomatAgent(cfg, record=record)

        def exchange(*args, **kwargs):
            self.assertIsNone(restored._conversation)
            self.assertEqual(restored.history, [past])
            return {'conversation_id': str(uuid4()), 'response': '新会话'}

        with patch.object(restored, '_exchange', side_effect=exchange):
            reply_text, _ = restored.request(13, '处理个人行动', {}, [], Mock())
        self.assertEqual(reply_text, '新会话')
        self.assertEqual(restored.history[0], past)

    def test_local_gifts_reduce_pending_funding_and_outside_gifts_stay_separate(self):
        cfg = config()
        def court(*_):
            return reply(call('plan', 'plan', text='保障正常收支'), call('end', 'end_turn', summary='本回合国事完成'))

        host = self.start(cfg, {'zhou': court, **{name: lambda *_: reply(call('end', 'end_turn'))
                                               for name in ('su', 'zhang')}})
        visitor = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
        self.assertTrue(visitor.submit('request_funds', {'amount': 20, 'text': '准备外交行程'})['ok'])

        palace = host.player(ZHOU)
        treasury = host.world.resources.balance(ZHOU, 'native:gold')
        outside = host.player(QIN).submit('court', {'action': 'gift', 'diplomat': SU, 'amount': 8})
        self.assertTrue(outside['ok'])
        self.assertNotIn('funding_remaining', outside['data'])
        self.assertEqual(host.diplomat_call('read', SU)['funds']['amount'], 20)

        half = palace.submit('court', {'action': 'gift', 'diplomat': SU, 'amount': 7})
        self.assertTrue(half['ok'])
        self.assertEqual(half['data']['funding_remaining'], 13)
        self.assertEqual(palace.query('diplomat_status')['visitors'][0]['funds']['amount'], 13)
        self.assertEqual(host.world.resources.balance(ZHOU, 'native:gold'), treasury - 7)
        host.cycle()

        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            host = GameHost.load(path, cfg)
            palace = host.player(ZHOU)
            self.assertEqual(palace.query('diplomat_status')['visitors'][0]['funds']['amount'], 13)

        treasury = host.world.resources.balance(ZHOU, 'native:gold')
        excess = palace.submit('court', {'action': 'pay', 'diplomat': SU, 'amount': 20})
        self.assertFalse(excess['ok'])
        self.assertIn('只剩 13 金待付', excess['message'])
        self.assertEqual(host.world.resources.balance(ZHOU, 'native:gold'), treasury)

        rest = palace.submit('court', {'action': 'pay', 'diplomat': SU, 'amount': 13})
        self.assertTrue(rest['ok'])
        self.assertEqual(rest['data']['funding_remaining'], 0)
        self.assertIsNone(host.diplomat_call('read', SU)['funds'])
        self.assertEqual(host.diplomat_call('read', SU)['gold'], 228)
        self.assertEqual(host.world.resources.balance(ZHOU, 'native:gold'), treasury - 13)

    def test_monarch_gift_pays_the_request_and_is_reported_to_minister(self):
        for endpoint_fault in (False, True):
            with self.subTest(endpoint_fault=endpoint_fault):
                spoke = set()
                handoffs = []
                court_gifts = []

                def minister(messages, tools):
                    period = host.clock()
                    if period not in spoke:
                        spoke.add(period)
                        return reply(call('ask', 'ask_monarch', reason='请君主定国策与经费'))
                    if period == 1 and not handoffs:
                        handoffs.append(next(row['content'] for row in reversed(messages) if row.get('tool_call_id')=='ask'))
                        return reply(call('repeat', 'court', action='pay', diplomat=SU, amount=20),
                                     call('end', 'end_turn', summary='按有效国策继续办事。'))
                    return reply(call('end', 'end_turn', summary='本期国事已经结束。'))

                def king(messages, tools):
                    if host.clock() == 1:
                        gift = next((row['content'] for row in reversed(messages) if row.get('tool_call_id')=='gift'), None)
                        if gift is None:
                            return reply(call('gift', 'court', action='gift', diplomat=SU, amount=20))
                        self.assertIn('已将20金赠给苏秦，钱已到账', observer.path.read_text())
                        court_gifts.append(gift)
                        if endpoint_fault:
                            raise EndpointError('模拟议事请求失败', status_code=403)
                    return reply(*policy_calls('plan'),call('delegate','hand_back',summary='请按国策执行'))

                def visitor(messages, tools):
                    if host.clock() == 0:
                        return reply(call('funds', 'request_funds', amount=20, text='外交经费'),
                                     call('end', 'end_turn'))
                    return reply(call('end', 'end_turn'))

                host = self.start(config(ministers=True), {'zhou': minister, 'king': king, 'su': visitor,
                                  'zhang': lambda *_: reply(call('end', 'end_turn'))})
                host.cycle()
                self.assertEqual(host.diplomat_call('read', SU)['funds']['amount'], 20)
                directory = self.enterContext(TemporaryDirectory())
                observer = Observer(host, Path(directory) / 'journal.md')
                with patch('mp_run.CONSOLE', Mock(panel_on=True, queue=Queue())):
                    host.cycle(on_result=observer.result, on_model=observer.model_event)
                self.assertEqual(len(handoffs), 1)
                self.assertEqual(len(court_gifts), 1)
                for text in (handoffs[0], court_gifts[0]):
                    self.assertIn('已将20金赠给苏秦，钱已到账', text)
                    self.assertIn('原请款，已付清', text)
                self.assertIn('君主在本次议事已完成以下赠金', handoffs[0])
                visitor_state = host.diplomat_call('read', SU)
                self.assertIsNone(visitor_state['funds'])
                self.assertEqual(visitor_state['gold'], 220)
                self.assertEqual([row['amount'] for row in visitor_state['inbox'] if row['kind']=='gift'], [20])
                payments = [row for row in host.audit if row['action']=='court' and row['actor']==ZHOU]
                gift, duplicate = (row['receipt'] for row in payments)
                self.assertTrue(gift['ok'])
                self.assertFalse(duplicate['ok'])
                self.assertIn('没有待支付的请款', duplicate['message'])

    def test_costs_use_completed_town_halls_and_character_blocks(self):
        sites = [SimpleNamespace(id=i, owner=actor, position=point)
                 for i, actor, point in ((1, ZHOU, (0, 0)), (2, ZHOU, (2, 4)), (3, QIN, (8, 8)), (4, QIN, (20, 20)))]
        buildings = [SimpleNamespace(site=i, kind='native:town-hall', remaining=4 if i == 4 else 0)
                     for i in range(1, 5)]
        self.assertEqual(town_centers(SimpleNamespace(sites=sites, instances=buildings)),
                         {ZHOU: (1, 2), QIN: (8, 8)})
        self.assertEqual([letter_fee('字' * count) for count in (1, 49, 50, 51, 100, 101)], [1, 1, 1, 2, 2, 3])

    def test_config_checks_zhou_individual_models_and_dlc_toggle(self):
        cfg = config()
        self.assertNotIn('court', GameHost.prepare({'nations': cfg['nations']}).runtime.tools)
        with self.assertRaisesRegex(ConfigError, '周王室'):
            GameHost.prepare({**cfg, 'nations': cfg['nations'][1:]})
        with self.assertRaisesRegex(ConfigError, '至少需要四个'):
            GameHost.new({**cfg, 'nations': cfg['nations'][:3]})
        with self.assertRaisesRegex(ConfigError, '启用'):
            GameHost.prepare({**cfg, 'dlc': []})
        del cfg['diplomats'][1]['api_key']
        with self.assertRaisesRegex(ConfigError, r'diplomats\[1\]'):
            require_ready(GameHost.prepare(cfg))
        cfg['diplomats'] = [{'name': f'谋士 {i}', **profile(str(i))} for i in range(55)]
        self.assertEqual(len(GameHost.prepare(cfg).data['diplomats']), 55)

    def test_travel_letters_and_funds_stay_private_and_conserve_gold(self):
        cfg = config()
        def plan(*_):
            return reply(call('plan', 'plan', text='先通商发展，再筹防务。'), call('end', 'end_turn', summary='朝廷结束当前国事。'))
        host = self.start(cfg, {name: plan for name in ('zhou', 'su', 'zhang')})
        self.assertEqual(host.actors(), (ZHOU, QIN, CHU, QI))
        self.assertEqual(len(host.world.nations.sites(ZHOU)), 5)
        self.assertEqual(host.diplomat_call('read', SU)['host'], ZHOU)
        turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
        self.assertEqual(set(TOOLS),
                         {'query', 'write_letter', 'request_funds', 'request_audience', 'request_meeting',
                          'donate', 'buy_report', 'travel', 'end_turn'})
        stock = host.world.resources.balance(ZHOU, 'native:gold')
        self.assertTrue(turn.submit('donate', {'amount': 6})['ok'])
        self.assertEqual(host.world.resources.balance(ZHOU, 'native:gold'), stock + 6)
        self.assertTrue(turn.submit('request_funds', {'amount': 12, 'text': '协助筹粮'})['ok'])
        self.assertFalse(turn.submit('request_funds', {'amount': 13, 'text': '重复'})['ok'])
        self.assertNotIn('propose_reform', turn.tools)
        self.assertFalse(turn.submit('propose_reform', {'text': '先核对电力再投产'})['ok'])
        letter = turn.submit('write_letter', {'target': QIN, 'text': '十' * 10})
        self.assertTrue(letter['ok'], letter)
        self.assertEqual(letter['data']['arrival'], 1)
        outgoing = {'target':QIN,'text':'十' * 10}
        model_receipt = turn.client.ui.receipt(letter,outgoing)
        terminal_receipt = host.ui.console.receipt_body('write_letter',outgoing,letter,SU)
        self.assertIn('预计第1回合送达',model_receipt)
        self.assertIn('花费1金',model_receipt)
        self.assertNotIn(outgoing['text'],model_receipt)
        self.assertIn(outgoing['text'],terminal_receipt)
        self.assertEqual(letter['data']['message']['text'],outgoing['text'])
        self.assertFalse(host.player(QIN).query('intel', {'kind': 'diplomat-letter'}))
        self.assertFalse(any(e['kind'] == 'diplomat-letter' for e in host.player(QIN).query('news')))
        self.assertFalse(any(e['kind'] == 'diplomat-funds' for e in host.player(QIN).query('news')))
        self.assertFalse(any(e['kind'] == 'diplomat-reform' for e in host.player(ZHOU).query('news')))
        self.assertFalse(host.player(QIN).submit('court', {'action': 'pay', 'diplomat': SU, 'amount': 12})['ok'])
        self.assertFalse(host.player(ZHOU).submit('court', {'action': 'pay', 'diplomat': SU, 'amount': stock + 7})['ok'])
        self.assertTrue(host.player(ZHOU).submit('court', {'action': 'pay', 'diplomat': SU, 'amount': 12})['ok'])
        self.assertEqual(host.world.resources.balance(ZHOU, 'native:gold'), stock - 6)
        self.assertFalse(turn.submit('query', {'panel': 'memory_search', 'arguments': {'query': 'secret'}})['ok'])
        self.assertFalse(turn.submit('military', {'action': 'move'})['ok'])
        host.send(ZHOU, '只在朝廷信箱里可见的书信')
        secret = '原定秘密开通军需路线，再转移朝廷储备。'
        self.assertTrue(host.player(ZHOU).submit('plan', {'text': secret})['ok'])
        snapshot = turn.submit('query', {'panel': 'host'})['data']
        self.assertNotIn(secret, snapshot)
        self.assertNotIn('【国策规划】', snapshot)
        self.assertEqual(host.player(ZHOU).query('government')['plan']['text'], secret)
        self.assertIn('【周首辅面板 · 第 0 回合当下】', snapshot)
        self.assertIn(f'周国库现有{stock - 6}金', snapshot)
        self.assertIn('【军需面板', snapshot)
        self.assertNotIn('只在朝廷信箱里可见的书信', snapshot)
        self.assertNotIn('个人面板', snapshot)
        for panel in ('government', '政权', 'plan', '国策', 'action_log', 'control_history', 'monarch_history',
                      'intel', 'player_state', 'report', 'map_knowledge'):
            self.assertFalse(turn.submit('query', {'panel': panel})['ok'])
        self.assertFalse(turn.submit('action_log', {})['ok'])
        self.assertFalse(turn.submit('monarch_history', {})['ok'])
        self.assertFalse(turn.submit('query', {'panel': 'host', 'arguments': {'target': QIN}})['ok'])
        quote = turn.submit('query', {'panel': 'travel_quote', 'arguments': {'target': QIN}})['data']
        self.assertEqual(quote['gold'], 200 - 6 - 1 + 12)
        distance = quote['distance']
        self.assertGreater(distance, 0)
        route = {'distance': distance, 'fee': 3 * distance, 'walk_turns': (distance + 1) // 2}
        self.assertEqual({key: quote[key] for key in route}, route)
        self.assertTrue(quote['can_pay'])
        self.assertEqual(turn.observe()['facts']['routes'][QIN], {'name': '秦', **route})
        self.assertTrue(turn.submit('travel', {'target': QIN, 'mode': 'walk'})['ok'])
        self.assertEqual(host.diplomat_call('read', SU)['gold'], quote['gold'])
        self.assertFalse(turn.submit('donate', {'amount': 1})['ok'])
        self.assertIsNone(host.diplomat_call('read', SU)['host'])
        host.cycle()
        mail, = host.player(QIN).query('intel', {'kind': 'diplomat-letter'})
        self.assertEqual((mail['sampled'], mail['payload']), (1, {'sender': '苏秦', 'text': '十' * 10}))

    def test_carriage_or_walking_are_two_explicit_choices(self):
        host=self.start(config(),idle_handlers())
        su=DiplomatTurn(host.session,host.diplomat_clients[SU],SU,ZHOU)
        zhang=DiplomatTurn(host.session,host.diplomat_clients[ZHANG],ZHANG,ZHOU)
        for args in ({'target':QIN},{'target':QIN,'mode':'fly'}):
            bad=su.submit('travel',args)
            self.assertFalse(bad['ok'],args)
            self.assertFalse(su.ended)
        quote=host.diplomat_call('quote',SU,QIN)
        self.assertEqual(quote['fee'],3*quote['distance'])
        self.assertTrue(quote['can_pay'])
        paid=su.submit('travel',{'target':QIN,'mode':'paid'})
        self.assertTrue(paid['ok'],paid)
        data=paid['data']
        self.assertEqual((data['mode'],data['fee'],data['arrival'],data['gold']),
                         ('paid',quote['fee'],0,quote['gold']-quote['fee']))
        row=host.diplomat_call('read',SU)
        self.assertEqual(row['host'],QIN)
        self.assertIsNone(row['journey'])
        self.assertEqual(row['gold'],quote['gold']-quote['fee'])
        self.assertEqual(row['history'][-1]['action'],'travel')
        # A wealthy diplomat may still choose the free walking option.
        before=host.diplomat_call('read',ZHANG)['gold']
        walked=zhang.submit('travel',{'target':QIN,'mode':'walk'})
        self.assertTrue(walked['ok'],walked)
        wd=walked['data']
        self.assertEqual((wd['mode'],wd['fee'],wd['arrival']),('walk',0,host.clock()+quote['walk_turns']))
        zrow=host.diplomat_call('read',ZHANG)
        self.assertIsNone(zrow['host'])
        self.assertEqual(zrow['gold'],before)
        self.assertEqual(zrow['journey']['arrival'],wd['arrival'])
        self.assertEqual(zrow['history'][-1]['action'],'walk')
        # With insufficient gold, carriage is refused but walking remains available.
        poor=config(); poor['diplomats'][0]['start_gold']=1
        host=self.start(poor,idle_handlers())
        su=DiplomatTurn(host.session,host.diplomat_clients[SU],SU,ZHOU)
        quote=host.diplomat_call('quote',SU,QIN)
        self.assertFalse(quote['can_pay'])
        denied=su.submit('travel',{'target':QIN,'mode':'paid'})
        self.assertFalse(denied['ok'])
        self.assertIn('mode=walk',denied['message'])
        self.assertEqual(host.diplomat_call('read',SU)['gold'],1)
        self.assertTrue(su.submit('travel',{'target':QIN,'mode':'walk'})['ok'])
        self.assertEqual(host.diplomat_call('read',SU)['gold'],1)

    def test_memory_panel_defaults_to_recent_personal_excerpts(self):
        cfg = config()
        host = self.start(cfg, {
            'zhou':lambda *_:reply(),
            'zhang':lambda *_:reply(),
            'su':lambda *_:reply(call('recall','query',panel='memory'),call('stop','end_turn')),
        })
        client = host.diplomat_clients[SU]
        turn = DiplomatTurn(host.session,client,SU,ZHOU)
        self.assertEqual(turn.submit('query',{'panel':'memory'})['data'],[])
        personal = '国书见证'
        client.state.history = [{'period':0,'text':'旧' * 700 + personal}]
        host.diplomat_clients[ZHANG].state.history = [{'period':0,'text':'别人私下的见闻'}]
        recent = turn.submit('query',{'panel':'memory'})
        self.assertTrue(recent['ok'],recent)
        self.assertEqual(len(recent['data']),1)
        self.assertLessEqual(len(recent['data'][0]['context']),600)
        self.assertTrue(recent['data'][0]['context'].endswith(personal))
        matching = turn.submit('query',{'panel':'memory','arguments':{'query':personal,'limit':1}})
        self.assertEqual(matching['data'][0]['matched'],[personal])
        unrelated = turn.submit('query',{'panel':'memory','arguments':{'query':'别人私下的见闻'}})
        self.assertTrue(unrelated['ok'])
        self.assertEqual(unrelated['data'],[])
        for args in ({'limit':0},{'query':' '},{'keyword':personal}):
            self.assertFalse(turn.submit('query',{'panel':'memory','arguments':args})['ok'])
        self.assertTrue(all(r['ok'] for r in client.play(turn)))
        self.assertEqual(client.state.history[0]['text'].count(personal),1)
        result = next(row['content'] for row in client.state.replay[-1]['messages']
                      if row.get('tool_call_id')=='recall')
        self.assertIn(personal,result)

    def test_court_normalizes_role_labels_and_rejects_a_conflicting_decline(self):
        cfg = config(ministers=True)
        host = self.start(cfg, {key:lambda *_:reply() for key in ('su','zhang','zhou','king')})
        su = DiplomatTurn(host.session,host.diplomat_clients[SU],SU,ZHOU)
        self.assertTrue(su.submit('request_audience',{'role':' 君主 ','text':'请为国定策'})['ok'])
        player = host.player(ZHOU)
        wrong = player.submit('court',{'action':'decline','diplomat':SU,'role':'首辅'})
        self.assertEqual(wrong['code'],'audience_role')
        self.assertEqual(host.requested_audience(ZHOU,SU)['role'],'monarch')
        correct = player.submit('court',{'action':'decline','diplomat':SU,'role':' MONARCH '})
        self.assertTrue(correct['ok'], correct)
        self.assertIsNone(host.requested_audience(ZHOU,SU))

    def test_approved_monarch_audience_precedes_policy_and_resumes_minister(self):
        cfg = config(ministers=True)
        trace = []
        console = Mock(panel_on=True, queue=Queue())
        policy_written = False
        su_calls = zhang_calls = king_audiences = 0

        def check_counts(messages, round_number, other_left):
            notice = json.loads(messages[-1]['content'])['meeting']
            self.assertEqual((notice['round'], notice['round_limit']), (round_number, 5))
            self.assertEqual((notice['your_remaining_including_this'],
                              notice['your_remaining_after_this'], notice['other_remaining']),
                             (6 - round_number, 5 - round_number, other_left))
            self.assertIn(f'第 {round_number}/5 轮', notice['message'])
            self.assertIn(f'对方还可发言 {other_left} 次', notice['message'])

        def check_footer(speaker, number):
            panel = console.set_panel.call_args.kwargs
            self.assertIn(f'第 {number}/5 轮', panel['head'])
            self.assertIn(f'个人调用 {number}/20', panel['head'])
            self.assertIn(f'{speaker}正在发言', panel['note'])

        def minister(messages, tools):
            trace.append('minister')
            if not policy_written:
                return reply(call('ask', 'ask_monarch', reason='先定开局国策'))
            return reply(call('accept', 'court', action='accept', diplomat=SU),
                         call('end', 'end_turn', summary='已经完成本期政务，现在安排接见。'))

        monarch_transcripts = []
        court_boards = []
        audience_requests = {"court": [], "visitor": []}

        def check_prefix(role, messages):
            previous = audience_requests[role]
            self.assertEqual(previous, messages[:len(previous)])
            audience_requests[role] = deepcopy(messages)

        def king(messages, tools):
            nonlocal policy_written, king_audiences
            if 'end_audience' not in tools:
                trace.append('king-policy')
                if policy_written:
                    self.assertIn('把预算收拢', json.dumps(messages, ensure_ascii=False))
                policy_written = True
                return reply(*policy_calls(),call('delegate','hand_back',summary='请按国策执行'))
            trace.append('king-audience')
            king_audiences += 1
            check_counts(messages, king_audiences, 5 - king_audiences)
            check_footer('周君主', king_audiences)
            last = console.write.call_args.args[0]
            self.assertIn(f'🗣 【密谈 {king_audiences}/5】苏秦（纵横家）', last)
            self.assertIn('把预算收拢到一项可查验的改革。', last)
            check_prefix('court', messages)
            entries = transcript_entries(messages)
            self.assertEqual(len(entries), king_audiences)
            self.assertIn('把预算收拢', entries[-1]['text'])
            if monarch_transcripts:
                self.assertEqual(entries[:-1], monarch_transcripts[-1])
            monarch_transcripts.append(entries)
            board = next(m['content'] for m in messages if (m.get('content') or '').startswith('[0] '))
            self.assertIn(POLICY['direction'], board)
            self.assertIn('【军需面板', board)
            court_boards.append(board)
            self.assertEqual(board, court_boards[0])
            changes = json.loads(messages[-1]['content']).get('panel_changes', [])
            if king_audiences == 1:
                self.assertEqual(changes, [])
            current = current_panels(messages)
            self.assertLess(len(json.dumps(changes,ensure_ascii=False)),len(board))
            self.assertIn(f'周国库现有{initial_treasury - (3 if king_audiences > 1 else 0)}金', current)
            self.assertNotIn('个人面板', board)
            self.assertNotIn('头衔', messages[0]['content'])
            self.assertNotIn('只给周朝廷读的信', board)
            return speech(text='这一项确有收益。', award=3 if king_audiences == 1 else 0)

        def su(messages, tools):
            nonlocal su_calls
            su_calls += 1
            check_counts(messages, su_calls, 6 - su_calls)
            check_footer('苏秦（纵横家）', su_calls)
            trace.append('su-audience')
            self.assertEqual(tools, ['speak', 'end_audience', 'review_audience'])
            check_prefix('visitor', messages)
            self.assertIn('speak', messages[0]['content'])
            self.assertEqual(json.loads(messages[-1]['content'])['meeting']['call'], su_calls)
            self.assertEqual(json.loads(messages[-1]['content'])['meeting']['calls_left'], 20-su_calls)
            self.assertNotIn('academic_title', json.loads(messages[2]['content'])['facts'])
            board, personal = current_panels(messages).split('【苏秦个人面板', 1)
            personal = '【苏秦个人面板' + personal
            opening = board.split('\n\n', 1)[0]
            self.assertTrue(opening.startswith('现在是第 0 回合，你在周，周君主已同意你的请见'))
            self.assertIn('密谈占用一天，你本回合的独立活动将跳过。现在请发言。', opening)
            self.assertIn(POLICY['direction'], board)
            self.assertIn(f'周国库现有{initial_treasury - (3 if su_calls > 1 else 0)}金', board)
            self.assertIn('按现有设施满负荷运转估算', board)
            self.assertIn('2装备', board)
            inputs = next(line for line in board.splitlines() if line.startswith('生产每回合满负荷用料'))
            self.assertIn('矿石', inputs)
            self.assertNotIn('补给', inputs)
            self.assertNotIn('装备', inputs)
            self.assertIn('合计补给：需求0.5', board)
            self.assertNotIn('只给周朝廷读的信', board)
            self.assertIn('【苏秦个人面板', personal)
            self.assertIn(f'你个人的钱袋现在有{203 if su_calls > 1 else 200}金', personal)
            if su_calls > 1:
                self.assertIn('收到周支付的3金', personal)
                self.assertIn('苏秦 获得本国国库支付的 3 金', observer.path.read_text())
            return speech(text='把预算收拢到一项可查验的改革。')

        def zhang(messages, tools):
            nonlocal zhang_calls
            zhang_calls += 1
            trace.append('zhang-turn')
            self.assertEqual(set(tools), set(LIBRARY_TOOLS))
            return reply(call('letter', 'write_letter', target=QIN, text='核对边情'),
                         call('end', 'end_turn', summary='另约秦国'))

        host = self.start(cfg, {'zhou': minister, 'king': king, 'su': su, 'zhang': zhang})
        self.assertIsNot(host.diplomat_clients[SU].state, host.diplomat_clients[ZHANG].state)
        initial_treasury = host.world.resources.balance(ZHOU, 'native:gold')
        site = next(site for site in host.world.buildings.snapshot().sites if site.owner == ZHOU)
        host.world.buildings.seed(site.id, 'native:equipment-factory')
        unit = host.world.units.spawn(ZHOU, 'native:infantry', *site.position)
        unit.take_damage(40)
        host.send(ZHOU, '只给周朝廷读的信')
        turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
        self.assertTrue(turn.submit('request_audience', {'role': 'monarch', 'text': '欲谈当期国策'})['ok'])
        with TemporaryDirectory() as directory, patch('mp_run.CONSOLE', console):
            observer = Observer(host, Path(directory) / 'journal.md')
            results = host.cycle(on_model=observer.model_event)
            speeches = [entry.args[0] for entry in console.write.call_args_list
                        if entry.args[0].startswith('🗣 【密谈 ')]
            self.assertEqual(len(speeches), 10)
            self.assertIn('🗣 【密谈 5/5】周君主', speeches[-1])
            observer.events(period=0)
            journal = observer.path.read_text()
            self.assertEqual(journal.count('苏秦 获得本国国库支付的 3 金'), 1)
            self.assertNotIn('把预算收拢', journal)
        self.assertTrue(any(r['actor'] == ZHOU and r['action'] == 'end_turn' and r['ok'] for r in results))
        self.assertEqual((su_calls, king_audiences, zhang_calls), (5, 5, 1))
        self.assertEqual(trace[:4], ['minister', 'king-policy', 'minister', 'su-audience'])
        self.assertEqual(trace[-2], 'king-policy')
        self.assertEqual(host.clients[ZHOU].requests, [0, 0, None])
        news = host.player(ZHOU).query('news')
        self.assertNotIn('这一项确有收益', json.dumps(news, ensure_ascii=False))
        self.assertNotIn('把预算收拢', json.dumps(news, ensure_ascii=False))
        self.assertEqual(trace[-1], 'zhang-turn')
        su_row = host.diplomat_call('read', SU)
        self.assertEqual(su_row['gold'], 203)
        self.assertEqual(len(su_row['history'][-1]['turns']), 10)
        self.assertTrue(any(e['kind'] == 'diplomat-audience-ended' for e in host.player(ZHOU).query('news')))
        with TemporaryDirectory() as directory:
            save = Path(directory) / 'session.json'
            host.save(save)
            before = json.loads(save.read_text())
            resumed = GameHost.load(save, cfg)
            self.assertEqual(resumed.to_save(), before)
            changed = deepcopy(cfg)
            changed['diplomats'].pop()
            with self.assertRaisesRegex(SaveFormatError, '名单'):
                GameHost.load(save, changed)

    def test_parallel_footer_shows_only_global_progress_models_and_usage(self):
        host = self.start(config(ministers=True),
                          {name: lambda *_: reply() for name in ('zhou', 'king', 'su', 'zhang')})
        host.clients[ZHOU].state.usage = {'hit': 100, 'miss': 100, 'out_tokens': 20}
        host.clients[ZHOU].monarch.state.usage = {'hit': 0, 'miss': 100, 'out_tokens': 10}
        host.diplomat_clients[SU].state.usage = {'hit': 100, 'miss': 0, 'out_tokens': 5}
        console = Mock(panel_on=True)
        with TemporaryDirectory() as directory, patch('mp_run.CONSOLE', console):
            observer = Observer(host, Path(directory) / 'journal.md', ordered_turns=True)
            observer.parallel_progress(3)
            footer = console.set_panel.call_args.kwargs['head']
            self.assertIn('未完成 3 国 · 全局缓存命中率 50.0% · 输入 400 tokens · 输出 35 tokens', footer)
            self.assertIn('周 首辅 zhou / 君主 king', footer)
            self.assertIn('秦、楚、齐 规则 AI', footer)
            fields = {'period': 1, 'round': 1, 'limit': 5, 'speaker': '周君主',
                      'court': '周君主', 'visitor': '苏秦（纵横家）'}
            observer.model_event(ZHOU, 'audience', {**fields, 'stage': 'waiting'})
            observer.model_event(ZHOU, 'audience', {**fields, 'stage': 'spoken', 'text': '请问有何见解。'})
            observer.model_event(ZHOU, 'audience', {**fields, 'stage': 'close'})
            console.write.assert_called_once()
            self.assertIn('🗣 【密谈 1/5】周君主', console.write.call_args.args[0])
            self.assertIn('请问有何见解。', console.write.call_args.args[0])
            console.set_panel.assert_called_once()
            console.clear_panel.assert_not_called()

    def test_observer_displays_diplomat_calls_and_logs_full_receipts(self):
        cfg = {**config(), 'planning_workers': 4}
        letter = '请核对边市常价。' * 120 + '此为函件最后一句。'
        speech = '我已查清钱袋余额。'
        thought = '先核对余额，再寄信。'
        home_plan = '修好周室电网。'
        destination_plan = '从秦国秘密调兵，等待时机发动进攻。'
        calls = 0

        def palace(*_):
            return reply(call('plan', 'plan', text=home_plan),
                         call('end', 'end_turn', summary='周室今日国事完毕。'))

        def su(*_):
            nonlocal calls
            calls += 1
            if calls == 1:
                return {**reply(call('cash', 'query', panel='state'),
                                call('letter', 'write_letter', target=QIN, text=letter)),
                        'content': speech, 'reasoning_content': thought}
            return reply(call('end', 'end_turn', summary='下回合等待秦国回信。'))

        host = self.start(cfg, {'zhou': palace, 'su': su,
                                'zhang': lambda *_: reply(call('go', 'travel', target=QIN, mode='walk'))})
        self.assertTrue(host.player(QIN).submit('plan', {'text': destination_plan})['ok'])
        console = Mock(panel_on=True, queue=Queue())
        with TemporaryDirectory() as directory, patch('mp_run.CONSOLE', console):
            observer = Observer(host, Path(directory) / 'journal.md', ordered_turns=True)
            host.cycle(watch_diplomats=True, on_result=observer.result, emit=observer.model_output,
                       head=observer.context_head, on_call=observer.on_call, on_model=observer.model_event,
                       on_actor_done=observer.end_ordered_actor)
            terminal = '\n'.join(entry.args[0] for entry in console.write.call_args_list)
            journal = observer.path.read_text()
            for text in (terminal, journal):
                self.assertLess(text.index('✓ 周 行动结束'), text.index('第 0 回合 · 苏秦（驻周） 行动'))
                self.assertNotIn(r'\n', text.splitlines())
                first_call = '◈ [纵横家] 苏秦 第 1 次调用'
                query_receipt = '[纵横家] [0·行动] 苏秦 ◇ query panel=state'
                self.assertLess(text.index('🗣 [纵横家] 苏秦 ' + speech), text.index(first_call))
                self.assertLess(text.index(first_call), text.index(query_receipt))
                self.assertIn('[纵横家] [0·行动] 苏秦 ◇ 写信 目标=秦', text)
                self.assertIn('回合小结：下回合等待秦国回信。', text)
                self.assertLess(text.index('✓ 苏秦 行动结束'), text.index('第 0 回合 · 张仪（驻周） 行动'))
                self.assertIn('[纵横家] [0·行动] 张仪 ◇ 前往一国 目标=秦', text)
            self.assertIn('个人钱袋有200金', journal)
            replay = str(host.diplomat_clients[ZHANG].state.replay)
            self.assertIn('周首辅面板 · 第 0 回合当下', replay)
            self.assertNotIn('秦首辅面板 · 第 0 回合当下', replay)
            self.assertNotIn(home_plan, replay)
            self.assertNotIn(destination_plan, replay)
            self.assertNotIn('秦首辅面板 · 第 0 回合当下', journal)
            identity = '[纵横家] 苏秦 · 模型 su · 协议 OpenAI Chat Completions'
            self.assertIn(identity, journal)
            self.assertNotIn(identity, terminal)
            context = observer.model_contexts[SU]
            with (patch('mp_run.CONSOLE', Mock(panel_on=True)) as serial_console,
                  patch.object(host.session, 'clock', return_value=context['period'])):
                observer.ordered_turns = False
                observer.show_model_context(SU, context, journal=False)
                self.assertIn(identity, serial_console.set_panel.call_args.kwargs['head'])
                serial_console.write.assert_not_called()
            self.assertNotIn('此为函件最后一句。', terminal)
            self.assertIn('此为函件最后一句。', journal)
            self.assertIn('💭 [纵横家] 苏秦 ' + thought, observer.thoughts.read_text())
            self.assertNotIn(thought, journal)
            self.assertNotIn('【纵横家】苏秦 ·', journal)

    def test_diplomat_references_quotes_and_court_errors_use_canonical_targets(self):
        cfg = config(ministers=True)
        zhang_id = 'diplomat:zhang-yi'
        cfg['diplomats'][1]['id'] = zhang_id
        cfg['diplomats'].append({'id': 'diplomat:qin-advisor', 'name': '秦', **profile('advisor')})

        def minister(*_):
            return reply(call('ask', 'ask_monarch', reason='制定国策'),
                         call('end', 'end_turn', summary='周室本回合已完成国事。'))

        def idle(messages, tools):
            if 'decide_invitation' in tools:
                return reply(call('refuse', 'decide_invitation', accept=False))
            return reply(call('end', 'end_turn'))

        host = self.start(cfg, {'zhou': minister, 'king': lambda *_: reply(*policy_calls(),call('delegate','hand_back',summary='请按国策执行')),
                                'zhang': idle, 'su': idle, 'advisor': idle})
        palace = host.player(ZHOU)
        params = {'panel': 'quote', 'action': 'letter', 'text': '  ' + '字' * 10 + '  '}
        balance = host.world.resources.balance(ZHOU, 'native:gold')
        for target in ('张仪', 'zhang-yi', 'Zhang_Yi', '张仪（diplomat:zhang-yi）', 'DIPLOMAT/zhang yi'):
            result = palace.submit('query', {**params, 'target': target})
            self.assertTrue(result['ok'], result)
            quote = result['data']
            self.assertEqual((quote['target'], quote['length'], quote['fee'], quote['cash'], quote['arrival']),
                             (zhang_id, 10, 1, balance, 0))
            rendered = host.ui.console.action(0, ZHOU, 'query', {**params, 'target': target}, result,
                                              {ZHOU: '周', zhang_id: '张仪'})
            self.assertIn('张仪（diplomat:zhang-yi）', rendered)
            self.assertIn('court(action=letter)', rendered)
        self.assertEqual(host.world.resources.balance(ZHOU, 'native:gold'), balance)
        ambiguous = palace.submit('query', {**params, 'target': '秦'})
        self.assertFalse(ambiguous['ok'], ambiguous)
        self.assertIn('scenario:qin', ambiguous['message'])
        self.assertIn('diplomat:qin-advisor', ambiguous['message'])
        ordinary = palace.submit('query', {**params, 'target': QIN})
        self.assertEqual(ordinary['data']['target'], QIN)
        self.assertNotIn('send_with', ordinary['data'])

        status = palace.submit('query', {'panel': 'diplomat_status'})
        rendered = host.ui.console.action(0, ZHOU, 'query', {'panel': 'diplomat_status'}, status,
                                          {ZHOU: '周', zhang_id: '张仪', SU: '苏秦'})
        self.assertIn('张仪（diplomat:zhang-yi）', rendered)
        self.assertLess(rendered.index('本国访客'), rendered.index('可通信名录'))

        letter = palace.submit('court', {'action': 'letter', 'diplomat': '张仪', 'text': '字' * 10})
        self.assertTrue(letter['ok'], letter)
        self.assertEqual((letter['data']['diplomat'], letter['data']['fee']), (zhang_id, 1))
        spy = palace.submit('intelligence', {'action': 'spy', 'target': 'Zhang Yi'})
        self.assertTrue(spy['ok'], spy)
        self.assertEqual(spy['data']['diplomat'], zhang_id)
        host.cycle()

        palace = host.player(ZHOU)
        unknown = palace.court_as_monarch({'action': 'invite', 'diplomat': 'diplomat:zhang-no'})
        self.assertFalse(unknown['ok'])
        self.assertIn('diplomat_status 的 contacts', unknown['message'])
        self.assertIn(zhang_id, unknown['message'])
        guest = DiplomatTurn(host.session, host.diplomat_clients[zhang_id], zhang_id, ZHOU)
        self.assertTrue(guest.submit('request_audience', {'role': 'minister', 'text': '想核实行情'})['ok'])
        pending = palace.court_as_monarch({'action': 'invite', 'diplomat': '张仪'})
        self.assertFalse(pending['ok'])
        self.assertIn('请由首辅用 court(action=accept)', pending['message'])
        self.assertTrue(palace.submit('court', {'action': 'decline', 'diplomat': '张仪'})['ok'])
        summon = palace.court_as_monarch({'action': 'invite', 'diplomat': 'zhang-yi'})
        self.assertTrue(summon['ok'], summon)
        self.assertEqual((summon['data']['diplomat'], summon['data']['role'], summon['data']['meeting']),
                         (zhang_id, 'monarch', 'declined'))

    def test_court_payment_does_not_use_the_peace_reparations_label(self):
        host = self.start(config(), {name: lambda *_: reply() for name in ('zhou', 'su', 'zhang')})
        turn = DiplomatTurn(host.session, host.diplomat_clients[ZHANG], ZHANG, ZHOU)
        self.assertTrue(turn.submit('travel', {'target': QIN, 'mode': 'walk'})['ok'])
        balance = host.world.resources.balance(ZHOU, 'native:gold')
        args = {'action': 'pay', 'diplomat': ZHANG, 'amount': 30}
        receipt = host.player(ZHOU).submit('court', args)
        rendered = host.ui.console.action(0, ZHOU, 'court', args, receipt, {ZHOU: '周', ZHANG: '张仪'})
        self.assertIn('支付资助 张仪 30金 → ❌ 该纵横家目前不在本国', rendered)
        self.assertNotIn('本方赔款', rendered)
        self.assertEqual(host.ui.console.label('content', 'pay'), '本方赔款')
        self.assertEqual(host.world.resources.balance(ZHOU, 'native:gold'), balance)

    def test_request_acceptance_travel_ends_slot_even_if_destination_acts_later(self):
        cfg = config()
        invocations = []
        def court(messages, tools):
            if 'end_audience' in tools:
                invocations.append('court-audience')
                notice = json.loads(messages[-1]['content'])['meeting']
                self.assertEqual((notice['your_remaining_including_this'],
                                  notice['your_remaining_after_this'], notice['other_remaining']), (1, 0, 0))
                self.assertIn('对方已请求结束', notice['message'])
                return speech(text='愿闻其详。')
            return reply(call('policy', 'plan', text='整顿国库'), call('accept', 'court', action='accept', diplomat=SU),
                         call('end', 'end_turn', summary='今日国事已办完。'))
        def su(messages, tools):
            if 'end_audience' in tools:
                invocations.append('su-audience')
                return speech(text='可整治荒废市政。', done=True)
            for message in messages:
                if message.get('tool_call_id') == 'audience':
                    self.assertIn('请见君主的请求，正在等待朝廷答复', message['content'])
                    self.assertIn('最早在下回合（第 1 回合）处理', message['content'])
                    self.assertIn('请留在本国耐心等候，离境会让这份申请失效', message['content'])
                    self.assertNotIn('accepted', message['content'])
                    return reply(call('end', 'end_turn'))
            invocations.append('su-normal')
            return reply(call('audience', 'request_audience', role='monarch', text='欲献治国之策'))
        def zhang(messages, tools):
            invocations.append('zhang')
            return reply(call('travel', 'travel', target=QIN, mode='walk'))
        host = self.start(cfg, {'zhou': court, 'su': su, 'zhang': zhang})
        with TemporaryDirectory() as directory, patch('mp_run.CONSOLE', None):
            observer = Observer(host, Path(directory) / 'journal.md')
            with patch('mp_run.echo_line'):
                host.cycle(watch_diplomats=True, on_model=observer.model_event)
            text = observer.path.read_text()
            self.assertIn('请见君主的请求，正在等待朝廷答复', text)
            self.assertIn('最早在下回合（第 1 回合）处理', text)
            self.assertNotIn('accepted：否', text)
        self.assertCountEqual(invocations, ['su-normal', 'zhang'])
        self.assertEqual(host.diplomat_call('read', ZHANG)['journey']['target'], QIN)
        self.assertEqual(host.diplomat_call('read', SU)['audience']['accepted'], False)
        host.cycle()
        self.assertEqual(invocations.count('su-normal'), 1)
        self.assertEqual(invocations.count('court-audience'), 1)
        self.assertEqual(invocations.count('su-audience'), 1)

    def test_travel_skips_model_calls_until_arrival_even_after_reload(self):
        cfg = config()
        cfg['diplomats'] = [{**cfg['diplomats'][0], 'start_gold': 1}]
        action_hosts = []
        def court(*_):
            return reply(call('policy', 'plan', text='发展周王室'), call('end', 'end_turn', summary='本期国事全部处理完成。'))
        def diplomat(messages, tools):
            period = host.clock()
            destination = host.diplomat_call('read', SU)['host']
            action_hosts.append((period, destination))
            self.assertTrue(all(not host.player(actor).action_state()['can_act'] for actor in host.actors()))
            self.assertIn('💡', messages[-1]['content'])
            self.assertIsNotNone(destination)
            name = host.roster[destination]['name']
            opening = messages[-1]['content'].split('\n\n', 1)[0]
            self.assertTrue(opening.startswith(f'现在是第 {period} 回合，你在{name}的旅店里。'))
            self.assertIn('你可以著书和学习', opening)
            self.assertIn('你在这里说的话，旁人听不见。', opening)
            self.assertIn(f'{name}首辅面板 · 第 {period} 回合当下', messages[-1]['content'])
            if destination == ZHOU:
                return reply(call('go', 'travel', target=QIN, mode='walk'),
                             call('invalid', 'write_letter', target=QIN, text='出发后不能寄信'))
            return reply(call('end', 'end_turn'))
        host = self.start(cfg, {'zhou': court, 'su': diplomat})
        fare = host.diplomat_call('quote', SU, QIN)['walk_turns']
        self.assertGreater(fare, 1)
        host.cycle()
        traveler = host.diplomat_call('read', SU)
        self.assertIsNone(traveler['host'])
        self.assertEqual(traveler['gold'], 1)
        self.assertEqual(traveler['journey']['arrival'], fare)
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            host = GameHost.load(path, cfg)
            self.assertTrue(host.player(ZHOU).submit('court', {
                'action': 'letter', 'diplomat': SU, 'text': '路上也来得及'})['ok'])
            host.subsidize(SU, {'native:gold': 20})
            self.assertFalse(host.player(QIN).query('intel', {'kind': 'diplomat-letter'}))
            for _ in range(1, fare):
                host.cycle()
            expected = [(0, ZHOU)]
            self.assertEqual(action_hosts, expected)
            arrived = host.diplomat_call('read', SU)
            self.assertEqual((arrived['host'], arrived['gold'], arrived['last_period']), (QIN, 21, 0))
            self.assertEqual(arrived['inbox'][-1]['text'], '路上也来得及')
            self.assertTrue(arrived['inbox'][-1]['unread'])
            self.assertFalse(host.player(QIN).query('intel', {'kind': 'diplomat-letter'}))
            host.save(path)
            host = GameHost.load(path, cfg)
            host.cycle()
            self.assertEqual(action_hosts, [*expected, (fare, QIN)])

    def test_foreign_court_can_send_gold_and_invitation_without_revealing_mail_to_host(self):
        cfg = config()
        def rule_reply(*_):
            return reply(call('end', 'end_turn'))
        def court(*_):
            return reply(call('policy', 'plan', text='稳住朝廷'), call('end', 'end_turn', summary='国事均已处理完毕。'))
        host = self.start(cfg, {'zhou': court, 'su': rule_reply, 'zhang': rule_reply})
        qin = host.player(QIN)
        self.assertEqual(qin.query('diplomat_status')['visitors'], [])
        self.assertIn({'id': SU, 'name': '苏秦'}, qin.query('diplomat_status')['contacts'])
        balance = host.world.resources.balance(QIN, 'native:gold')
        self.assertFalse(qin.submit('court', {'action': 'gift', 'diplomat': SU, 'resource': 'wood', 'amount': 7})['ok'])
        self.assertFalse(qin.submit('court', {'action': 'gift', 'diplomat': SU, 'amount': balance + 1})['ok'])
        self.assertTrue(qin.submit('court', {'action': 'gift', 'diplomat': SU, 'amount': 7, 'text': '可充路费'})['ok'])
        letter = qin.submit('court', {'action': 'letter', 'diplomat': SU, 'text': '愿足下入秦商讨国策。'})
        self.assertTrue(letter['ok'], letter)
        self.assertEqual(letter['data']['arrival'], 0)
        self.assertEqual(host.world.resources.balance(QIN, 'native:gold'), balance - 7 - letter_fee('愿足下入秦商讨国策。'))
        self.assertEqual(host.diplomat_call('read', SU)['gold'], 207)
        for diplomacy in host.player(ZHOU).query('news'), host.player(ZHOU).query('intel'):
            self.assertNotIn('愿足下入秦商讨国策', json.dumps(diplomacy, ensure_ascii=False))
        self.assertEqual(host.diplomat_call('read', ZHANG)['inbox'], [])
        turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
        immediate = turn.submit('query', {'panel': 'inbox'})['data']
        self.assertEqual([(row['from'], row['kind']) for row in immediate], [(QIN, 'gift')])
        self.assertEqual(immediate[0]['amount'], 7)
        host.cycle()
        inbox = host.diplomat_call('read', SU)['inbox']
        self.assertEqual([(row['from'], row['kind']) for row in inbox], [(QIN, 'gift'), (QIN, 'letter')])
        self.assertEqual(inbox[1]['text'], '愿足下入秦商讨国策。')
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            self.assertEqual(GameHost.load(path, cfg).diplomat_call('read', SU)['inbox'], inbox)

    def test_resident_survives_host_extinction_with_wallet_and_mail(self):
        cfg = config()
        def court(*_):
            return reply(call('policy', 'plan', text='整顿仓储'), call('end', 'end_turn', summary='朝廷结束本期行动。'))
        def idle(*_):
            return reply(call('end', 'end_turn', summary='等待朝廷回复。'))
        def su(*_):
            if host.clock() == 0:
                # Apply after the court has ended, just before the capital is lost at settlement.
                return reply(call('visit', 'request_audience', role='monarch', text='愿献策'),
                             call('fund', 'request_funds', amount=10, text='愿整顿仓储'),
                             call('end', 'end_turn', summary='等待朝廷回复。'))
            return idle()
        host = self.start(cfg, {'zhou': court, 'su': su, 'zhang': idle})
        self.assertTrue(host.player(QIN).submit('court', {'action': 'gift', 'diplomat': SU, 'amount': 13})['ok'])
        self.assertTrue(host.player(QIN).submit('court', {'action': 'letter', 'diplomat': SU, 'text': '欢迎赴秦。'})['ok'])
        snapshot = host.world.buildings.snapshot()
        sites = {site.id: site.owner for site in snapshot.sites}
        for building in snapshot.instances:
            if building.kind == 'native:town-hall' and sites[building.site] == ZHOU:
                host.world.buildings.demolish(ZHOU, building.id)
        host.cycle()
        self.assertNotIn(ZHOU, host.actors())
        person = host.diplomat_call('read', SU)
        self.assertEqual((person['host'], person['gold']), (QIN, 213))
        self.assertIsNone(person['audience'])
        self.assertIsNone(person['funds'])
        self.assertEqual([message['kind'] for message in person['inbox']], ['gift', 'letter'])
        self.assertTrue(any(e['kind'] == 'diplomat-arrival' and '避难' in e['text'] for e in host.player(QIN).query('news')))
        host.cycle()
        self.assertEqual(host.diplomat_call('read', SU)['last_period'], 1)

    def test_overdue_walk_at_empty_world_boundary_survives_reload(self):
        cfg = config()
        for country in cfg['nations']:
            country.update(client='llm', **profile('zhou'))
        cfg['diplomats'][0]['start_gold'] = 1

        def court(messages, tools):
            if 'submit_score' in tools:
                return reply(call('score', 'submit_score', score=70, reason='评定本局往来。'))
            return reply(call('plan', 'plan', text='维持国家运转'), call('end', 'end_turn'))

        def visitor(messages, tools):
            if 'select_judges' in tools:
                return reply(call('judges', 'select_judges', countries=[ZHOU, QIN, CHU]))
            if host.clock() == 0:
                return reply(call('walk', 'travel', target=QIN, mode='walk'))
            return reply(call('end', 'end_turn'))

        def idle(messages, tools):
            if 'select_judges' in tools:
                return reply(call('judges', 'select_judges', countries=[ZHOU, QIN, CHU]))
            return reply(call('end', 'end_turn'))

        host = self.start(cfg, {'zhou': court, 'su': visitor, 'zhang': idle})
        host.cycle()
        arrival = host.diplomat_call('read', SU)['journey']['arrival']
        while host.clock() < arrival - 1:
            host.cycle()
        buildings = host.world.buildings.snapshot()
        owners = {site.id: site.owner for site in buildings.sites}
        for hall in buildings.instances:
            if hall.kind == 'native:town-hall':
                demolished = host.player(owners[hall.site]).submit('demolish', {'id': hall.id})
                self.assertTrue(demolished['ok'])
        host.cycle()
        self.assertEqual(host.clock(), arrival)
        self.assertEqual(tuple(host.actors()), ())
        person = host.diplomat_call('read', SU)
        self.assertIsNone(person['host'])
        self.assertEqual(person['journey']['arrival'], arrival)
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            resumed = GameHost.load(path, cfg)
            self.assertEqual(resumed.diplomat_call('read', SU), person)
            self.assertEqual(resumed.to_save(), host.to_save())

    def test_minister_must_answer_and_declined_summon_keeps_personal_turn(self):
        trace = []
        checked = False

        def minister(messages, tools):
            nonlocal checked
            if 'end_audience' in tools:
                from clients.llm import assert_paired
                assert_paired(messages)
                self.assertNotIn('【你自己的近期推理】', str(messages))
                self.assertIn('接见前首辅的判断', str(messages))
                if 'private-meeting' not in trace:
                    trace.append('private-meeting')
                    return {**speech(text='请再谈谈税收。'), 'reasoning_content': '首轮私下权衡'}
                self.assertEqual([m.get('reasoning_content') for m in messages].count('首轮私下权衡'), 1)
                return {**speech(text='密议方案仅在本次留存', done=True),
                        'reasoning_content': '密谈中首辅的新判断'}
            if not checked:
                checked = True
                return reply(call('ask', 'ask_monarch', reason='制定开局国策'),
                             call('too-early', 'end_turn', summary='尝试跳过未处理的接见首辅待办。'))
            if 'private-meeting' not in trace:
                return {**reply(call('accept', 'court', action='accept', diplomat=SU)),
                        'reasoning_content': '接见前首辅的判断'}
            if host.clock() == 0:
                self.assertEqual(str(messages).count('密谈中首辅的新判断'), 1)
                self.assertIn('密议方案仅在本次留存', json.dumps(messages, ensure_ascii=False))
                return reply(call('end', 'end_turn', summary='会谈结束后办完本期国事。'))
            self.assertNotIn('【你自己的近期推理】', str(messages))
            self.assertEqual([m.get('reasoning_content') for m in messages].count('密谈中首辅的新判断'), 1)
            return reply(call('invite', 'court', action='invite', diplomat=ZHANG, role='minister', text='请来面议'),
                         call('end', 'end_turn', summary='会谈结束后办完本期国事。'))

        def su(messages, tools):
            self.assertNotIn('首轮私下权衡', str(messages))
            self.assertNotIn('首辅的新判断', str(messages))
            self.assertNotIn('接见前首辅的判断', str(messages))
            if 'end_audience' in tools:
                self.assertIn('首辅在授权内处理政务', messages[0]['content'])
                self.assertTrue(current_panels(messages).startswith('现在是第 0 回合，你在周，周首辅已同意你的请见'))
                self.assertNotIn('头衔', messages[0]['content'])
                return speech(text='愿同首辅核对账册')
            return reply(call('end', 'end_turn'))

        def zhang(messages, tools):
            if 'decide_invitation' in tools:
                trace.append('refused')
                return reply(call('refuse', 'decide_invitation', accept=False))
            trace.append('regular-slot')
            return reply(call('end', 'end_turn', summary='照常完成个人活动。'))

        host = self.start(config(ministers=True), {
            'zhou': minister, 'su': su, 'zhang': zhang, 'king': lambda *_: reply(*policy_calls(),call('delegate','hand_back',summary='请按国策执行')),
        })
        turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
        self.assertTrue(turn.submit('request_audience', {'role': 'minister', 'text': '请见首辅议账'})['ok'])
        gate = host.player(ZHOU).call_api('native:government', 'end_turn', {'summary': '试图跳过待办'})
        self.assertEqual(gate['code'], 'unanswered_audience')
        results = host.cycle()
        self.assertTrue(any(r['actor'] == ZHOU and r['code'] == 'unanswered_audience' for r in results))
        self.assertTrue(any(r['actor'] == ZHOU and r['action'] == 'end_turn' and r['ok'] for r in results))
        self.assertEqual(trace, ['private-meeting', 'regular-slot'])
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            host = GameHost.load(path, config(ministers=True))
        host.cycle()
        self.assertEqual(trace, ['private-meeting', 'regular-slot', 'refused', 'regular-slot'])
        self.assertEqual(host.clients[ZHOU].requests, [0, None, None])
        self.assertIn('密谈中首辅的新判断', [r['text'] for r in host.clients[ZHOU].state.thoughts])
        self.assertNotIn('密议方案仅在本次留存', json.dumps(host.player(ZHOU).query('news'), ensure_ascii=False))
        self.assertEqual(host.diplomat_call('read', ZHANG)['history'][-1]['action'], 'decline_invitation')

    def test_monarch_summons_publish_a_single_plain_receipt(self):
        for consent in (True, False):
            with self.subTest(consent=consent), TemporaryDirectory() as directory:
                seen = set()
                model_receipts = []
                dismissals = []

                def minister(messages, tools):
                    if host.clock() not in seen:
                        seen.add(host.clock())
                        return reply(call('ask', 'ask_monarch', reason='请整理本期国策'))
                    return reply(call('end', 'end_turn', summary='本期国事已结束。'))

                def king(messages, tools):
                    if 'end_audience' in tools:
                        return {**speech(text='本席已了解，请便。', done=True),
                                'reasoning_content': '周君密谈的推理原文'}
                    if host.clock() == 1:
                        received = next((row['content'] for row in messages if row.get('tool_call_id')=='summon'), None)
                        if received is None:
                            return reply(call('summon', 'court', action='invite', diplomat=SU))
                        model_receipts.append(received)
                    return reply(*policy_calls(),call('delegate','hand_back',summary='请按国策执行'))

                def su(messages, tools):
                    if 'obey' in tools:
                        self.assertIn('本席已了解，请便。', str(messages))
                        self.assertIn('个人调用第 2/20 次', messages[-1]['content'])
                        dismissals.append(messages[-1]['content'])
                        self.assertEqual(tools, ['obey'])
                        current = host.diplomat_call('read', SU)
                        self.assertEqual(current['last_period'], 1)
                        self.assertEqual(current['history'][-1]['action'], 'audience')
                        return reply(call('bad-dismissal','write_letter'), content='格式坏掉的退场回话。')
                    if 'decide_invitation' in tools:
                        return {**reply(call('consent', 'decide_invitation', accept=consent)),
                                'reasoning_content': '苏秦召见答复的推理原文'}
                    if 'end_audience' in tools:
                        self.assertTrue(current_panels(messages).startswith('现在是第 1 回合，你在周受周君主召见'))
                        return {**speech(text='私下所谈之事。'),
                                'reasoning_content': '苏秦密谈的推理原文'}
                    return reply(call('end', 'end_turn'))

                host = self.start(config(ministers=True), {'zhou': minister, 'king': king, 'su': su,
                                  'zhang': lambda *_: reply(call('end', 'end_turn'))})
                host.cycle()
                path = Path(directory) / 'journal.md'
                with patch('mp_run.CONSOLE', Mock(panel_on=True, queue=Queue())) as console:
                    observer = Observer(host, path)
                    host.cycle(watch_diplomats=True, on_result=observer.result, emit=observer.model_output,
                               on_call=observer.on_call, on_model=observer.model_event)
                    terminal = '\n'.join(row.args[0] for row in console.write.call_args_list)
                    panels = ' '.join((row.kwargs.get('note') or '') for row in console.set_panel.call_args_list)
                self.assertIn('答复召见 1/5 · 本轮后剩 4 轮', panels)
                thoughts = observer.thoughts.read_text()
                self.assertIn('💭 [纵横家] 苏秦 【第 1 回合 · 召见答复 1/5】苏秦召见答复的推理原文', thoughts)
                self.assertNotIn('苏秦召见答复的推理原文', path.read_text())
                if consent:
                    self.assertIn('💭 [纵横家] 苏秦 【第 1 回合 · 密谈 1/5】苏秦密谈的推理原文', thoughts)
                    self.assertIn('💭 周君主 【第 1 回合 · 密谈 1/5】周君密谈的推理原文', thoughts)
                result = ('苏秦接受了召见，已和君主谈完，本回合不能再自行活动。' if consent
                          else '苏秦谢绝了君主的召见，这回合仍可自行活动。')
                self.assertEqual(len(dismissals), int(consent))
                if consent:
                    self.assertIn('周君主叫停了你的接见。现在你的回合已经结束。', dismissals[0])
                self.assertEqual(len(model_receipts), 1)
                for output in (path.read_text(), terminal, model_receipts[0]):
                    self.assertEqual(output.count(result), 1)
                    self.assertNotIn('格式坏掉的退场回话', output)
                    self.assertNotIn('meeting：', output)
                    self.assertNotIn('accepted：', output)
                court_rows = [row for row in host.audit if row['action']=='court']
                self.assertEqual(len(court_rows), 1)
                audit = court_rows[0]['receipt']
                self.assertEqual(audit['data']['meeting'], 'completed' if consent else 'declined')
                self.assertNotIn('私下所谈之事', str(audit))
                if consent:
                    self.assertIn('苏秦说「私下所谈之事。」', model_receipts[0])

    def test_interrupted_audience_logs_the_failing_speaker_and_exception(self):
        secret = 'synthetic-provider-credential'
        for ordered, expected in ((False, 'InvalidAudienceReply'), (True, 'EndpointError (HTTP 403)')):
            with self.subTest(ordered=ordered), TemporaryDirectory() as directory:
                cfg = {**config(ministers=True), 'planning_workers': 4 if ordered else 1}
                cfg['diplomats'][0]['api_key'] = secret
                calls = []
                retry_reasons = []
                court_requests = []

                def minister(messages, tools):
                    if 'end_audience' in tools:
                        court_requests.append(json.loads(messages[-1]['content']))
                        return speech(text='请核对原账。')
                    if host.clients[ZHOU].requests == [None, None, None]:
                        return reply(call('plan', 'ask_monarch', reason='制定开局国策'))
                    if not calls:
                        return reply(call('accept', 'court', action='accept', diplomat=SU))
                    self.assertNotIn(secret, str(messages))
                    return reply(call('end', 'end_turn', summary='办完本期国事。'))

                def su(messages, tools):
                    self.assertEqual(tools, ['speak', 'end_audience', 'review_audience'])
                    request = json.loads(messages[-1]['content'])
                    calls.append(request['meeting']['round'])
                    if 'retry' in request:
                        retry_reasons.append(request['retry'])
                    if calls == [1]:
                        return speech(text='敢请议账。')
                    if ordered:
                        raise EndpointError(f'上游拒绝请求 {secret}', status_code=403)
                    return speech(text='')

                host = self.start(cfg, {'zhou': minister, 'su': su,
                                        'zhang': lambda *_: reply(call('end', 'end_turn')),
                                        'king': lambda *_: reply(*policy_calls(),call('delegate','hand_back',summary='请按国策执行'))})
                visitor = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
                self.assertTrue(visitor.submit('request_audience', {'role':'minister','text':'请见首辅议账'})['ok'])
                path = Path(directory) / 'journal.md'
                console = Mock(panel_on=True, queue=Queue())
                client = host.diplomat_clients[SU]
                original_chat_turn = client._chat_turn

                def chat_turn(*args, **kwargs):
                    msg, stats = original_chat_turn(*args, **kwargs)
                    if not ordered and calls == [1, 2]:
                        kwargs['on_thought']('仅供诊断的私密推理', interrupted=True, discarded=True)
                        return {**msg, 'reasoning_content': '仅供诊断的私密推理'}, {
                            **stats, 'stop_reason': 'length',
                        }
                    if not ordered and calls == [1, 2, 2]:
                        return {'content': '', 'reasoning_content': ''}, {**stats, 'stop_reason': 'stop'}
                    return msg, stats

                with (patch('mp_run.CONSOLE', console), patch('mods.dlc.diplomats.session.sleep'),
                      patch.object(client, '_chat_turn', side_effect=chat_turn)):
                    observer = Observer(host, path, ordered_turns=ordered)
                    with self.assertRaises(EndpointError) if ordered else nullcontext():
                        receipts = host.cycle(watch_diplomats=True, on_result=observer.result, emit=observer.model_output,
                                              on_call=observer.on_call, on_model=observer.model_event,
                                              **({'on_actor_done': observer.end_ordered_actor} if ordered else {}))
                    observer.report_faults()
                log = path.read_text()
                self.assertIn(expected, log)
                self.assertIn('Traceback (most recent call last)', log)
                self.assertNotIn(secret, log)
                self.assertEqual(len(court_requests), 1)
                self.assertNotIn('retry', court_requests[0])
                if ordered:
                    self.assertEqual(calls, [1, 2])
                    self.assertFalse(retry_reasons)
                    self.assertIn('上游拒绝请求 [REDACTED]', log)
                    self.assertIn('未取得完整模型响应，正文、推理和工具调用未知', log)
                    continue
                self.assertEqual(calls, [1] + [2] * 6)
                self.assertEqual(len(retry_reasons), 5)
                self.assertIn('模型输出达到长度上限', retry_reasons[0])
                self.assertIn('模型未返回发言正文', retry_reasons[1])
                record = next(row for row in host.diplomat_call('read', SU)['history'] if row['action']=='audience')
                self.assertTrue(record['interrupted'])
                self.assertEqual(len(record['turns']), 2)
                action = next(row['receipt'] for row in host.audit if row['action']=='court')
                self.assertEqual(action['data']['meeting'], 'interrupted')
                self.assertNotIn('_private_dialogue', action)
                self.assertTrue(any(r['actor']==ZHOU and r['action']=='end_turn' and r['ok'] for r in receipts))
                self.assertEqual(log.count('第 2/5 轮 · 苏秦（纵横家） · su'), 6)
                self.assertIn('密谈发言重试 5/5', log)
                self.assertIn('模型未返回发言正文', log)
                self.assertIn('模型输出达到长度上限，未提交有效工具调用', log)
                self.assertIn('结束原因=length，正文字符数=0，推理字符数=9，工具调用数=0', log)
                self.assertIn('结束原因=stop，正文字符数=0，推理字符数=0，工具调用数=0', log)
                self.assertEqual(log.count('结束原因=未报告，正文字符数=0，推理字符数=0，工具调用数=0'), 4)
                self.assertNotIn('仅供诊断的私密推理', log)
                self.assertIn('仅供诊断的私密推理', observer.thoughts.read_text())
                visible = '\n'.join(item.args[0] for item in console.write.call_args_list)
                self.assertNotIn('仅供诊断的私密推理', visible)

    def test_spy_is_local_delayed_and_survives_departure(self):
        def court(*_):
            return reply(call('policy', 'plan', text='先安定百姓'), call('end', 'end_turn', summary='本期国事处理结束。'))
        def idle(*_):
            return reply(call('end', 'end_turn'))
        host = self.start(config(), {'zhou': court, 'su': idle, 'zhang': idle})
        source, away = host.player(ZHOU), host.player(QIN)
        turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
        self.assertTrue(away.submit('court', {'action': 'gift', 'diplomat': SU, 'amount': 7})['ok'])
        self.assertTrue(away.submit('court', {'action': 'letter', 'diplomat': SU, 'text': '请到秦国会面'})['ok'])
        self.assertTrue(turn.submit('write_letter', {'target': CHU, 'text': '将来拜访楚国'})['ok'])
        remote_balance = host.world.resources.balance(QIN, 'native:gold')
        self.assertFalse(away.submit('court', {'action': 'spy', 'diplomat': SU})['ok'])
        self.assertEqual(host.world.resources.balance(QIN, 'native:gold'), remote_balance)
        balance = host.world.resources.balance(ZHOU, 'native:gold')
        start = source.submit('intelligence', {'action': 'spy', 'target': SU})
        self.assertTrue(start['ok'], start)
        self.assertEqual(host.world.resources.balance(ZHOU, 'native:gold'), balance - 50)
        self.assertEqual(start['data']['ready'], 1)
        self.assertNotIn('evidence', source.query('diplomat_status')['investigations'][0])
        self.assertEqual(away.query('diplomat_status')['investigations'], [])
        self.assertEqual(turn.submit('query', {'panel': 'notices'})['data'][0]['investigator'], ZHOU)
        self.assertTrue(turn.submit('write_letter', {'target': QI, 'text': '立案后仍可照常寄信'})['ok'])
        self.assertTrue(turn.submit('travel', {'target': QIN, 'mode': 'walk'})['ok'])
        host.cycle()
        source = host.player(ZHOU)
        evidence = source.query('diplomat_status')['investigations'][0]['evidence']
        self.assertEqual(evidence['income'], [
            {'period': 0, 'source': ZHOU, 'kind': 'opening', 'amount': 200},
            {'period': 0, 'source': QIN, 'kind': 'gift', 'amount': 7},
        ])
        self.assertEqual([(r['nation'], r['direction'], r['text']) for r in evidence['letters']], [
            (CHU, 'sent', '将来拜访楚国'),
        ])
        self.assertEqual(host.diplomat_call('read', SU)['journey']['target'], QIN)
        self.assertEqual(host.player(QIN).query('diplomat_status')['investigations'], [])
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            self.assertEqual(GameHost.load(path, config()).player(ZHOU).query('diplomat_status'),
                             source.query('diplomat_status'))

    def test_capture_of_final_hall_sets_host_and_extinct_monarch_can_rate(self):
        cfg = config()
        cfg['max_turns'] = 1
        cfg['diplomats'].pop()
        for row in cfg['nations'][1:]:
            row.update(client='llm', **profile(row['id']))
        ratings = {ZHOU: 10, QIN: 70, CHU: 90, QI: 100}
        private_letter = '评委理由中可能引用的秦王私信'
        vote_calls = []

        def national(actor):
            def act(messages, tools):
                if tools == ['submit_score']:
                    vote_calls.append(actor)
                    facts = json.loads(messages[-1]['content'])
                    self.assertEqual(facts['diplomat'], '苏秦')
                    self.assertEqual(private_letter in json.dumps(facts, ensure_ascii=False), actor == QIN)
                    return reply(call('score', 'submit_score', score=ratings[actor],
                                      reason=private_letter if actor == QIN else '根据实际交往评分'))
                return reply(call('policy', 'plan', text='优先稳定国库'),
                             call('end', 'end_turn', summary='本期国事处理结束。'))
            return act

        def su(messages, tools):
            if tools == ['select_judges']:
                facts = json.loads(messages[-1]['content'])
                self.assertEqual([c['id'] for c in facts['candidates'] if c['extinct']], [ZHOU])
                return reply(call('select', 'select_judges', countries=[ZHOU, QIN, CHU, QI]))
            return reply(call('end', 'end_turn'))

        host = self.start(cfg, {'zhou': national(ZHOU), 'su': su,
                                **{actor: national(actor) for actor in (QIN, CHU, QI)}})
        self.assertTrue(host.player(QIN).submit('court', {'action': 'letter', 'diplomat': SU, 'text': private_letter})['ok'])
        for hall in host.world.buildings.snapshot().instances:
            if hall.kind == 'native:town-hall':
                tile = host.world.territory.get(hall.site)
                if tile.owner == ZHOU:
                    host.world.military._claim(CHU, *tile.tile.position)
        host.cycle()
        self.assertNotIn(ZHOU, host.actors())
        self.assertIn(CHU, host.actors())
        self.assertEqual(host.diplomat_call('read', SU)['host'], CHU)
        status = host.player(QI).query('diplomat_status')
        self.assertEqual(vote_calls, [ZHOU, QIN, CHU, QI])
        self.assertEqual((status['ranking'][0]['score'], status['ranking'][0]['position']), (80, 1))
        self.assertNotIn(private_letter, json.dumps(status['ranking'], ensure_ascii=False))
        self.assertFalse(host.session.finalize_diplomats())
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            loaded = GameHost.load(path, cfg)
            self.assertEqual(loaded.player(QI).query('diplomat_status')['ranking'], status['ranking'])
            self.assertFalse(loaded.session.finalize_diplomats())

    def test_consulting_monarch_can_write_gift_and_summon_under_own_identity(self):
        trace = []

        def minister(*_):
            orders = [call('ask', 'ask_monarch', reason='制定国策')]
            if host.clock() == 1:
                orders.append(call('second', 'court', action='invite', diplomat=ZHANG, text='再请一位'))
            return reply(*orders, call('end', 'end_turn', summary='已经完成本期需要的国事。'))

        def monarch(messages, tools):
            if 'end_audience' in tools:
                trace.append('monarch-audience')
                return speech(text='按所陈方案制定国策。', done=True)
            self.assertIn('court', tools)
            if host.clock() == 0:
                return reply(*policy_calls(),call('delegate','hand_back',summary='请按国策执行'))
            return reply(call('letter', 'court', action='letter', diplomat=SU, text='欢迎随时来谈'),
                         call('gift', 'court', action='gift', diplomat=SU, amount=10),
                         call('summon', 'court', action='invite', diplomat=SU, text='请苏秦面谈'),
                         *policy_calls(),call('delegate','hand_back',summary='请按国策执行'))

        def su(messages, tools):
            if host.clock() == 0:
                return reply(call('end', 'end_turn'))
            if 'decide_invitation' in tools:
                invitation = next(m['content'] for m in messages if m['content'].startswith('{"host":'))
                self.assertEqual(json.loads(invitation)['role'], '君主')
                self.assertFalse(any(GUIDE_ORIGINAL in m['content'] or STRATEGY in m['content'] for m in messages))
                trace.append('accepted')
                return reply(call('consent', 'decide_invitation', accept=True))
            self.assertEqual(tools, ['speak', 'end_audience', 'review_audience'])
            self.assertFalse(any(GUIDE in m['content'] for m in messages))
            trace.append('su-audience')
            return speech(text='先统一粮仓用度。')

        host = self.start(config(ministers=True), {'zhou': minister, 'king': monarch, 'su': su,
                            'zhang': lambda *_: reply(call('end', 'end_turn'))})
        self.assertEqual(host.player(ZHOU).query('diplomat_status')['invitations_remaining'], 1)
        host.cycle()
        self.assertEqual(host.player(ZHOU).query('diplomat_status')['invitations_remaining'], 1)
        results = host.cycle()
        denied = next(row for row in results if row['actor'] == ZHOU and row['action'] == 'court')
        self.assertFalse(denied['ok'])
        self.assertIn('君主与首辅共用', denied['message'])
        self.assertEqual(trace, ['accepted', 'su-audience', 'monarch-audience'])
        self.assertEqual(host.clients[ZHOU].requests, [0, 1, None])
        person = host.diplomat_call('read', SU)
        self.assertEqual(person['gold'], 210)
        self.assertEqual([(m['kind'], m['from']) for m in person['inbox']], [('gift', ZHOU), ('letter', ZHOU)])

    def test_reigning_consultation_can_receive_its_existing_applicant_without_a_second_quota(self):
        for verb in ('accept', 'invite'):
            with self.subTest(verb=verb):
                seen=set()
                received=[]

                def minister(messages,tools):
                    if host.clock() not in seen:
                        seen.add(host.clock())
                        return reply(call('ask','ask_monarch',reason='请君主查看当前国策与访客'))
                    return reply(call('end','end_turn'))

                def ruler(messages,tools):
                    if 'end_audience' in tools:
                        return speech(text='请按算好的方案试办。', done=True)
                    if host.clock()==2:
                        response=next((m['content'] for m in messages if m.get('tool_call_id')=='pending'),None)
                        if response is None:
                            return reply(call('pending','court',action=verb,diplomat=SU))
                        received.append(response)
                    return reply(*policy_calls(),call('delegate','hand_back',summary='请按国策执行'))

                def visitor(messages,tools):
                    self.assertNotIn('decide_invitation',tools)
                    if 'end_audience' in tools:
                        return speech(text='愿呈经济变法三项。')
                    if host.clock()==1:
                        return reply(call('request','request_audience',role='monarch',text='请呈变法三项'),
                                     call('end','end_turn'))
                    return reply(call('end','end_turn'))

                host=self.start(config(ministers=True),{'zhou':minister,'king':ruler,'su':visitor,
                                'zhang':lambda *_:reply(call('end','end_turn'))})
                for _ in range(3):host.cycle()
                self.assertEqual(host.clients[ZHOU].requests,[0,1,2])
                self.assertEqual(len(received),1)
                self.assertIn('愿呈经济变法三项。',received[0])
                person=host.diplomat_call('read',SU)
                self.assertIsNone(person['audience'])
                self.assertEqual([r['action'] for r in person['history'] if r['period']==2],['accept','audience'])
                self.assertNotIn(ZHOU,host.to_save()['modules']['native:diplomats'].get('invited_at',{}))

    def test_audience_review_reads_the_shared_panel_without_using_a_speech(self):
        cfg = {**config(ministers=True), 'diplomat_strategy_book': True, 'model_state_tokens': 1024}
        visitor_requests = []
        court_requests = []

        def visitor(messages, tools):
            if 'end_audience' not in tools:
                return reply(call('end', 'end_turn'))
            visitor_requests.append(deepcopy(messages))
            self.assertEqual('review_audience' in tools, len(visitor_requests) == 1)
            if messages[-2]['role'] == 'tool':
                first = visitor_requests[0]
                self.assertEqual(messages[:len(first)], first)
                assistant, receipt = messages[-3:-1]
                self.assertEqual(assistant['reasoning_content'], '纵横家查阅前的私人判断')
                self.assertEqual(receipt['tool_call_id'], 'inspect')
                result = json.loads(receipt['content'])
                self.assertEqual((result['period'], result['panel']), (0, 'bank'))
                self.assertIn('【央行】', result['text'])
                self.assertNotIn('只给朝廷的信', result['text'])
                return speech(text='请核对军队调度。', done=True)
            panel = current_panels(messages)
            self.assertIn('第 0 回合修订，下次第 5 回合到期', panel)
            self.assertIn('review_audience(panel=bank)', panel)
            return {**reply(call('inspect', 'review_audience', panel='bank')),
                    'reasoning_content': '纵横家查阅前的私人判断'}

        def minister(messages, tools):
            if 'end_audience' in tools:
                court_requests.append(deepcopy(messages))
                notice = json.loads(messages[-1]['content'])['meeting']
                self.assertEqual(notice['round'], 1)
                self.assertEqual(transcript_entries(messages), [{'speaker':'diplomat','text':'请核对军队调度。'}])
                self.assertNotIn('纵横家查阅前的私人判断', str(messages))
                self.assertNotIn('只给朝廷的信', str(messages))
                return speech(text='可以商议。')
            if host.clients[ZHOU].requests == [None, None, None]:
                return reply(call('plan', 'ask_monarch', reason='制定开局国策'))
            if not court_requests:
                return reply(call('allow', 'court', action='accept', diplomat=SU))
            return reply(call('end', 'end_turn', summary='本期国事已结束。'))

        host = self.start(cfg, {'zhou':minister, 'su':visitor, 'zhang':lambda *_:reply(call('end', 'end_turn')),
                                'king':lambda *_:reply(*policy_calls(),call('delegate','hand_back',summary='请按国策执行'))})
        book = {'text':'测试策略'}
        for actor in (SU, ZHANG):
            host.diplomat_call('write_strategy', actor, book)
        host.send(ZHOU, '只给朝廷的信')
        turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
        self.assertTrue(turn.submit('request_audience', {'role':'minister','text':'查核本期军事'})['ok'])
        host.cycle()
        self.assertEqual(len(visitor_requests), 2, [row['message'] for row in host.faults])
        self.assertEqual(len(court_requests), 1)
        person = host.diplomat_call('read', SU)
        self.assertEqual(len(person['history'][-1]['turns']), 2)

    def test_audience_award_does_not_use_up_the_courts_speech(self):
        for amount, payment in ((7, {'ok': True, 'amount': 7}),
                                (999999, {'ok': False, 'message': '本国国库金币不足'})):
            with self.subTest(amount=amount):
                trace = []
                receipts = []
                payments = []

                def visitor(messages, tools):
                    if 'end_audience' not in tools:
                        return reply(call('end', 'end_turn'))
                    trace.append('visitor')
                    if trace.count('visitor') == 1:
                        return speech(text='请首辅考虑我的建议。')
                    self.assertEqual(transcript_entries(messages), [
                        {'speaker': 'minister', 'text': '', 'payment': payment},
                        {'speaker': 'minister', 'text': '请详述怎么落实。'},
                    ])
                    return speech(done=True)

                def minister(messages, tools):
                    if 'end_audience' not in tools:
                        if host.clients[ZHOU].requests == [None, None, None]:
                            return reply(call('plan', 'ask_monarch', reason='制定开局国策'))
                        if not trace:
                            return reply(call('accept', 'court', action='accept', diplomat=SU))
                        return reply(call('end', 'end_turn', summary='本期国事已结束。'))
                    trace.append('minister')
                    if trace.count('minister') == 1:
                        return speech(award=amount)
                    self.assertNotIn('award', tools)
                    self.assertEqual(payments, [1])
                    self.assertEqual(host.diplomat_call('read', SU)['gold'], 200 + payment.get('amount', 0))
                    receipt = next(row for row in messages if row.get('tool_call_id') == 'award')
                    receipts.append(json.loads(receipt['content']))
                    if trace.count('minister') == 2:
                        return {'content': None}
                    self.assertIn('同一轮', messages[-1]['content'])
                    return speech(text='请详述怎么落实。')

                host = self.start(config(ministers=True), {
                    'zhou': minister, 'su': visitor,
                    'zhang': lambda *_: reply(call('end', 'end_turn')),
                    'king': lambda *_: reply(*policy_calls('plan'),call('delegate','hand_back',summary='请按国策执行')),
                })
                turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
                self.assertTrue(turn.submit('request_audience', {'role': 'minister', 'text': '献策'})['ok'])
                def observe(_actor, event, fields):
                    if event == 'audience' and fields['stage'] == 'payment':
                        payments.append(fields['round'])

                host.cycle(on_model=observe)
                self.assertEqual(trace, ['visitor', 'minister', 'minister', 'minister', 'visitor'],
                                 [row['message'] for row in host.faults])
                self.assertEqual([{key: result[key] for key in payment} for result in receipts], [payment, payment])
                person = host.diplomat_call('read', SU)
                self.assertEqual(person['gold'], 200 + payment.get('amount', 0))
                self.assertEqual(sum(row['action'] == 'paid' for row in person['history']), int(payment['ok']))
                meeting = next(row for row in person['history'] if row['action'] == 'audience')
                self.assertFalse(meeting['interrupted'])
                self.assertEqual([row['text'] for row in meeting['turns']],
                                 ['请首辅考虑我的建议。', '', '请详述怎么落实。'])

    def test_private_drafts_and_thoughts_spend_calls_across_speeches(self):
        from mods.dlc.diplomats.session import AudienceReplay, reply as meeting_reply
        from clients.llm import assert_paired
        host = self.start(config(), idle_handlers())
        client = host.diplomat_clients[SU]
        client.state.long_memory = '仍要维护与秦的旧约'
        client.state.replay.append({'turn': 1, 'messages': [{'role':'user','content':'早前已经许诺'}]})
        state = AudienceReplay()
        transcript = []
        calls = []

        def respond(messages, tools, **kwargs):
            assert_paired(messages)
            notice = json.loads(messages[-1]['content'])['meeting']
            calls.append((notice['call'], notice['round']))
            self.assertIn('早前已经许诺', str(messages))
            self.assertIn('仍要维护与秦的旧约', str(messages))
            if len(calls) == 1:
                return {'content': '尚未决定的私稿'}, {}
            if len(calls) == 2:
                self.assertIn('尚未决定的私稿', str(messages))
                return {**speech('请再谈谈。'), 'content': '不应送达'}, {}
            self.assertEqual(str(messages).count('请再谈谈。'), 1)
            self.assertIn('你的条件是什么', str(messages))
            return {'reasoning_content': '继续思考'}, {}

        options = dict(panels=lambda:['当前面板'], court=False, replay=state,
                       report_retry=lambda exc, _: self.fail(str(exc)))
        with patch.object(client, '_chat_turn', side_effect=respond):
            first = meeting_reply(client, '苏秦', {'period':2}, transcript, round_number=1, **options)
            self.assertEqual(first, {'text':'请再谈谈。', 'done':False, 'award':0})
            transcript.append({'speaker':'diplomat','text':first['text']})
            state.finish_speech(None, False, transcript)
            transcript.append({'speaker':'minister','text':'你的条件是什么'})
            last = meeting_reply(client, '苏秦', {'period':2}, transcript, round_number=2, **options)
            self.assertEqual(last, {'text':'', 'done':True, 'award':0})
        self.assertEqual(calls, [(n, 1 if n <= 2 else 2) for n in range(1, 21)])
        self.assertNotIn('私稿', str(transcript))
        self.assertNotIn('不应送达', str(transcript))

    def test_audience_retries_reasoning_only_or_truncated_output_with_a_shorter_request(self):
        from mods.dlc.diplomats.session import reply as audience_reply
        model=Mock(cfg={'thinking':'enabled','reasoning_effort':'high'})
        model._chat_turn.side_effect=[
            ({'reasoning_content':'有思考但没说话'}, {'stop_reason':'stop'}),
            ({'reasoning_content':'截断的长思考'}, {'stop_reason':'length'}),
            (speech(text='建议先补粮。'), {'stop_reason':'tool_calls'}),
        ]
        failures=Mock()
        self.assertEqual(audience_reply(model,'纵横家',{'period':0},[],panels=list,round_number=1,
                                        court=False,report_retry=failures)['text'],'建议先补粮。')
        first,second,third=model._chat_turn.call_args_list
        self.assertNotIn('reasoning_effort',first.kwargs['request_overrides'])
        self.assertIn('有思考但没说话', str(second.args[0]))
        for request in (third,):
            self.assertEqual(request.kwargs['request_overrides']['reasoning_effort'],'low')
            self.assertIn('不超过 400 字',json.loads(request.args[0][-1]['content'])['retry'])
        self.assertEqual(failures.call_count, 1)
        self.assertIn('长度上限',str(failures.call_args_list[0].args[0]))

    def test_audience_accepts_only_new_speech_from_an_echoed_meeting_envelope(self):
        from mods.dlc.diplomats.session import reply as audience_reply
        model = Mock(cfg={})
        previous = [{'speaker': 'diplomat', 'text': '旧话。'}, {'speaker': 'minister', 'text': '可有凭据？'}]
        def wrapped(speaker, text):
            return speech(json.dumps({'facts': {'period': 16}, 'meeting': {'round': 3},
                                      'public_transcript': [{'speaker': speaker, 'text': text}]},
                                     ensure_ascii=False))
        model._chat_turn.side_effect = [
            (wrapped('minister', '可有凭据？'), {'stop_reason': 'stop'}),
            (wrapped('diplomat', '旧话。'), {'stop_reason': 'stop'}),
            (wrapped('diplomat', '请查周室来书。'), {'stop_reason': 'stop'}),
        ]
        retries = Mock()
        result = audience_reply(model, '纵横家', {'period': 16}, previous, panels=list,
                                round_number=3, court=False, report_retry=retries)
        self.assertEqual(result, {'text': '请查周室来书。', 'done': False, 'award': 0})
        self.assertEqual(retries.call_count, 2)

    def test_audience_keeps_visible_dialogue_at_the_output_limit_and_supports_control_only(self):
        from mods.dlc.diplomats.session import reply as audience_reply
        model = Mock(cfg={'thinking':'enabled'})
        model._chat_turn.side_effect = [
            (speech('先问魏王肯不肯担保。'), {'stop_reason':'length'}),
            (speech(award=7, done=True), {'stop_reason':'tool_calls'}),
        ]
        retry = Mock()
        options = {'panels': list, 'round_number': 1, 'court': True, 'report_retry': retry}
        self.assertEqual(audience_reply(model, '首辅', {'period': 0}, [], **options),
                         {'text': '先问魏王肯不肯担保。', 'done': False, 'award': 0})
        self.assertEqual(audience_reply(model, '首辅', {'period': 0}, [], **options),
                         {'text': '', 'done': True, 'award': 7})
        self.assertEqual([tool['function']['name'] for tool in model._chat_turn.call_args.args[1]],
                         ['speak', 'award', 'end_audience'])
        retry.assert_not_called()

    def test_invitation_can_query_then_accept_and_keep_each_speakers_thoughts_private(self):
        cfg = config()
        reviews, audience_phases = [], []
        invitation_requests = []
        personal_requests = []
        summary = '本期行动小结保密：已清点边境军粮。'

        def visitor(messages, tools):
            request = json.dumps(messages, ensure_ascii=False)
            self.assertNotIn(summary, request)
            if 'decide_invitation' in tools:
                self.assertIn('出发前就打算见周王', request)
                invitation_requests.append(deepcopy(messages))
                reviews.append(messages[-1]['content'])
                if len(reviews) == 1:
                    return {**reply(call('inspect', 'review_invitation', panel='host')),
                            'reasoning_content': '访客私下衡量是否赴会'}
                self.assertIn('周首辅面板', request)
                self.assertNotIn('维持周王室国策。', request)
                opening = invitation_requests[0]
                self.assertEqual(opening, messages[:len(opening)])
                assistant = next(row for row in messages if row['role'] == 'assistant')
                self.assertEqual(assistant['reasoning_content'], '访客私下衡量是否赴会')
                return {**reply(call('yes', 'decide_invitation', accept=True)),
                        'reasoning_content': '访客决定带着旧计划赴会'}
            if 'end_audience' in tools:
                self.assertIn('维持周王室国策。', request)
                self.assertIn('访客决定带着旧计划赴会', request)
                self.assertNotIn('周王自己的密谈推理', request)
                if not audience_phases:
                    if messages[-2]['role'] != 'tool':
                        return reply(call('policy-details', 'review_audience', panel='plan'))
                    details = json.loads(messages[-2]['content'])
                    self.assertEqual(details['panel'], 'plan')
                    self.assertIn('维持周王室国策。', details['text'])
                if audience_phases:
                    self.assertIn('访客第一轮的密谈推理', request)
                response = ('访客第二轮的密谈推理' if audience_phases else '访客第一轮的密谈推理')
                audience_phases.append(response)
                return {**speech(text='访客公开发言', done=len(audience_phases)==2), 'content': '访客未送出的正文',
                        'reasoning_content': response}
            if host.clock() == 2:
                self.assertNotIn('维持周王室国策。', request)
                self.assertIn('访客决定带着旧计划赴会', request)
                self.assertIn('访客第二轮的密谈推理', request)
                self.assertNotIn('周王自己的密谈推理', request)
            if host.clock() == 3:
                previous = personal_requests[-1]
                self.assertEqual(previous, messages[:len(previous)])
                self.assertEqual(request.count('访客第二轮的密谈推理'), 1)
            personal_requests.append(deepcopy(messages))
            return {**reply(call('end', 'end_turn')), 'reasoning_content': '出发前就打算见周王'}

        def court(messages, tools):
            request = json.dumps(messages, ensure_ascii=False)
            self.assertNotIn('访客决定带着旧计划赴会', request)
            self.assertNotIn('访客第一轮的密谈推理', request)
            self.assertNotIn('访客未送出的正文', request)
            if 'end_audience' in tools:
                self.assertIn('访客公开发言', request)
                return {**speech(text='周王公开发言'),
                        'reasoning_content': '周王自己的密谈推理'}
            return reply(call('plan', 'plan', text='维持周王室国策。'),
                         call('end', 'end_turn', summary=summary))

        host = self.start(cfg, {'zhou': court, 'su': visitor, 'zhang': lambda *_: reply(call('end','end_turn'))})
        host.cycle()
        receipt = host.player(ZHOU).submit('court', {'action':'invite','diplomat':SU, 'text':'请来讨论变法'})
        self.assertEqual(receipt['data']['meeting'], 'completed')
        self.assertEqual(len(audience_phases), 2)
        self.assertIn('本轮结束后还剩 4 轮', reviews[0])
        self.assertIn('本轮结束后还剩 3 轮', reviews[1])
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            with self.assertRaises(SaveFormatError):
                host.save(path)
            host.cycle()
            host.save(path)
            host = GameHost.load(path, cfg)
            own = [row['text'] for row in host.diplomat_clients[SU].state.thoughts]
            self.assertEqual(own, ['出发前就打算见周王', '访客私下衡量是否赴会', '访客决定带着旧计划赴会',
                                   '访客第一轮的密谈推理', '访客第二轮的密谈推理'])
            self.assertEqual([row['text'] for row in host.clients[ZHOU].state.thoughts],
                             ['周王自己的密谈推理'] * 2)
            host.cycle()
            host.cycle()

    def test_invitation_counts_down_five_rounds_and_auto_declines_without_a_choice(self):
        reviews, ordinary = [], []

        def court(*_):
            return reply(call('plan', 'plan', text='维持周王室国策。'), call('end', 'end_turn'))

        def visitor(messages, tools):
            if 'decide_invitation' in tools:
                reviews.append(messages[-1]['content'])
                return {'content': '再考虑一下', 'reasoning_content': f'第{len(reviews)}轮考虑中'}
            ordinary.append(host.clock())
            if host.clock() == 1:
                self.assertIn('第5轮考虑中', json.dumps(messages, ensure_ascii=False))
            return reply(call('end', 'end_turn'))

        host = self.start(config(), {'zhou': court, 'su': visitor, 'zhang': lambda *_: reply(call('end','end_turn'))})
        host.cycle()
        result = host.player(ZHOU).submit('court', {'action':'invite','diplomat':SU})
        self.assertEqual(result['data']['meeting'], 'auto_declined')
        person = host.diplomat_call('read', SU)
        self.assertEqual(person['history'][-1]['action'], 'auto_decline_invitation')
        self.assertEqual(person['last_period'], 0)
        self.assertEqual(len(reviews), 5)
        for remaining, text in zip(range(4,-1,-1), reviews):
            self.assertIn(f'本轮结束后还剩 {remaining} 轮', text)
        host.cycle()
        self.assertEqual(ordinary, [0,1])

    def test_declined_summons_consumes_the_quota_and_reloads_at_the_next_boundary(self):
        cfg = config()

        def court(*_):
            return reply(call('plan', 'plan', text='维持周王室国策。'),
                         call('end', 'end_turn', summary='本回合已结束国事。'))

        def visitor(messages, tools):
            if 'decide_invitation' in tools:
                return reply(call('decline', 'decide_invitation', accept=False))
            return reply(call('end', 'end_turn'))

        host = self.start(cfg, {'zhou': court, 'su': visitor, 'zhang': visitor})
        host.cycle()
        palace = host.player(ZHOU)
        invitation = {'action': 'invite', 'diplomat': SU}
        self.assertFalse(palace.submit('court', {**invitation, 'text': '字' * 4001})['ok'])
        self.assertEqual(palace.query('diplomat_status')['invitations_remaining'], 1)
        self.assertEqual(palace.submit('court', invitation)['data']['meeting'], 'declined')
        self.assertEqual(host.diplomat_call('read', SU)['last_period'], 0)
        self.assertEqual(palace.query('diplomat_status')['invitations_remaining'], 0)
        self.assertFalse(palace.submit('court', {**invitation, 'diplomat': ZHANG})['ok'])

        host.cycle()
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            loaded = GameHost.load(path, cfg)
            self.assertEqual(loaded.to_save()['modules']['native:diplomats']['invited_at'], {ZHOU: 1})
            palace = loaded.player(ZHOU)
            self.assertEqual(palace.query('diplomat_status')['invitations_remaining'], 1)
            self.assertEqual(palace.submit('court', {**invitation, 'diplomat': ZHANG})['data']['meeting'], 'declined')

    def test_legacy_diplomats_get_the_full_guide_once_including_after_resume(self):
        cfg = config()
        guides = {ident: 0 for ident in ('su', 'zhang')}
        strategy_only = dict.fromkeys(guides, 0)
        requests = {ident: 0 for ident in guides}

        def court(*_):
            return reply(call('policy', 'plan', text='整顿内政'),
                         call('end', 'end_turn', summary='办完当前朝廷国事。'))

        def visitor(name):
            def act(messages, tools):
                requests[name] += 1
                self.assertNotIn(GUIDE_ORIGINAL, messages[0]['content'])
                self.assertNotIn(STRATEGY, messages[0]['content'])
                for message in messages:
                    if GUIDE in message['content']:
                        self.assertEqual(message['role'], 'user')
                        self.assertTrue(message['content'].endswith(GUIDE))
                        guides[name] += 1
                    elif STRATEGY in message['content']:
                        self.assertEqual(message['role'], 'user')
                        self.assertNotIn(GUIDE_ORIGINAL, message['content'])
                        strategy_only[name] += 1
                if requests[name] == 1:
                    return reply(call('cash', 'query', panel='state'))
                return reply(call('end', 'end_turn'))
            return act

        template = self.start(cfg, {'zhou': court, **{name: visitor(name) for name in guides}})
        data = template.to_save()
        data['modules']['native:diplomats'].pop('library_enabled')
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'legacy.json'
            path.write_text(json.dumps(data), encoding='utf-8')
            host = GameHost.load(path, cfg)
        turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
        self.assertEqual(turn.submit('query', {'panel': 'guide'})['data'], GUIDE)
        host.cycle()
        self.assertEqual(guides, {'su': 1, 'zhang': 1})
        self.assertEqual(requests, {'su': 2, 'zhang': 2})
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            host = GameHost.load(path, cfg)
            self.assertTrue(all(client.guide_revision == GUIDE_REVISION for client in host.diplomat_clients.values()))
            host.cycle()
            self.assertEqual(guides, {'su': 1, 'zhang': 1})
            self.assertEqual(requests, {'su': 3, 'zhang': 3})
            old = json.loads(path.read_text(encoding='utf-8'))
            model = old['modules']['native:diplomats']['people'][SU]['model_state']
            del model['state']['guide_revision']
            model['version'] = '1'
            path.write_text(json.dumps(old), encoding='utf-8')
            old_host = GameHost.load(path, cfg)
            old_host.cycle()
            self.assertEqual(guides, {'su': 2, 'zhang': 1})
            self.assertEqual(strategy_only, {'su': 0, 'zhang': 0})

            model['version'] = '2'
            model['state']['guide_seen'] = True
            path.write_text(json.dumps(old), encoding='utf-8')
            old_host = GameHost.load(path, cfg)
            old_host.cycle()
            self.assertEqual(guides, {'su': 2, 'zhang': 1})
            self.assertEqual(strategy_only, {'su': 1, 'zhang': 0})
            old_host.save(path)
            GameHost.load(path, cfg).cycle()
            self.assertEqual(strategy_only, {'su': 1, 'zhang': 0})

    def test_diplomats_buy_and_reread_published_reports_from_their_own_wallet(self):
        cfg = config()
        cfg['diplomats'][0]['start_gold'] = 2
        cfg['diplomats'][1]['start_gold'] = 1
        host = self.start(cfg, {
            'zhou': lambda *_: reply(call('plan', 'plan', text='发展经济'), call('end', 'end_turn')),
            'su': lambda *_: reply(call('end', 'end_turn')),
            'zhang': lambda *_: reply(call('end', 'end_turn')),
        })

        def turn(actor):
            return DiplomatTurn(host.session, host.diplomat_clients[actor], actor, ZHOU)

        result = turn(SU).submit('buy_report', {'target': QIN})
        self.assertFalse(result['ok'])
        self.assertIn('没有符合条件', result['message'])
        self.assertEqual(turn(SU).observe()['facts']['gold'], 2)

        for _ in range(10):
            host.cycle()

        su, zhang = turn(SU), turn(ZHANG)
        [published] = host.runtime.object_call(host.world, 'native:economy', 'reports', QIN)
        self.assertFalse(su.submit('buy_report', {'target': QIN, 'turn': published.end + 1})['ok'])
        self.assertFalse(su.submit('buy_report', {'target': ZHANG})['ok'])
        self.assertTrue(all(t.query('reports') == [] for t in (su, zhang)))
        self.assertEqual(su.observe()['facts']['gold'], 2)
        self.assertIn('资金不足', zhang.submit('buy_report', {'target': QIN})['message'])
        treasury = host.world.resources.balance(ZHOU, 'native:gold')
        result = su.submit('buy_report', {'target': '秦', 'turn': published.end})
        self.assertTrue(result['ok'], result)
        purchase = result['data']
        self.assertEqual((purchase['fee'], purchase['gold']), (2, 0))
        self.assertIn('GDP', host.diplomat_clients[SU].ui.receipt(result, {'target': QIN}))
        rendered = host.presentation.console.action(host.clock(), SU, 'buy_report', {'target': QIN},
                                                    result, {SU: '苏秦', QIN: '秦'})
        self.assertIn('已购买秦', rendered)
        self.assertEqual((purchase['report']['owner'], purchase['report']['end']), (QIN, published.end))
        self.assertIn('已购买', su.submit('buy_report', {'target': QIN})['message'])
        self.assertEqual(host.world.resources.balance(ZHOU, 'native:gold'), treasury)
        self.assertEqual(zhang.query('reports'), [])
        self.assertFalse(zhang.submit('query', {'panel': 'reports', 'arguments': {'target': QIN}})['ok'])

        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            host = GameHost.load(path, cfg)
            su = turn(SU)
            self.assertEqual(su.query('reports'), [{'target': QIN, 'turn': published.end, 'period': host.clock()}])
            self.assertEqual(su.query('reports', {'target': QIN}), purchase['report'])
            self.assertEqual(su.query('reports', {'target': '秦', 'turn': published.end}), purchase['report'])
            self.assertEqual(su.observe()['facts']['gold'], 0)
            self.assertEqual(turn(ZHANG).observe()['facts']['gold'], 1)
            self.assertTrue(su.submit('end_turn', {})['ok'])
            self.assertFalse(su.submit('buy_report', {'target': CHU})['ok'])

    def test_observer_grant_is_private_and_survives_a_save_at_the_same_boundary(self):
        cfg = config()
        self.enterContext(patch('mods.dlc.diplomats.office.DEBUT_TURN', 0))
        host = GameHost.new(cfg)
        gold = 'native:gold'
        treasury = host.runtime.object_call(host.world, gold, 'balance', ZHOU)
        with self.assertRaisesRegex(ValueError, '只能是金币'):
            host.subsidize('苏秦', {'native:food': 100})

        self.assertEqual(host.runtime.object_call(host.world, gold, 'balance', ZHOU), treasury)
        with TemporaryDirectory() as directory, patch('mp_run.CONSOLE', Mock(panel_on=True)) as console:
            observer = Observer(host, Path(directory) / 'journal.md')
            self.assertTrue(command(host, '打赏 苏秦 金100', observer))
            self.assertIn('已向 苏秦 补助', console.write.call_args.args[0])
            self.assertIn('已向 苏秦 补助', observer.path.read_text())
            self.assertEqual(host.runtime.object_call(host.world, gold, 'balance', ZHOU), treasury)
            path = Path(directory) / 'session.json'
            host.save(path)
            restored = GameHost.load(path, cfg)
        self.assertEqual(restored.clock(), host.clock())
        self.assertEqual(restored.diplomat_call('read', ZHANG)['gold'], 200)
        person = restored.diplomat_call('read', SU)
        self.assertEqual(person['gold'], 300)
        self.assertEqual(person['inbox'], [
            {'from': 'observer', 'kind': 'gift', 'period': 0, 'sender': '神秘人',
             'text': '观战方赠金', 'amount': 100},
        ])
        self.assertEqual(person['evidence']['income'][-1],
                         {'period': 0, 'source': 'observer', 'kind': 'gift', 'amount': 100})

    def test_observer_update_letters_survive_restart_and_reach_each_diplomat(self):
        cfg = config()

        def court(*_):
            return reply(call('plan', 'plan', text='整顿内政'),
                         call('end', 'end_turn', summary='本回合的政务已处理。'))

        def idle(*_):
            return reply(call('end', 'end_turn'))

        host = self.start(cfg, {'zhou': court, 'su': idle, 'zhang': idle})
        with TemporaryDirectory() as directory, patch('mp_run.echo_line'):
            path = Path(directory) / 'session.json'
            observer = Observer(host, Path(directory) / 'journal.md')
            self.assertTrue(command(host, 'send 苏秦 书信下一回合送达。', observer))
            self.assertTrue(command(host, f'send {ZHANG} 书信延迟已调整。', observer))
            self.assertIn('已寄信 苏秦，第 1 回合送达', observer.path.read_text())
            self.assertIn('已寄信 张仪，第 1 回合送达', observer.path.read_text())
            host.save(path)
            host = GameHost.load(path, cfg)
            self.assertEqual(host.diplomat_call('read', SU)['inbox'], [])
            self.assertEqual(host.diplomat_call('read', ZHANG)['inbox'], [])
            host.cycle()
            host.save(path)
            host = GameHost.load(path, cfg)
            for ident, text in ((SU, '书信下一回合送达。'), (ZHANG, '书信延迟已调整。')):
                person = host.diplomat_call('read', ident)
                self.assertEqual(person['inbox'], [
                    {'from': 'observer', 'kind': 'letter', 'period': 0, 'sender': '神秘人', 'text': text, 'unread': True},
                ])
                self.assertEqual(person['gold'], 200)
                self.assertEqual(person['evidence']['letters'], [])

    def test_unread_letter_and_gift_source_survive_an_audience_and_restart(self):
        cfg = config(ministers=True)
        letter = '此信只有纵横家可以看。' + '路远。' * 130 + '信尾应完整显示。'
        court_replies = []

        def minister(messages, tools):
            if 'end_audience' in tools:
                request = json.loads(messages[-1]['content'])
                self.assertNotIn(letter, str(messages))
                self.assertNotIn('游戏观战方', str(messages))
                court_replies.append(request['meeting']['round'])
                if len(court_replies) == 1:
                    return {'content': None}
                if len(court_replies) == 2:
                    self.assertIn('模型未返回发言正文', request['retry'])
                    return speech(text='言' * 6001, award=99)
                self.assertIn('发言有 6001 字，超过 6000 字上限', request['retry'])
                self.assertEqual(len(transcript_entries(messages)), 1)
                return speech(text='言' * 6000, award=7)
            if host.clock() == 0 and host.clients[ZHOU].requests == [None, None, None]:
                return reply(call('plan', 'ask_monarch', reason='制定开局国策'))
            if host.clock() == 1 and not court_replies:
                return reply(call('accept', 'court', action='accept', diplomat=SU))
            return reply(call('end', 'end_turn', summary='办完本期国事。'))

        def su(messages, tools):
            if 'end_audience' in tools:
                private = current_panels(messages)
                self.assertIn('未读来信 1 封', private)
                self.assertIn(letter, private)
                self.assertIn('游戏观战方以「神秘人」名义赠你100', private)
                return speech(text='请首辅核实。', done=True)
            return reply(call('end', 'end_turn'))

        host = self.start(cfg, {'zhou': minister, 'su': su, 'zhang': lambda *_: reply(call('end', 'end_turn')),
                                'king': lambda *_: reply(*policy_calls(),call('delegate','hand_back',summary='请按国策执行'))})
        host.send(SU, letter)
        host.send(ZHANG, '张仪的未读来信。')
        host.subsidize(SU, {'native:gold': 100})
        host.cycle()
        turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
        self.assertTrue(turn.submit('request_audience', {'role': 'minister', 'text': '请见首辅。'})['ok'])
        host.cycle()
        self.assertEqual(court_replies, [1, 1, 1])
        state = host.diplomat_call('read', SU)
        meeting = next(row for row in state['history'] if row['action'] == 'audience')
        self.assertFalse(meeting['interrupted'])
        self.assertEqual(len(meeting['turns']), 2)
        self.assertEqual(state['gold'], 307)

        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            resumed = GameHost.load(path, cfg)
            history = resumed.diplomat_call('read', SU)['history']
            saved_meeting = next(row for row in history if row['action'] == 'audience')
            self.assertEqual(saved_meeting['turns'][-1]['text'], '言' * 6000)
            turn = DiplomatTurn(resumed.session, resumed.diplomat_clients[SU], SU, ZHOU)
            self.assertEqual(turn.query('state')['unread_count'], 1)
            self.assertIn(letter, [row['text'] for row in turn.submit('query', {'panel': 'inbox'})['data']])
            self.assertEqual(turn.query('state')['unread_count'], 0)
            resumed.save(path)
            resumed = GameHost.load(path, cfg)
            self.assertFalse(resumed.diplomat_call('read', SU)['inbox'][-1].get('unread'))
            self.assertTrue(resumed.diplomat_call('read', ZHANG)['inbox'][-1]['unread'])

    def test_peer_letter_waits_for_next_round_even_if_the_recipient_acts_later(self):
        text = '请下回合商量怎么游说秦王。'
        visits = []

        def court(*_):
            return reply(call('policy', 'plan', text='整顿内政'),
                         call('end', 'end_turn', summary='本回合的政务已处理。'))

        def su(messages, tools):
            if host.clock() == 0:
                return reply(call('letter', 'write_letter', target=ZHANG, text=text),
                             call('end', 'end_turn'))
            return reply(call('end', 'end_turn'))

        def zhang(messages, tools):
            panel = messages[-1]['content']
            self.assertIn('张仪的纵横家面板', panel)
            visits.append((host.clock(), [text] if text in panel else []))
            return reply(call('end', 'end_turn'))

        host = self.start(config(), {'zhou': court, 'su': su, 'zhang': zhang})
        host.cycle()
        self.assertEqual(visits, [(0, [])])
        self.assertEqual([row['text'] for row in host.diplomat_call('read', ZHANG)['inbox']], [text])
        host.cycle()
        self.assertEqual(visits, [(0, []), (1, [text])])
        self.assertEqual(len(host.diplomat_call('read', ZHANG)['inbox']), 1)

    def test_peer_letters_charge_sender_and_reach_a_traveler_privately(self):
        cfg = config()
        cfg['diplomats'][1]['start_gold'] = 1

        def court(*_):
            return reply(call('policy', 'plan', text='整顿内政'),
                         call('end', 'end_turn', summary='办完当前朝廷国事。'))

        def idle(*_):
            return reply(call('end', 'end_turn'))

        def walk(*_):
            return reply(call('walk', 'travel', target=QIN, mode='walk'))

        host = self.start(cfg, {'zhou': court, 'su': idle, 'zhang': walk})
        host.cycle()
        self.assertIsNone(host.diplomat_call('read', ZHANG)['host'])
        sender = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
        contacts = sender.submit('query', {'panel': 'contacts'})['data']
        self.assertEqual(contacts['diplomats'], [{'id': ZHANG, 'name': '张仪'}])
        self.assertIn({'id': QIN, 'name': '秦'}, contacts['nations'])
        text = '核对采样回合再转告我'
        mail = sender.submit('write_letter', {'target': ZHANG, 'text': text})
        self.assertTrue(mail['ok'], mail)
        self.assertEqual((mail['data']['fee'], mail['data']['arrival']), (1, 2))
        self.assertFalse(sender.submit('write_letter', {'target': SU, 'text': '给自己写信'})['ok'])
        self.assertFalse(sender.submit('write_letter', {'target': 'diplomat:absent', 'text': '找不到收信人'})['ok'])
        self.assertEqual(host.diplomat_call('read', SU)['gold'], 199)
        receiver = host.diplomat_call('read', ZHANG)
        self.assertEqual(receiver['gold'], 1)
        self.assertEqual(receiver['inbox'], [])
        self.assertEqual(receiver['evidence']['letters'], [])
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'in-flight.json'
            host.save(path)
            loaded = GameHost.load(path, cfg)
            self.assertEqual(loaded.to_save(), host.to_save())
            host = loaded
        for actor in (ZHOU, QIN):
            messages = host.player(actor).query('intel')
            self.assertFalse(any(row.get('kind') == 'diplomat-letter' for row in messages))
            self.assertNotIn(text, json.dumps(host.player(actor).query('news'), ensure_ascii=False))
        self.assertTrue(host.player(ZHOU).submit('court', {'action': 'spy', 'diplomat': SU})['ok'])
        host.cycle()
        source = host.player(ZHOU).query('diplomat_status')
        self.assertEqual(source['investigations'][0]['evidence']['letters'], [
            {'period': 1, 'diplomat': ZHANG, 'name': '张仪', 'direction': 'sent', 'text': text},
        ])
        self.assertEqual(host.player(QIN).query('diplomat_status')['investigations'], [])
        receiver = host.diplomat_call('read', ZHANG)
        self.assertEqual(receiver['inbox'], [
            {'period': 1, 'from': SU, 'sender': '苏秦', 'kind': 'letter', 'text': text, 'unread': True},
        ])
        self.assertEqual(receiver['evidence']['letters'], [
            {'period': 2, 'diplomat': SU, 'name': '苏秦', 'direction': 'received', 'text': text},
        ])
        self.assertEqual(receiver['journey']['letters_waiting'], 1)
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            loaded = GameHost.load(path, cfg)
            self.assertEqual(loaded.to_save(), host.to_save())
            self.assertEqual(loaded.diplomat_call('read', ZHANG)['inbox'], receiver['inbox'])

    def test_walker_redirects_to_actual_captor_and_gets_notices_on_arrival(self):
        cfg = config()
        cfg['diplomats'][0]['start_gold'] = 1
        visits = []

        def court(*_):
            return reply(call('policy', 'plan', text='办好本国国事'),
                         call('end', 'end_turn', summary='完成本回合的本国政务。'))

        def traveler(messages, tools):
            visits.append(messages[-1]['content'])
            if len(visits) == 1:
                return reply(call('walk', 'travel', target=QIN, mode='walk'))
            return reply(call('end', 'end_turn'))

        host = self.start(cfg, {'zhou': court, 'su': traveler,
                                'zhang': lambda *_: reply(call('end', 'end_turn'))})
        predicted_arrival = host.diplomat_call('quote', SU, QIN)['walk_turns']
        self.assertGreater(predicted_arrival, 2)
        host.cycle()
        self.assertEqual(len(visits), 1)
        self.assertTrue(visits[0].startswith('现在是第 0 回合，你在周的旅店里。'))
        sender = DiplomatTurn(host.session, host.diplomat_clients[ZHANG], ZHANG, ZHOU)
        self.assertTrue(sender.submit('write_letter', {'target': SU, 'text': '到站后约个时间谈。'})['ok'])
        self.assertTrue(host.player(QIN).submit('court', {'action': 'letter', 'diplomat': SU, 'text': '欢迎来秦。'})['ok'])
        for hall in host.world.buildings.snapshot().instances:
            if hall.kind == 'native:town-hall':
                tile = host.world.territory.get(hall.site)
                if tile.owner == QIN:
                    host.world.military._claim(CHU, *tile.tile.position)
        host.cycle()
        self.assertNotIn(QIN, host.actors())
        person = host.diplomat_call('read', SU)
        self.assertIsNone(person['host'])
        self.assertEqual(person['notices'], [])
        self.assertEqual(person['journey']['arrival'], predicted_arrival)
        self.assertEqual(person['journey']['redirects'], [
            {'source': QIN, 'destination': CHU, 'captor': CHU},
        ])
        self.assertEqual(person['journey']['letters_waiting'], 2)
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            loaded = GameHost.load(path, cfg)
            self.assertEqual(loaded.diplomat_call('read', SU)['journey'], person['journey'])
            while loaded.clock() < predicted_arrival:
                loaded.cycle()
            self.assertEqual(len(visits), 1)
            arrived = loaded.diplomat_call('read', SU)
            self.assertEqual(arrived['host'], CHU)
            self.assertIsNone(arrived['journey'])
            change, mail = arrived['notices']
            self.assertEqual((change['period'], change['kind'], change['destination']),
                             (predicted_arrival, 'destination_extinct', CHU))
            self.assertIn('秦已灭国', change['text'])
            self.assertIn('楚占领了该国最后一座市政厅', change['text'])
            self.assertEqual((mail['period'], mail['kind'], mail['count']), (predicted_arrival, 'travel_mail', 2))
            self.assertEqual([m['from'] for m in arrived['inbox']], [QIN, ZHANG])
            loaded.cycle()
            self.assertEqual(len(visits), 2)
            self.assertIn('欢迎来秦', visits[-1])
            self.assertIn('到站后约个时间谈', visits[-1])
            self.assertIn(f'楚首辅面板 · 第 {predicted_arrival} 回合当下', visits[-1])
            self.assertTrue(visits[-1].startswith(f'现在是第 {predicted_arrival} 回合，你在楚的旅店里。'))
            for notice in arrived['notices']:
                self.assertIn(notice['text'], visits[-1])

    def test_strategy_book_is_private_required_at_opening_and_five_turns_and_diplomats_overlap(self):
        cfg = config()
        cfg.pop('diplomat_strategy_book')
        together = Barrier(2, timeout=5)
        plans = {'text': '愿魏楚共拒齐。\n先问楚王愿否在休战结束前出使魏国。'}
        display = []

        def diplomat(messages, tools):
            self.assertIn('revise_strategy', tools)
            period = host.clock()
            opening = messages[0]['content']
            self.assertIn('外交理想', opening)
            if period == 0:
                together.wait()
            if period in (0, 5):
                self.assertIn('本回合须修订', messages[-1]['content'])
                return reply(call('premature', 'end_turn'), call('plan', 'revise_strategy', **plans),
                             call('finish', 'end_turn'))
            self.assertIn(plans['text'], messages[-1]['content'])
            self.assertNotIn('当前选择', messages[-1]['content'])
            return reply(call('finish', 'end_turn'))

        host = self.start(cfg, {
            'zhou': lambda *_: reply(call('policy','plan',text='维持周王室国策。'), call('end','end_turn')),
            'su': diplomat, 'zhang': diplomat,
        })
        self.assertIsNone(host.diplomat_call('strategy_status', SU)['book'])
        no_plan = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
        self.assertFalse(no_plan.submit('travel', {'target': QIN, 'mode': 'walk'})['ok'])
        self.assertFalse(no_plan.submit('revise_strategy', {**plans, 'mode': 'wait'})['ok'])

        def observer(actor, event, payload):
            if event == 'diplomat' and payload['event'] == 'receipt':
                display.append((actor, payload['fields']['receipt']))

        with TemporaryDirectory() as directory, patch('mp_run.CONSOLE', None), patch('mp_run.echo_line') as screen:
            terminal = Observer(host, Path(directory) / 'journal.md')
            def show(actor, event, payload):
                observer(actor, event, payload)
                terminal.model_event(actor, event, payload)

            host.cycle(watch_diplomats=True, on_model=show)
            revisions = [entry.args[0] for entry in screen.call_args_list
                         if '◇ 修订纵横战略书' in entry.args[0]]
        self.assertEqual(len(revisions), 2)
        for revision in revisions:
            self.assertIn(plans['text'], revision)
            self.assertNotIn('完整内容见日志', revision)
        self.assertEqual([actor for actor, _ in display], [SU]*3+[ZHANG]*3)
        self.assertEqual([row['ok'] for _,row in display], [False,True,True]*2)
        self.assertEqual(host.diplomat_call('strategy_status', SU)['next_review'], 5)
        court = host.player(ZHOU).observe()['facts']
        self.assertNotIn(plans['text'], json.dumps(court, ensure_ascii=False))
        for _ in range(4):
            host.cycle()
        with TemporaryDirectory() as directory:
            saved = Path(directory) / 'strategy.json'
            host.save(saved)
            host = GameHost.load(saved, cfg)
        self.assertTrue(host.diplomat_call('strategy_status', SU)['review_due'])
        host.cycle()
        for actor in (SU, ZHANG):
            result = host.diplomat_call('strategy_status', actor)
            self.assertEqual((result['book']['period'], result['next_review']), (5, 10))

    def test_reading_remains_available_without_titles(self):
        with TemporaryDirectory() as directory:
            cfg = {**config(), 'diplomat_library': str(Path(directory) / 'books.sqlite3')}
            cfg['diplomats'] = cfg['diplomats'][:1]
            host = self.start(cfg, idle_handlers(), opening_rules=True)

            def read(book, **paging):
                turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
                receipt = turn.submit('query', {'panel': 'book', 'arguments': {'id': book, **paging}})
                self.assertTrue(receipt['ok'], receipt)
                return receipt['data']

            book = host.session.publish_book(SU, '读书样例', '见闻', '字' * 12001)['id']
            read(book, limit=5500)
            read(book, offset=5501, limit=20000)
            self.assertEqual(read(book, offset=5500, limit=1)['text'], '字')
            self.assertEqual(len(read(book, limit=20000)['text']), 12001)
            self.assertFalse({'academic','reading','travel_rank'} & host.diplomat_call('read', SU).keys())
            visitor = host.player(ZHOU).query('diplomat_status')['visitors'][0]
            self.assertNotIn('academic_title', visitor)
            self.assertNotIn('travel_title', visitor)

    def test_diplomats_debut_at_ten_and_court_opens_at_twenty(self):
        summoned = []

        def visitor(messages, tools):
            if 'decide_invitation' in tools:
                summoned.append(host.clock())
                return reply(call('decline', 'decide_invitation', accept=False))
            if 'end_audience' in tools:
                return speech('愿呈策。', done=True)
            return reply(call('end', 'end_turn'))

        def court(messages, tools):
            if 'end_audience' in tools:
                return speech('已听明白。', done=True)
            return idle_court()

        cfg = config()
        host = self.start(cfg, {'zhou': court, 'su': visitor, 'zhang': visitor},
                          opening_rules=True, debut_rules=True)
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'session.json'
            host.save(path)
            host = GameHost.load(path, cfg)
        palace = host.player(ZHOU)
        for period in range(10):
            self.assertEqual(host.clock(), period)
            status = palace.query('diplomat_status')
            self.assertEqual((status['visitors'], status['contacts']), ([], []))
            self.assertEqual(status['invitations_remaining'], 0)
            for action in ('invite', 'accept'):
                result = palace.submit('court', {'action': action, 'diplomat': SU})
                self.assertFalse(result['ok'], result)
                self.assertIn('登场', result['message'])
            self.assertFalse(palace.submit('court', {'action': 'letter', 'diplomat': SU,
                                                     'text': '尚未登场的来信'})['ok'])
            with self.assertRaises(ValueError):
                host.diplomat_call('read', SU)
            host.cycle()
        self.assertEqual(host.clock(), 10)
        self.assertEqual(summoned, [])
        status = palace.query('diplomat_status')
        self.assertEqual([row['name'] for row in status['visitors']], ['苏秦', '张仪'])
        self.assertEqual({row['name'] for row in status['contacts']}, {'苏秦', '张仪'})
        self.assertTrue(any(row['kind'] == 'diplomat-arrival' and row['period'] == 10
                            for row in palace.query('news')))
        turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
        self.assertEqual(host.diplomat_call('read', SU)['gold'], 200)
        for period in range(10, 20):
            self.assertEqual(host.clock(), period)
            self.assertEqual(palace.query('diplomat_status')['invitations_remaining'], 0)
            for action in ('invite', 'accept'):
                result = palace.submit('court', {'action': action, 'diplomat': SU})
                self.assertFalse(result['ok'], result)
                self.assertIn('第 20 回合', result['message'])
            turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
            self.assertFalse(turn.submit('request_audience', {'role':'monarch', 'text': '愿见君主'})['ok'])
            self.assertFalse(turn.submit('write_letter', {'target': ZHOU, 'text': '愿呈策'})['ok'])
            if period == 10:
                self.assertTrue(turn.submit('write_letter', {'target': ZHANG, 'text': '约同行'})['ok'])
                self.assertTrue(palace.submit('court', {'action': 'letter', 'diplomat': SU, 'text': '朝廷来信'})['ok'])
            host.cycle()
        self.assertEqual(host.clock(), 20)
        self.assertEqual(summoned, [])
        self.assertEqual(palace.query('diplomat_status')['invitations_remaining'], 1)
        turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
        self.assertTrue(turn.submit('write_letter', {'target': ZHOU, 'text': '愿呈策'})['ok'])
        self.assertTrue(turn.submit('request_audience', {'role':'monarch', 'text': '愿见君主'})['ok'])
        self.assertIn('已请求接见', palace.submit('court', {'action': 'invite', 'diplomat': SU})['message'])
        result = palace.submit('court', {'action': 'accept', 'diplomat': SU})
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['data']['meeting'], 'completed')
        self.assertEqual(palace.submit('court', {'action': 'invite', 'diplomat': ZHANG})['data']['meeting'], 'declined')
        self.assertEqual(summoned, [20])
        self.assertEqual(host.diplomat_call('read', ZHANG)['inbox'][0]['text'], '约同行')
        self.assertEqual(host.diplomat_call('read', SU)['inbox'][0]['text'], '朝廷来信')

    def test_legacy_eight_round_audience_survives_load(self):
        cfg = config()
        saved = self.start(cfg, idle_handlers()).to_save()
        person = saved['modules']['native:diplomats']['people'][SU]
        turns = [{'speaker': role, 'text': f'第 {n} 轮'} for n in range(1, 9)
                 for role in ('diplomat', 'monarch')]
        person['history'].append({'action': 'audience', 'period': 0, 'host': ZHOU,
                                  'role': 'monarch', 'turns': turns, 'interrupted': False})
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'legacy.json'
            path.write_text(json.dumps(saved), encoding='utf-8')
            loaded = GameHost.load(path, cfg)
            self.assertEqual(loaded.diplomat_call('read', SU)['history'][-1]['turns'], turns)

    def test_legacy_strategy_and_titles_migrate_on_load(self):
        cfg = {**config(), 'diplomat_strategy_book': True}
        host = self.start(cfg, idle_handlers())
        legacy = host.to_save()
        person = legacy['modules']['native:diplomats']['people'][SU]
        person.update(academic={'level':2}, travel_rank={'level':1}, reading={})
        fields = ('international','strongest','weakest','needs_me','offer','five_turns','situation')
        person['strategy_book'] = dict.fromkeys(fields, '保全楚国。')
        person['strategy_book'].update(period=0, mode='lobby')
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'legacy.json'
            path.write_text(json.dumps(legacy), encoding='utf-8')
            loaded = GameHost.load(path, cfg)
            new = loaded.to_save()['modules']['native:diplomats']['people'][SU]
            self.assertFalse({'academic','travel_rank','reading'} & new.keys())
            self.assertEqual(new['strategy_book'], {'period':0, 'text':'\n\n'.join(['保全楚国。']*7)})
            turn = DiplomatTurn(loaded.session, loaded.diplomat_clients[SU], SU, ZHOU)
            self.assertFalse(turn.submit('revise_strategy', {'text':'   '})['ok'])
            self.assertEqual(turn.tools['revise_strategy'].schema()['function']['parameters']['required'], ['text'])
            self.assertTrue(turn.submit('revise_strategy', {'text':'暂留周室。'})['ok'])
            result = turn.submit('travel', {'target':QIN, 'mode': 'walk'})
            self.assertTrue(result['ok'], result)
            self.assertNotIn('travel_title', result['data'])

    def test_peer_meeting_is_immediate_consent_but_next_turn_dialogue(self):
        for outcome in ('meet', 'leave', 'decline'):
            with self.subTest(outcome=outcome), TemporaryDirectory() as directory:
                cfg = config()
                witness = 'diplomat:witness'
                cfg['diplomats'].append({'id': witness, 'name': '公孙衍', **profile('witness')})
                events = []
                regular = []
                policy = '周王室密议储粮与练兵。'

                def court(messages, tools):
                    if host.clock() == 1:
                        events.append('court')
                        self.assertNotIn('密议原文', json.dumps(messages, ensure_ascii=False))
                    return reply(call('plan', 'plan', text=policy),
                                 call('end', 'end_turn', summary='本期政务完成。'))

                def su(messages, tools):
                    if 'end_audience' in tools:
                        self.assertEqual('review_audience' in tools, messages[-2]['role'] != 'tool')
                        self.assertIn('request_meeting', str(messages))
                        self.assertIn('第 1 回合开始', messages[0]['content'])
                        if messages[-2]['role'] != 'tool':
                            panel = current_panels(messages)
                            self.assertIn('周首辅面板', panel)
                            self.assertNotIn(policy, panel)
                            return reply(call('hidden-plan', 'review_audience', panel='plan'))
                        details = json.loads(messages[-2]['content'])
                        self.assertIn('该节不在会谈共享面板里', details['error'])
                        self.assertNotIn(policy, messages[-1]['content'])
                        events.append('speech:su')
                        return speech('密议原文', done=True)
                    regular.append((host.clock(), SU))
                    if host.clock() != 0:
                        return reply(call('end', 'end_turn'))
                    return reply(call('ask', 'request_meeting', target='张仪', text='谈连横'),
                                 call('again', 'request_meeting', target=ZHANG, text='第二场') if outcome == 'meet' else
                                 call('state', 'query', panel='state'),
                                 call('go', 'travel', target=QIN, mode='walk') if outcome == 'leave' else call('end', 'end_turn'))

                def zhang(messages, tools):
                    if 'decide_invitation' in tools:
                        body = json.dumps(messages, ensure_ascii=False)
                        self.assertIn('第 1 回合开始时双方直接进入密谈', body)
                        self.assertIn('任何一方提前离开', body)
                        events.append('consent')
                        return reply(call('consent', 'decide_invitation', accept=outcome != 'decline'))
                    if 'end_audience' in tools:
                        self.assertEqual(tools, ['speak', 'end_audience', 'review_audience'])
                        self.assertIn('密议原文', json.dumps(transcript_entries(messages), ensure_ascii=False))
                        events.append('speech:zhang')
                        return speech('只记在双方的回覆')
                    regular.append((host.clock(), ZHANG))
                    return reply(call('end', 'end_turn'))

                host = self.start(cfg, {'zhou': court, 'su': su, 'zhang': zhang, 'witness': idle_diplomat},
                                  opening_rules=True)
                trace = []

                def observe(actor, event, fields):
                    if event == 'diplomat' and fields['event'] == 'receipt':
                        trace.append(fields['fields']['receipt'])
                    if event == 'audience' and fields['stage'] == 'spoken':
                        self.assertTrue(fields['peer'])

                host.cycle(watch_diplomats=True, on_model=observe)
                self.assertEqual(events, ['consent'])
                invitation, *rest = [row for row in trace if row['action'] == 'request_meeting']
                self.assertTrue(invitation['ok'])
                self.assertEqual(invitation['data']['accepted'], outcome != 'decline')
                if outcome == 'meet':
                    self.assertIn('第 1 回合开始时双方直接进入密谈', invitation['message'])
                    self.assertEqual(len(rest), 1)
                    self.assertFalse(rest[0]['ok'])
                self.assertEqual(set(regular), {(0, SU), (0, ZHANG)})
                path = Path(directory) / 'peer.json'
                host.save(path)
                host = GameHost.load(path, cfg)
                zone = QIN if outcome == 'leave' else ZHOU
                visitor = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, zone)
                if outcome == 'leave':
                    self.assertFalse(visitor.submit('request_meeting', {'target': ZHANG, 'text': '远程约谈'})['ok'])
                host.cycle(watch_diplomats=True, on_model=observe)
                if outcome == 'meet':
                    self.assertEqual(events, ['consent', 'speech:su', 'speech:zhang', 'court'])
                    self.assertEqual(set(regular), {(0, SU), (0, ZHANG)})
                    for actor in (SU, ZHANG):
                        row, = [entry for entry in host.diplomat_call('read', actor)['history']
                                if entry['action'] == 'peer_meeting']
                        self.assertEqual([turn['speaker'] for turn in row['turns']], [SU, ZHANG])
                    self.assertNotIn('密议原文', str(host.diplomat_call('read', witness)))
                    self.assertNotIn('密议原文', str(host.player(ZHOU).query('diplomat_status')))
                else:
                    self.assertEqual(events, ['consent', 'court'])
                    self.assertIn((1, ZHANG), regular)
                    self.assertEqual((1, SU) in regular, outcome != 'leave')
                    if outcome == 'leave':
                        for actor in (SU, ZHANG):
                            person = host.diplomat_call('read', actor)
                            notice, = [row for row in person['notices'] if row['kind'] == 'peer_meeting_cancelled']
                            self.assertIn('苏秦提前离开', notice['text'])
                            self.assertNotIn('张仪提前离开', notice['text'])
                self.assertFalse(host.to_save()['modules']['native:diplomats'].get('peer_meetings'))

    def test_library_publishes_in_normal_turn_and_future_games_read_it(self):
        text = '修军屯，要先数清哪几支兵能免供。\n' * 450

        def court(*_):
            return reply(call('policy', 'plan', text='以本国产出安排建设'),
                         call('end', 'end_turn', summary='办完当前国事并留存账目。'))

        def author(messages, tools):
            self.assertIn('write_book', tools)
            self.assertIn('空闲时可以用 query(panel=library)', messages[0]['content'])
            self.assertFalse(any(GUIDE_ORIGINAL in m['content'] or STRATEGY in m['content'] for m in messages))
            return reply(call('publish', 'write_book', title='军屯见闻', category='谋略', text=text),
                         call('end', 'end_turn'))

        def idle(*_):
            return reply(call('end', 'end_turn'))

        with TemporaryDirectory() as directory:
            file = Path(directory) / 'collection' / 'books.sqlite3'
            cfg = {**config(), 'diplomat_library': str(file)}
            first = self.start(cfg, {'zhou': court, 'su': author, 'zhang': idle})
            self.assertFalse(file.exists())
            first.cycle()
            self.assertTrue(file.is_file())
            self.assertEqual(first.diplomat_call('read', SU)['gold'], 200)
            original_game = first.to_save()['host']['audit_stream']

            future = GameHost.new({**cfg, 'seed': 175, 'diplomats': [
                {**cfg['diplomats'][1], 'id': 'diplomat:gongsun', 'name': '公孙衍'},
            ]})
            reader_id = 'diplomat:gongsun'
            reader = DiplomatTurn(future.session, future.diplomat_clients[reader_id], reader_id, ZHOU)
            self.assertIn('library', reader.submit('query', {'panel': 'panels'})['data'])
            search = {'panel': 'library', 'arguments': {'category': '谋略', 'keyword': '修军屯，要先数清'}}
            catalogue = reader.submit('query', search)['data']
            self.assertEqual(len(catalogue['books']), 1)
            entry = catalogue['books'][0]
            self.assertEqual((entry['title'], entry['author'], entry['game'], entry['period']),
                             ('军屯见闻', '苏秦', original_game, 0))
            self.assertGreater(entry['characters'], 4000)
            self.assertNotEqual(future.to_save()['host']['audit_stream'], original_game)
            body, offset = '', 0
            while offset is not None:
                page = reader.submit('query', {'panel': 'book',
                                     'arguments': {'id': entry['id'], 'offset': offset, 'limit': 1700}})
                self.assertTrue(page['ok'], page)
                body += page['data']['text']
                offset = page['data']['next_offset']
            self.assertEqual(body, text)
            self.assertFalse(future.player(ZHOU).submit('write_book', {'title': '越权', 'text': '尝试'})['ok'])
            with self.assertRaises(ValueError):
                future.player(ZHOU).query('query', {'panel': 'library'})

            save = Path(directory) / 'future.json'
            future.save(save)
            resumed = GameHost.load(save, future.cfg)
            reopened = DiplomatTurn(resumed.session, resumed.diplomat_clients[reader_id], reader_id, ZHOU)
            self.assertEqual(reopened.submit('query', search)['data'], catalogue)

            copy = first.to_save()
            copy['modules']['native:diplomats'].pop('library_enabled')
            old_save = Path(directory) / 'old.json'
            old_save.write_text(json.dumps(copy), encoding='utf-8')
            legacy = GameHost.load(old_save, cfg)
            old_turn = DiplomatTurn(legacy.session, legacy.diplomat_clients[SU], SU, ZHOU)
            self.assertNotIn('write_book', old_turn.tools)
            self.assertFalse(old_turn.submit('query', {'panel': 'library'})['ok'])
            self.assertFalse(old_turn.submit('write_book', {'title': '旧局', 'text': '旧局'})['ok'])

    def test_shared_library_handles_concurrent_publication_and_paging(self):
        cfg = config()
        with TemporaryDirectory() as directory:
            cfg['diplomat_library'] = str(Path(directory) / 'books.sqlite3')
            shared = self.start(cfg, {name: lambda *_: reply(call('end', 'end_turn'))
                                      for name in ('zhou', 'su', 'zhang')})
            # Separate host objects use separate connections even when retrying the same saved campaign.
            save = Path(directory) / 'session.json'
            shared.save(save)
            recovered = GameHost.load(save, cfg)
            turns = [DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
                     for host in (shared, recovered)]
            args = {'title': '列国笔记', 'category': '历史', 'text': '楚、秦战线的三次变化。'}
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda turn: turn.submit('write_book', args), turns))
            self.assertTrue(all(item['ok'] for item in results), results)
            self.assertEqual(sorted(item['data']['published'] for item in results), [False, True])
            self.assertEqual(results[0]['data']['id'], results[1]['data']['id'])
            turn = turns[0]
            second = turn.submit('write_book', {'title': '别册', 'text': '造船的见闻。'})
            self.assertTrue(second['ok'], second)
            page_one = turn.submit('query', {'panel': 'library', 'arguments': {'limit': 1}})['data']
            self.assertEqual(page_one['books'][0]['title'], '别册')
            page_two = turn.submit('query', {'panel': 'library',
                                            'arguments': {'limit': 1, 'cursor': page_one['next_cursor']}})['data']
            self.assertEqual(page_two['books'][0]['title'], '列国笔记')
            starter_books = turn.submit('query', {'panel': 'library',
                  'arguments': {'limit': 8, 'cursor': page_two['next_cursor']}})['data']
            books = starter_books['books']
            self.assertEqual((books[0]['id'], books[0]['category']), ('book:zhanguo-diplomat-persuasion-06', '寓言'))
            self.assertEqual([row['id'] for row in books[1:6]],
                             [f'book:zhanguo-diplomat-persuasion-{number:02}' for number in range(1, 6)])
            self.assertEqual({row['title'] for row in books[6:]}, {'纵横家指南', '谋略篇'})
            self.assertIsNone(starter_books['next_cursor'])

    def test_initial_books_refresh_their_text_and_preserve_existing_collection(self):
        def idle(*_):
            return reply(call('end', 'end_turn'))

        with TemporaryDirectory() as directory:
            file = Path(directory) / 'books.sqlite3'
            cfg = {**config(), 'diplomat_library': str(file)}
            host = self.start(cfg, {model: idle for model in ('zhou', 'su', 'zhang')})
            with closing(sqlite3.connect(file)) as db, db:
                db.execute(_SCHEMA)
                db.execute(_INSERT_BOOK, ('book:old-user-book', '旧馆书稿', '见闻', '公孙衍', 'past', 2, '原有正文'))
                db.execute(_INSERT_BOOK, ('book:zhanguo-diplomat-strategy', '谋略篇', '谋略',
                                          '北风', '初始馆藏', 0, '馆藏里的旧版谋略篇'))
                db.execute(_INSERT_BOOK, ('book:zhanguo-diplomat-persuasion', '说客篇', '谋略',
                                          '北风', '初始馆藏', 0, '改成五章前的内容'))
                db.execute('PRAGMA user_version = 6')
            turn = DiplomatTurn(host.session, host.diplomat_clients[SU], SU, ZHOU)
            result = turn.submit('query', {'panel': 'library'})
            self.assertTrue(result['ok'], result)
            catalogue = {row['title']: row for row in result['data']['books']}
            self.assertEqual(len(catalogue), 9)
            self.assertNotIn('说客篇', catalogue)
            self.assertIn('纵横家指南', catalogue)
            self.assertEqual(catalogue['旧馆书稿']['author'], '公孙衍')
            self.assertEqual(catalogue['谋略篇']['id'], 'book:zhanguo-diplomat-strategy')
            own_book = turn.submit('query', {'panel': 'book', 'arguments': {'id': 'book:old-user-book'}})
            self.assertEqual(own_book['data']['text'], '原有正文')

            sources = Path(__file__).resolve().parents[1] / 'mods/dlc/diplomats'
            old = turn.submit('query', {'panel': 'book', 'arguments': {'id': 'book:zhanguo-diplomat-persuasion', 'limit': 8000}})
            self.assertEqual(old['data']['text'], (sources / 'persuasion.md').read_bytes().decode('utf-8'))

            chapters = []
            for number in (6, 1, 2, 3, 4, 5):
                body = (sources / f'persuasion-{number:02}.md').read_bytes().decode('utf-8')
                heading = body.splitlines()[0].removeprefix('# ')
                chapters.append((f'说客篇 · {heading}', body))
            search = turn.submit('query', {'panel': 'library', 'arguments': {'keyword': '说客篇'}})
            self.assertEqual([row['title'] for row in search['data']['books']], [title for title, _ in chapters])
            for title, expected in (('纵横家指南', GUIDE_ORIGINAL), ('谋略篇', STRATEGY), *chapters):
                record = catalogue[title]
                self.assertEqual((record['author_role'], record['author'], record['game'], record['period']),
                                 ('游戏作者', '北风', '初始馆藏', None))
                arguments = {'id': record['id'], 'limit': 3500}
                pages = []
                while True:
                    page = turn.submit('query', {'panel': 'book', 'arguments': arguments})
                    self.assertTrue(page['ok'], page)
                    pages.append(page['data']['text'])
                    if page['data']['next_offset'] is None:
                        break
                    arguments['offset'] = page['data']['next_offset']
                self.assertEqual(''.join(pages), expected)
            future = GameHost.new(cfg)
            later_turn = DiplomatTurn(future.session, future.diplomat_clients[SU], SU, ZHOU)
            self.assertEqual(later_turn.submit('query', {'panel': 'library'})['data'], result['data'])
