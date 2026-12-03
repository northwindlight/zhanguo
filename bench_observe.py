"""统计一次决策里 player.observe() 被调用几次，以及编码各阶段耗时。"""
import json
import time
from collections import Counter

import torch

torch.set_num_threads(1)

from host import GameHost  # noqa: E402
from rl.economy.model import collate, load_policy, prepare  # noqa: E402
from rl.economy.projects import InvestmentPlanner, LearnedProjects  # noqa: E402
from rl.economy.scenarios import config  # noqa: E402

size = 24
cfg = config(7400 + size, size=size, candidate='v13plus')
for nation in cfg['nations']:
    nation['rule_ai'] = 'v13plus'
host = GameHost.new(cfg)
for _ in range(20):
    host.cycle()
model, _ = load_policy('round13.pt')
counts = Counter()
phase = Counter()


class Counting(LearnedProjects):
    version = 'bench'

    def run_economy(self, ledger):
        player = ledger.player
        original = player.observe
        calls = [0]

        def observe(*args, **kwargs):
            calls[0] += 1
            return original(*args, **kwargs)

        player.observe = observe
        ledger.economy_market = ledger.query('market')
        planner = InvestmentPlanner(ledger, self.state)
        try:
            planner.operations()
            with torch.inference_mode():
                for _attempt in range(self.max_economy_actions):
                    if ledger.full():
                        break
                    calls[0] = 0
                    t0 = time.process_time()
                    encoded = planner.encode()
                    t1 = time.process_time()
                    logits, _ = self.model(prepare(collate([encoded]), torch.device('cpu')))
                    t2 = time.process_time()
                    counts['observe_per_encode'] += calls[0]
                    counts['encodes'] += 1
                    phase['encode'] += t1 - t0
                    phase['forward'] += t2 - t1
                    index = int(logits[0].argmax())
                    action, args = encoded['actions'][index]
                    if action == 'finish':
                        break
                    if planner.execute(encoded, index):
                        self.economic_actions[action] += 1
                    else:
                        self.project_failures += 1
                        break
                else:
                    self.truncated += 1
        finally:
            planner.finish()
            player.observe = original


for index, (actor, client) in enumerate(list(host.clients.items())):
    if index in (1, 3, 5, 7):
        host.clients[actor] = Counting(state=client.state, model=model)
for _ in range(5):
    host.cycle()

n = counts['encodes']
print(json.dumps(dict(encodes=n,
                      observe_per_encode=round(counts['observe_per_encode'] / n, 3),
                      encode_ms=round(phase['encode'] / n * 1000, 1),
                      forward_ms=round(phase['forward'] / n * 1000, 1)), ensure_ascii=False))
