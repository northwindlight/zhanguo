"""实测本机 1M 参数经济模型推理成本：编码 / 前向 / 执行三段，单线程 CPU。

用 ``time.process_time`` 计 CPU 时间，机上有别的进程时仍可比较（只受频率/缓存影响）。
"""
import json
import time
from collections import defaultdict
from pathlib import Path

import torch

torch.set_num_threads(1)

from host import GameHost  # noqa: E402
from rl.economy.model import Policy, collate, load_policy, prepare  # noqa: E402
from rl.economy.online import consumption_increment  # noqa: E402
from rl.economy.projects import InvestmentPlanner, LearnedProjects  # noqa: E402
from rl.economy.scenarios import config  # noqa: E402


def build_world(seed, size, turns, model_seats):
    cfg = config(seed, size=size, candidate='v13plus')
    for nation in cfg['nations']:
        nation['rule_ai'] = 'v13plus'
    host = GameHost.new(cfg)
    timings = defaultdict(list)
    models = {}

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
                        specs = plan_dims(encoded)
                        logits, _ = self.model(prepare(collate([encoded]), torch.device('cpu')))
                        t2 = time.process_time()
                        index = int(logits[0].argmax())
                        action, args = encoded['actions'][index]
                        if action == 'finish':
                            timings['encode'].append(t1 - t0)
                            timings['forward'].append(t2 - t1)
                            break
                        before = len(ledger.acts)
                        ok = planner.execute(encoded, index)
                        t3 = time.process_time()
                        timings['encode'].append(t1 - t0)
                        timings['forward'].append(t2 - t1)
                        timings['execute'].append(t3 - t2)
                        timings['candidates'].append(specs['candidates'])
                        timings['context'].append(specs['context'])
                        timings['ok'].append(1 if ok else 0)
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

    def plan_dims(encoded):
        return dict(candidates=len(encoded['candidates']), context=len(encoded['context']))

    for index, (actor, client) in enumerate(list(host.clients.items())):
        if index in model_seats:
            if 'model' not in models:
                models['model'], _ = load_policy('round13.pt')
            host.clients[actor] = Timed(state=client.state, model=models['model'])
    started = time.process_time()
    wall = time.perf_counter()
    for _ in range(turns):
        host.cycle()
    total = time.process_time() - started
    return dict(turns=turns, size=size, cpu_seconds=round(total, 3),
                wall_seconds=round(time.perf_counter() - wall, 3),
                timings={k: v for k, v in timings.items()})


def summarize(run):
    timings = run['timings']
    out = dict(turns=run['turns'], size=run['size'],
               cpu_seconds=run['cpu_seconds'], wall_seconds=run['wall_seconds'])
    for key in ('encode', 'forward', 'execute'):
        values = sorted(timings.get(key, []))
        if not values:
            continue
        n = len(values)
        out[key] = dict(n=n, mean=round(sum(values) / n * 1000, 3),
                        p50=round(values[n // 2] * 1000, 3),
                        p90=round(values[int(n * .9)] * 1000, 3),
                        max=round(values[-1] * 1000, 3), total=round(sum(values), 3))
    candidates = timings.get('candidates', [])
    if candidates:
        out['candidates'] = dict(mean=round(sum(candidates) / len(candidates)),
                                 p50=sorted(candidates)[len(candidates) // 2],
                                 max=max(candidates))
        out['exec_ok_rate'] = round(sum(timings.get('ok', [])) / len(timings['ok']), 4)
        buckets = defaultdict(list)
        for cand, enc, fwd in zip(candidates, timings['encode'], timings['forward']):
            edge = ('<400' if cand < 400 else '400-900' if cand < 900
                    else '900-1500' if cand < 1500 else '>=1500')
            buckets[edge].append(enc + fwd)
        out['by_candidates'] = {edge: dict(n=len(values),
                                          mean_ms=round(sum(values) / len(values) * 1000, 2))
                                for edge, values in sorted(buckets.items())}
    return out


def main():
    results = {}
    for label, size, seats in (('model_4seats', 24, (1, 3, 5, 7)),
                               ('rule_only', 24, ())):
        run = build_world(7160 + size, size, 15, seats)
        results[label] = summarize(run)
        print(json.dumps({label: results[label]}, ensure_ascii=False), flush=True)
    Path('artifacts/inference-bench.json').write_text(
        json.dumps(results, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
