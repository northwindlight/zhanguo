"""汇总 probe_mixed.py 产出的世界轨迹，输出 Markdown 报告与关键表。"""
import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean


def load_worlds(folder):
    return [json.loads(path.read_text(encoding='utf-8'))
            for path in sorted(Path(folder).glob('world-*.json'))]


def label_of(seat):
    if seat.get('model'):
        return seat['model']
    return 'v13plus' if seat['role'] == 'rule' else 'model'


def groups_of(world):
    if world.get('groups'):
        return world['groups']
    groups = defaultdict(float)
    for seat in world['seats'].values():
        groups[label_of(seat)] += seat['S']
    return dict(groups)


def fmt(x, nd=2):
    return '-' if x is None else f'{x:.{nd}f}'


def short(label):
    if label == 'v13plus':
        return 'v13plus'
    return label.replace('.pt', '').replace('round-0000', 'R')


def seat_rows(world):
    seats = world['seats']
    order = sorted(seats.items(), key=lambda kv: kv[1]['S'], reverse=True)
    return [(rank + 1, actor, seat) for rank, (actor, seat) in enumerate(order)]


def markdown(worlds, title='R13', checkpoint_note=''):
    lines = []
    add = lines.append
    labels = sorted({label for world in worlds for label in groups_of(world)})
    learners = [label for label in labels if label != 'v13plus']
    sample = [w for w in worlds if w['mode'] == 'sample']
    greedy = [w for w in worlds if w['mode'] == 'greedy']
    head = worlds[0]
    add(f'# {title} 混合局轨迹记录\n')
    add(f'- 检查点：{checkpoint_note or "见 world JSON 的 checkpoints 字段"}')
    add(f'- 观测契约：`{head["feature_contract"]}`')
    add(f'- 教师契约：`{head["teacher_contract"]}`')
    add(f'- 环境：8 国、{head["turns"]} 回合、地图尺寸按种子取 20/24/28、'
        f'席位分配见每局 JSON 的 `plan`（旧批次没有该字段，按 1/3/5/7 模型席）')
    add(f'- 参与方：{", ".join(f"`{short(label)}`({sum(1 for w in worlds for s in w["seats"].values() if label_of(s) == label)} 席·局)"
                              for label in labels)}')
    add('')
    add('## 一、逐局 S 对照（S = 征召+军需+行政，当期价累计消费）\n')
    header = '| 局 | 地图 | 策略 | ' + ' | '.join(f'{short(label)} S' for label in labels)
    header += ' | ' + (' | '.join(f'{short(a)}/{short(b)}' for a, b in [(learners[0], learners[1])])
                       if len(learners) == 2 else '模型/规则') + ' |'
    add(header)
    add('|---' * (3 + len(labels) + 1) + '|')
    for world in worlds:
        groups = groups_of(world)
        cells = [str(world['seed']), str(world['size']),
                 '采样' if world['mode'] == 'sample' else '贪心']
        cells += [fmt(groups.get(label, 0)) for label in labels]
        if len(learners) == 2:
            a, b = learners
            cells.append(fmt(groups.get(a, 0) / max(1e-9, groups.get(b, 0)), 3))
        else:
            cells.append(fmt(groups.get(learners[0], 0) / max(1e-9, groups.get('v13plus', 0)), 3))
        add('| ' + ' | '.join(cells) + ' |')
    add('')

    def block(name, group):
        if not group:
            return
        add(f'**{name}**（{len(group)} 局）：' + '，'.join(
            f'{short(label)} 均 S {fmt(mean(groups_of(w).get(label, 0) for w in group))}'
            for label in labels))
        if len(learners) == 2:
            a, b = learners
            wins = sum(groups_of(w).get(a, 0) > groups_of(w).get(b, 0) for w in group)
            ratios = [groups_of(w).get(a, 0) / max(1e-9, groups_of(w).get(b, 0)) for w in group]
            add(f'  - {short(a)} 赢 {wins}/{len(group)} 局，平均比 {fmt(mean(ratios), 3)}'
                f'（中位 {fmt(sorted(ratios)[len(ratios) // 2], 3)}）')
        elif learners:
            sole = learners[0]
            ratios = [groups_of(w).get(sole, 0) / max(1e-9, groups_of(w).get('v13plus', 0))
                      for w in group]
            add(f'  - 模型/规则 平均比 {fmt(mean(ratios), 3)}（中位 {fmt(sorted(ratios)[len(ratios) // 2], 3)}）')
        add('')

    block('采样策略', sample)
    block('贪心策略', greedy)
    block('全部', worlds)
    add('## 二、逐席位排名（按 S 从高到低；标签为模型名，v13plus 为规则席）\n')
    add('| 局 | ' + ' | '.join(str(i + 1) for i in range(8)) + ' |')
    add('|---' * 9 + '|')
    for world in worlds:
        cells = [str(world['seed'])]
        for rank, actor, seat in seat_rows(world):
            cells.append(f'{short(label_of(seat))}:{fmt(seat["S"], 1)}')
        add('| ' + ' | '.join(cells) + ' |')
    add('')
    add('## 三、行为诊断\n')
    add('| 局 | 策略 | 组 | 首次征兵 | 首次兵营 | 首次扩张 | 项目失败 | 触顶 | 决策数 | 选中概率均值 | 策略熵均值 | 执行率 |')
    add('|---|---|---|---|---|---|---|---|---|---|---|---|')
    for world in worlds:
        for label in learners:
            seats = [s for s in world['seats'].values() if label_of(s) == label]
            decisions = [d for s in seats for d in s.get('decisions', [])]
            probs = [d['prob'] for d in decisions if 'prob' in d]
            ents = [d['entropy'] for d in decisions if 'entropy' in d]
            executed = [d for d in decisions if d.get('executed')]
            add('| ' + ' | '.join([
                str(world['seed']), '采样' if world['mode'] == 'sample' else '贪心', short(label),
                str([s['milestones'].get('first_recruit') for s in seats]),
                str([s['milestones'].get('first_barracks') for s in seats]),
                str([s['milestones'].get('first_expansion') for s in seats]),
                str(sum(s['project_failures'] for s in seats)),
                str(sum(s['truncated'] for s in seats)),
                str(len(decisions)),
                fmt(mean(probs) if probs else None, 3),
                fmt(mean(ents) if ents else None, 3),
                fmt(len(executed) / len(decisions) if decisions else None, 3)]) + ' |')
    add('')
    add('### 模型建筑种类分布（成功执行，按组）\n')
    add('| 建筑 | ' + ' | '.join(short(label) for label in learners) + ' |')
    add('|---' * (1 + len(learners)) + '|')
    kind_maps = {}
    for label in learners:
        kinds = Counter()
        for world in worlds:
            for seat in world['seats'].values():
                if label_of(seat) != label:
                    continue
                kinds.update(c['kind'] for c in seat.get('choices', []) if c.get('kind'))
        kind_maps[label] = kinds
    total = Counter()
    for kinds in kind_maps.values():
        total.update(kinds)
    for kind, _ in total.most_common(15):
        add('| ' + kind + ' | ' + ' | '.join(str(kind_maps[label].get(kind, 0)) for label in learners) + ' |')
    add('')
    add('### 模型动作分布（成功执行）\n')
    add('| 动作 | ' + ' | '.join(short(label) for label in learners) + ' |')
    add('|---' * (1 + len(learners)) + '|')
    action_maps = {}
    for label in learners:
        acts = Counter()
        for world in worlds:
            for seat in world['seats'].values():
                if label_of(seat) == label:
                    acts.update(seat.get('actions', {}))
        action_maps[label] = acts
    total_actions = Counter()
    for acts in action_maps.values():
        total_actions.update(acts)
    for action, _ in total_actions.most_common():
        add('| ' + action + ' | ' + ' | '.join(str(action_maps[label].get(action, 0)) for label in learners) + ' |')
    add('')
    add('## 四、轨迹样例\n')
    world = worlds[0]
    picked = {}
    for label in labels:
        picked[label] = next((actor for actor, seat in world['seats'].items()
                              if label_of(seat) == label), None)
    add(f'局 {world["seed"]}（{world["size"]} 图，{"采样" if world["mode"] == "sample" else "贪心"}）\n')
    header = '| 期 | ' + ' | '.join(f'{short(label)} S | {short(label)} 土地 | {short(label)} 现金'
                                   for label in labels) + ' |'
    add(header)
    add('|---' * (1 + 3 * len(labels)) + '|')
    traces = {label: world['seats'][actor]['trace'] for label, actor in picked.items() if actor}
    for i in range(0, len(world['seats'][picked[labels[0]]]['trace']), 10):
        cells = [str(traces[labels[0]][i]['turn'])]
        for label in labels:
            row = traces[label][i]
            cells += [fmt(row['S'], 1), str(row['land']), fmt(row['cash'], 0)]
        add('| ' + ' | '.join(cells) + ' |')
    add('')
    for label in learners:
        actor = picked[label]
        seat = world['seats'][actor]
        add(f'### `{short(label)}` 席 `{actor}` 前 25 条决策\n')
        add('| 期 | 动作 | 建筑/单位 | 选中概率 | 熵 | 执行成功 |')
        add('|---|---|---|---|---|---|')
        for decision in seat.get('decisions', [])[:25]:
            add(f'| {decision["turn"]} | {decision["action"]} | {decision.get("kind") or "-"} | '
                f'{fmt(decision.get("prob"), 3)} | {fmt(decision.get("entropy"), 2)} | '
                f'{"是" if decision.get("ok") else "否"} |')
        add('')
    return '\n'.join(lines) + '\n'


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--folder', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True)
    p.add_argument('--title', default='R13')
    p.add_argument('--checkpoint-note', default='')
    a = p.parse_args()
    worlds = load_worlds(a.folder)
    if not worlds:
        raise SystemExit('no worlds')
    text = markdown(worlds, a.title, a.checkpoint_note)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(text, encoding='utf-8')
    print(text)


if __name__ == '__main__':
    main()
