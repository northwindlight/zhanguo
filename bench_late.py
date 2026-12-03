"""中期/后期推理成本：先全规则跑 N 回合，再把 4 席换成模型，计时 10 回合。"""
import json
import sys
import time
from collections import defaultdict

import torch

torch.set_num_threads(1)

from host import GameHost  # noqa: E402
from rl.economy.model import Policy, collate, load_policy, prepare  # noqa: E402
from rl.economy.projects import InvestmentPlanner, LearnedProjects  # noqa: E402
from rl.economy.scenarios import config  # noqa: E402

warmup = int(sys.argv[1]) if len(sys.argv) > 1 else 60
timed = int(sys.argv[2]) if len(sys.argv) > 2 else 10
size = int(sys.argv[3]) if len(sys.argv) > 3 else 24

cfg = config(7300 + size, size=size, candidate='v13plus')
for nation in cfg['nations']:
    nation['rule_ai'] = 'v13plus'
host = GameHost.new(cfg)
model, _ = load_policy('round13.pt')
timings = defaultdict(list)
dims = defaultdict(list)

started = time.process_time()
for _ in range(warmup):
    host.cycle()
warm_cpu = time.process_time() - started


class Timed(LearnedProjects):
    version = 'bench'

    def run_economy(self, ledger):
        ledger.economy_market = ledger.query('market')
        planner = InvestmentPlanner(ledger, self.state)
        try:
            planner.operations()
            with torch.inference_mode():
                for attempt in range(self.max_economy_actions):
                    if ledger.full():
                        break
                    t0 = time.process_time()
                    encoded = planner.encode()
                    t1 = time.process_time()
                    logits, _ = self.model(prepare(collate([encoded]), torch.device('cpu')))
                    t2 = time.process_time()
                    dims['candidates'].append(len(encoded['candidates']))
                    dims['context'].append(len(encoded['context']))
                    index = int(logits[0].argmax())
                    action, args = encoded['actions'][index]
                    timings['encode'].append(t1 - t0)
                    timings['forward'].append(t2 - t1)
                    if action == 'finish':
                        break
                    before = len(ledger.acts)
                    ok = planner.execute(encoded, index)
                    timings['execute'].append(time.process_time() - t2)
                    if ok:
                        self.economic_actions[action] += 1
                    else:
                        self.project_failures += 1
                        if type(self.model) is Policy and len(ledger.acts) == before:
                            break
                else:
                    self.truncated += 1
        finally:
            planner.finish()


for index, (actor, client) in enumerate(list(host.clients.items())):
    if index in (1, 3, 5, 7):
        host.clients[actor] = Timed(state=client.state, model=model)

started = time.process_time()
for _ in range(timed):
    host.cycle()
timed_cpu = time.process_time() - started


def stats(values):
    values = sorted(values)
    n = len(values)
    return dict(n=n, mean_ms=round(sum(values) / n * 1000, 2),
                p50_ms=round(values[n // 2] * 1000, 2),
                p90_ms=round(values[int(n * .9)] * 1000, 2),
                max_ms=round(values[-1] * 1000, 2))


out = dict(warmup_turns=warmup, timed_turns=timed, size=size,
           warmup_cpu_seconds=round(warm_cpu, 2),
           timed_cpu_seconds=round(timed_cpu, 2),
           timed_cpu_per_turn=round(timed_cpu / timed, 3),
           phases={key: stats(values) for key, values in timings.items() if values},
           candidates=stats([float(x) for x in dims['candidates']]),
           context=stats([float(x) for x in dims['context']]))
print(json.dumps(out, ensure_ascii=False, indent=1), flush=True)
