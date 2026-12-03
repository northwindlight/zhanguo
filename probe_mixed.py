"""本地探针：八国局、4 席模型 + 4 席 v13plus 规则、120 回合、随机 10 张图、记录轨迹。

与训练/评测用的 ``config()`` 差别只有一处：非候选席也全部用 v13plus（训练里是
3 个 v13 + 1 个 v11plus）。模型席位仍取奇数席（1/3/5/7），与训练时 candidate 席位一致。

10 局里前一半用采样策略（Categorical 采样），后一半用贪心策略（argmax），
用来对比两种部署方式的轨迹差异。

每局落一个 JSON：逐回合逐席位经济轨迹、模型逐决策记录（动作/建筑种/地块/
选中概率/策略熵/成功与否）、每 10 回合的完整快照、终局逐席位指标。
"""
import argparse
import hashlib
import json
import random
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path
from statistics import mean
from unittest.mock import patch

MODEL_SEATS = (1, 3, 5, 7)


def build_config(seed, size):
    from rl.economy.scenarios import config
    cfg = config(seed, size=size, candidate='v13plus')
    for nation in cfg['nations']:
        nation['rule_ai'] = 'v13plus'
    return cfg


@contextmanager
def memo_observe(player):
    """一次编码内复用完整观测（不改观测内容，只省重复遍历 player_facts）。

    编码期间不执行任何动作、世界公开事实不变，所以复用与重新观测等价；
    作用域结束即失效，下一次决策重新观测。
    """
    original = player.observe
    had = 'observe' in vars(player)
    previous = vars(player).get('observe')
    cache = []

    def observe(*args, **kwargs):
        if not cache:
            cache.append(original(*args, **kwargs))
        return cache[0]

    player.observe = observe
    try:
        yield
    finally:
        if had:
            player.observe = previous
        else:
            del player.observe


def make_learner(sampling, observe_cache=True):
    import torch
    from rl.economy.model import Policy, collate, device_of, prepare
    from rl.economy.projects import InvestmentPlanner, LearnedProjects

    class ProbeLearner(LearnedProjects):
        version = 'economy-project-probe'

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.sampling = sampling
            self.observe_cache = observe_cache
            # 采样时同一输入可能抽出不同动作，不能把重复失败折叠成一次。
            self.collapse_noop_retries = not sampling
            self.decisions = []
            self.step = 0

        def run_economy(self, ledger):
            ledger.economy_market = ledger.query('market')
            planner = InvestmentPlanner(ledger, self.state)
            try:
                planner.operations()
                with torch.inference_mode():
                    for attempt in range(self.max_economy_actions):
                        if ledger.full():
                            break
                        if self.observe_cache:
                            with memo_observe(ledger.player):
                                encoded = planner.encode()
                        else:
                            encoded = planner.encode()
                        logits, _ = self.model(prepare(collate([encoded]), device_of(self.model)))
                        scores = logits[0]
                        probs = torch.softmax(scores, dim=-1)
                        entropy = float(-(probs * probs.clamp_min(1e-12).log()).sum())
                        if self.sampling:
                            index = int(torch.multinomial(probs, 1).item())
                        else:
                            index = int(scores.argmax())
                        action, args = encoded['actions'][index]
                        record = dict(turn=self.step, action=action, kind=args.get('kind'),
                                      site=args.get('site'), prob=round(float(probs[index]), 6),
                                      entropy=round(entropy, 6), candidates=len(encoded['actions']))
                        if action == 'finish':
                            record['ok'] = True
                            record['executed'] = True
                            self.decisions.append(record)
                            break
                        before = len(ledger.acts)
                        ok = planner.execute(encoded, index)
                        record['ok'] = bool(ok)
                        record['executed'] = len(ledger.acts) != before
                        self.decisions.append(record)
                        if ok:
                            self.economic_actions[action] += 1
                        else:
                            self.project_failures += 1
                            if (not self.sampling and type(self.model) is Policy
                                    and len(ledger.acts) == before):
                                remaining = self.max_economy_actions - attempt - 1
                                self.project_failures += remaining
                                ledger.project_attempts[(action, args['site'], args['kind'])] += remaining
                                self.truncated += 1
                                break
                    else:
                        self.truncated += 1
            finally:
                planner.finish()

    return ProbeLearner


def run_world(seed, size, turns, plan, sampling, out_path, observe_cache=True):
    """plan: {席位下标(字符串): 检查点路径}；未列出的席位用 v13plus 规则。"""
    import torch
    torch.set_num_threads(1)
    from host import GameHost
    from rl.economy.model import load_policy
    from rl.economy.online import consumption_increment
    from rl.economy.provenance import contracts, provenance
    from rl.economy.scenarios import snapshot

    models = {}
    saved_models = {}
    for checkpoint in plan.values():
        if checkpoint and checkpoint not in models:
            models[checkpoint], saved_models[checkpoint] = load_policy(Path(checkpoint))
    origin = provenance()
    cfg = build_config(seed, size)
    host = GameHost.new(cfg)
    failures = defaultdict(Counter)
    Learner = make_learner(sampling, observe_cache)
    learners = {}
    learner_model = {}
    for index, (actor, client) in enumerate(list(host.clients.items())):
        checkpoint = plan.get(str(index))
        if checkpoint:
            learners[actor] = Learner(state=client.state, model=models[checkpoint])
            learner_model[actor] = Path(checkpoint).name
            host.clients[actor] = learners[actor]

    initial = snapshot(host, failures)
    history = []
    production = defaultdict(Counter)
    flows = defaultdict(lambda: dict(inputs=Counter(), outputs=Counter()))
    supply = Counter()
    actions = defaultdict(Counter)
    events = defaultdict(list)
    milestones = defaultdict(dict)
    consumption = Counter()
    previous = Counter()
    admin_previous = Counter()
    tail = defaultdict(list)
    economy_trace = defaultdict(list)
    clock = dict(turn=0)

    prices = dict(host.player(host.actors()[0]).call_api('economy:queries', 'market')['prices'])
    prices['native:gold'] = 1
    original_produce, original_supply = host.world.buildings.produce, host.world.military.supply

    def produce(*args, **kwargs):
        result = original_produce(*args, **kwargs)
        for record in result.records:
            production[record.owner][record.status] += 1
            flows[record.owner]['inputs'].update(dict(record.inputs))
            flows[record.owner]['outputs'].update(dict(record.outputs))
        return result

    def feed(*args, **kwargs):
        result = original_supply(*args, **kwargs)
        for owner, need, used, short, healed in result[0]:
            supply[owner] += short
        return result

    def receipt(actor, action, args, result):
        known = actor in learners
        if not result['ok']:
            failures[actor][action + ':' + result['message']] += 1
            if known:
                events[actor].append(dict(turn=clock['turn'], action=action, kind=args.get('kind'),
                                          site=args.get('site'), ok=False, message=result['message']))
        else:
            actions[actor][action] += 1
            if known:
                events[actor].append(dict(turn=clock['turn'], action=action, kind=args.get('kind'),
                                          site=args.get('site'), ok=True))
            if action == 'recruit':
                milestones[actor].setdefault('first_recruit', clock['turn'])
            if action == 'build' and args['kind'] == 'native:barracks':
                milestones[actor].setdefault('first_barracks', clock['turn'])

    start = time.monotonic()
    cpu_start = time.process_time()
    with patch.object(host.world.buildings, 'produce', side_effect=produce), \
            patch.object(host.world.military, 'supply', side_effect=feed):
        for turn in range(turns):
            clock['turn'] = turn + 1
            for client in learners.values():
                client.step = turn + 1
            host.cycle(on_result=receipt)
            for actor in initial:
                value, consumption[actor] = consumption_increment(host, actor, previous[actor])
                previous[actor] = consumption[actor]
                tail[actor].append(value)
                admin_total = host.world.economy.spending(actor)['administration'].known
                admin_step = admin_total - admin_previous[actor]
                admin_previous[actor] = admin_total
                rows = host.world.economy.turns(actor, period=turn)
                land = len(host.world.territory.owned(actor))
                economy_trace[actor].append(dict(
                    turn=turn + 1, dS=round(value, 4), S=round(consumption[actor], 4),
                    gdp=round(sum(r.gdp.known for r in rows), 4),
                    military=round(sum(r.military.known for r in rows), 4),
                    administration=round(admin_step, 4),
                    cash=round(host.world.resources.balance(actor, 'native:gold'), 4),
                    land=land,
                    assets=round(rows[-1].net_assets.known, 4) if rows else 0))
                if land > initial[actor]['land']:
                    milestones[actor].setdefault('first_expansion', clock['turn'])
            if (turn + 1) % 10 == 0 or turn == turns - 1:
                print(json.dumps(dict(seed=seed, mode='sample' if sampling else 'greedy',
                                      turn=turn + 1, seconds=round(time.monotonic() - start, 1))), flush=True)
                history.append(dict(turn=turn + 1, countries=snapshot(host, failures)))

    final = snapshot(host, failures)
    if contracts()['feature_contract'] != origin['feature_contract']:
        raise RuntimeError('Feature/reward contract changed during probe')

    budget = 50
    late = {}
    for actor, series in economy_trace.items():
        window = series[-budget:]
        before = series[-budget - 1] if len(series) > budget else dict(land=initial[actor]['land'], assets=0)
        late[actor] = dict(
            window=len(window),
            mean_dS=round(sum(r['dS'] for r in window) / len(window), 4),
            S=round(series[-1]['S'], 4),
            mean_gdp=round(sum(r['gdp'] for r in window) / len(window), 4),
            military=round(sum(r['military'] for r in window), 4),
            administration=round(sum(r['administration'] for r in window), 4),
            mean_cash=round(sum(r['cash'] for r in window) / len(window), 4),
            land_gained=window[-1]['land'] - before['land'],
            asset_change=round(window[-1]['assets'] - before['assets'], 4))

    seats = {}
    for actor in initial:
        client = host.clients[actor]
        traces = economy_trace[actor]
        seats[actor] = dict(
            role='model' if actor in learners else 'rule',
            model=learner_model.get(actor),
            version=client.version,
            profile=getattr(client.state, 'profile', None),
            S=round(consumption[actor], 4),
            tail_dS=round(sum(tail[actor][-budget:]) / min(budget, len(tail[actor])), 4),
            initial=initial[actor],
            final=final[actor],
            milestones=milestones[actor],
            failures=dict(failures[actor]),
            project_failures=getattr(client, 'project_failures', 0),
            truncated=getattr(client, 'truncated', 0),
            economic_actions=dict(getattr(client, 'economic_actions', {})),
            actions=dict(actions[actor]),
            choices=[dict(kind=d['kind'], site=d['site'], ok=d['ok'], prob=d['prob'])
                     for d in getattr(client, 'decisions', []) if d['action'] != 'finish'],
            decisions=getattr(client, 'decisions', []) if actor in learners else [],
            events=events[actor] if actor in learners else [],
            trace=traces)

    groups = defaultdict(float)
    for seat in seats.values():
        groups[seat.get('model') or 'v13plus'] += seat['S']
    result = dict(
        seed=seed, mode='sample' if sampling else 'greedy', size=size, turns=turns,
        seconds=round(time.monotonic() - start, 1),
        cpu_seconds=round(time.process_time() - cpu_start, 1),
        checkpoints={str(Path(p)): hashlib.sha256(Path(p).read_bytes()).hexdigest()
                     for p in plan.values() if p},
        model_config=saved_models[next(iter(models))].get('config') if models else None,
        plan=plan,
        **origin,
        config=cfg,
        seats=seats,
        groups={k: round(v, 4) for k, v in groups.items()},
        history=history,
        production={a: dict(c) for a, c in production.items()},
        supply_shortfalls=dict(supply),
        net_production_at_initial_prices={
            actor: round(sum((flow['outputs'][r] - flow['inputs'][r]) * p
                             for r, p in prices.items()), 4)
            for actor, flow in flows.items()},
        late=late)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    return dict(seed=seed, mode=result['mode'], size=size, turns=turns,
                seconds=result['seconds'], path=str(out_path),
                S={a: s['S'] for a, s in seats.items()},
                groups=result['groups'],
                truncated=sum(s['truncated'] for s in seats.values() if s['role'] == 'model'),
                project_failures=sum(s['project_failures'] for s in seats.values() if s['role'] == 'model'))


def aggregate(summaries, out_dir):
    labels = sorted({label for s in summaries for label in s['groups']})
    learners = [label for label in labels if label != 'v13plus']

    def block(rows):
        if not rows:
            return {}
        n = len(rows)
        result = dict(
            worlds=n,
            mean_S={label: round(sum(r['groups'].get(label, 0) for r in rows) / n, 3)
                    for label in labels},
            share={label: round(sum(r['groups'].get(label, 0) for r in rows)
                                / max(1e-9, sum(sum(r['groups'].values()) for r in rows)), 4)
                   for label in labels},
            truncated=sum(r['truncated'] for r in rows),
            project_failures=sum(r['project_failures'] for r in rows))
        if len(learners) == 2:
            first, second = learners
            result['paired'] = dict(
                first=first, second=second,
                first_wins=sum(r['groups'].get(first, 0) > r['groups'].get(second, 0) for r in rows),
                second_wins=sum(r['groups'].get(second, 0) > r['groups'].get(first, 0) for r in rows),
                ties=sum(r['groups'].get(first, 0) == r['groups'].get(second, 0) for r in rows),
                mean_ratio=round(mean(r['groups'].get(first, 0)
                                      / max(1e-9, r['groups'].get(second, 0)) for r in rows), 4),
                per_world=[dict(seed=r['seed'], first=round(r['groups'].get(first, 0), 2),
                                second=round(r['groups'].get(second, 0), 2)) for r in rows])
        elif len(learners) == 1:
            sole = learners[0]
            result['ratio_vs_rule'] = round(
                sum(r['groups'].get(sole, 0) for r in rows)
                / max(1e-9, sum(r['groups'].get('v13plus', 0) for r in rows)), 4)
        return result

    sample = [s for s in summaries if s['mode'] == 'sample']
    greedy = [s for s in summaries if s['mode'] == 'greedy']
    report = dict(labels=labels, learners=learners,
                  sample=block(sample), greedy=block(greedy),
                  all=block(summaries), worlds=summaries)
    (out_dir / 'summary.json').write_text(
        json.dumps(report, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    return report


def seat_plan(a):
    slots = (1, 3, 5, 7) if a.layout == 'odd' else (0, 2, 4, 6)
    others = (0, 2, 4, 6) if a.layout == 'odd' else (1, 3, 5, 7)
    plan = {str(slot): str(a.checkpoint) for slot in slots}
    if a.checkpoint2:
        plan.update({str(slot): str(a.checkpoint2) for slot in others})
    return plan


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--checkpoint', type=Path, required=True)
    p.add_argument('--checkpoint2', type=Path,
                   help='第二组模型占另外 4 席；不给时那 4 席用 v13plus 规则')
    p.add_argument('--layout', choices=('odd', 'even'), default='odd',
                   help='--checkpoint 占奇数席(1/3/5/7)还是偶数席(0/2/4/6)')
    p.add_argument('--seeds', type=int, nargs='+', required=True)
    p.add_argument('--turns', type=int, default=120)
    p.add_argument('--sizes', type=int, nargs='+', default=[20, 24, 28])
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--workers', type=int, default=1)
    p.add_argument('--mode', choices=('auto', 'sample', 'greedy'), default='auto')
    p.add_argument('--no-observe-cache', action='store_true',
                   help='关闭编码期观测缓存（用于 A/B 等价性对账）')
    a = p.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    mode = {seed: 'sample' if i < len(a.seeds) // 2 else 'greedy'
            for i, seed in enumerate(a.seeds)}
    if a.mode != 'auto':
        mode = {seed: a.mode for seed in a.seeds}
    plan = seat_plan(a)
    jobs = [(seed, a.sizes[seed % len(a.sizes)], mode[seed]) for seed in a.seeds]
    existing = {int(w.stem.split('-')[1]): w for w in a.out.glob('world-*.json')}
    pending = [job for job in jobs if job[0] not in existing]
    for seed, size, kind in pending:
        print(json.dumps(dict(seed=seed, size=size, mode=kind, plan=plan)), flush=True)
    summaries = []
    if pending:
        import concurrent.futures as futures
        with futures.ProcessPoolExecutor(max_workers=min(a.workers, len(pending))) as pool:
            todo = {pool.submit(run_world, seed, size, a.turns, plan,
                                kind == 'sample', a.out / f'world-{seed}.json',
                                not a.no_observe_cache): seed
                    for seed, size, kind in pending}
            for future in futures.as_completed(todo):
                try:
                    summaries.append(future.result())
                    print(json.dumps(dict(done=summaries[-1]['seed'], groups=summaries[-1]['groups'])), flush=True)
                except Exception as error:  # noqa: BLE001 - probe: report, keep other worlds
                    print(json.dumps(dict(failed=todo[future], error=f'{type(error).__name__}: {error}')), flush=True)
    summaries = []
    for path in sorted(a.out.glob('world-*.json')):
        saved = json.loads(path.read_text(encoding='utf-8'))
        seats = saved['seats']
        summaries.append(dict(
            seed=saved['seed'], mode=saved['mode'], size=saved['size'], turns=saved['turns'],
            seconds=saved['seconds'], path=str(path), groups=saved['groups'],
            truncated=sum(x['truncated'] for x in seats.values() if x['role'] == 'model'),
            project_failures=sum(x['project_failures'] for x in seats.values() if x['role'] == 'model')))
    report = aggregate(summaries, a.out)
    print(json.dumps(report, ensure_ascii=False, indent=1), flush=True)


if __name__ == '__main__':
    main()
