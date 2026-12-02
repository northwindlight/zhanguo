"""桌面宿主在"真人 + LLM 席位"局里并发推进：真人输入不被 AI 等待阻塞。

离线 LLM 等到真人回合结束才继续。测试直接驱动 Controller 的协议：
human_turn → human_submit(end_turn) → 演出 ack → 结算。
"""
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from queue import Empty, Queue

from host import GameHost
from ui.desktop import Controller


class FakeLlmClient:
    kind = 'llm'
    def __init__(self, release):
        self.started = threading.Event()
        self.release = release

    def play(self, player, *, emit=None, head=None, on_call=None, on_stream=None):
        self.started.set()
        self.release.wait()
        return [player.submit('end_turn', {'summary': '离线替身'})]

    def to_save(self): return {'kind': self.kind, 'version': 'fake/1', 'state': {}}


def config():
    return {'map_size': 12, 'seed': 73, 'nations': [
        {'id': 'scenario:qin', 'name': '秦', 'client': 'human', 'nickname': '测试玩家'},
        {'id': 'scenario:chu', 'name': '楚', 'client': 'rule'},
        {'id': 'scenario:zhao', 'name': '赵', 'client': 'rule'}]}


class TestDesktopHumanParallel(unittest.TestCase):
    def test_human_turn_finishes_while_llm_seats_are_still_thinking(self):
        host = GameHost.new(config())
        order = list(host.session.turn_order())
        release = threading.Event()
        llms = [FakeLlmClient(release) for _ in order[1:]]
        for actor, client in zip(order[1:], llms):
            host.session.clients[actor] = client
        rows = Queue()
        with TemporaryDirectory() as folder:
            save = Path(folder) / 'session.json'
            control = Controller(host, save, rows.put, delay=0.0, playback=True)

            def advance():
                try:
                    control.advance()
                except Exception as exc:
                    rows.put({'type': 'worker_error', 'error': exc})
                finally:
                    rows.put(None)

            worker = threading.Thread(target=advance, daemon=True)
            worker.start()
            accepted = action_ack = False
            try:
                while True:
                    try:
                        row = rows.get(timeout=15)
                    except Empty:
                        self.fail('等待真人回执、演出或结算超时')
                    if row is None:
                        break
                    kind = row['type']
                    if kind == 'worker_error':
                        raise row['error']
                    if kind == 'error':
                        self.fail(row)
                    if kind == 'human_turn':
                        for client in llms:
                            self.assertTrue(client.started.wait(10), '真人交回合前，本应已有后台模型开始行动')
                        control.commands.put({'command': 'human_submit',
                            'actor': row['actor'], 'period': row['period'],
                            'control_generation': row['control_generation'], 'seat_token': row['seat_token'],
                            'request_id': 'test/end', 'operation': 'end_turn', 'arguments': {}})
                    elif kind == 'human_result' and row['request_id'] == 'test/end':
                        self.assertFalse(release.is_set())
                        self.assertTrue(row['ok'], row)
                        self.assertTrue(row['data']['ok'], row['data'])
                        accepted = True
                    elif kind == 'timeline':
                        control.commands.put({'command': 'playback_ack',
                            'generation': row['generation'], 'sequence': row['sequence']})
                        if row['stage'] == 'action':
                            self.assertTrue(accepted)
                            action_ack = True
                    elif kind == 'status' and row['state'] == 'advancing' and action_ack:
                        # 此状态在真人演出确认后发出。两位模型此前一直阻塞在离线替身内。
                        release.set()
                self.assertTrue(accepted)
                self.assertTrue(action_ack)
                self.assertTrue(release.is_set())
            finally:
                release.set()
                control.commands.put({'command': 'disconnect'})
                worker.join(10)

            self.assertFalse(worker.is_alive())
            self.assertEqual([row['actor'] for row in host.session.last_results], order)
            self.assertTrue(host.session._boundary)
            self.assertEqual(host.session.world.phase, '行动')
            self.assertTrue(save.exists())


if __name__ == '__main__':
    unittest.main()
