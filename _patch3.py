from pathlib import Path
p=Path('probe_mixed.py'); s=p.read_text(encoding='utf-8')
s=s.replace("""    p.add_argument('--mode', choices=('auto', 'sample', 'greedy'), default='auto')""",
"""    p.add_argument('--mode', choices=('auto', 'sample', 'greedy'), default='auto')
    p.add_argument('--no-observe-cache', action='store_true',
                   help='关闭编码期观测缓存（用于 A/B 等价性对账）')""")
s=s.replace("""            todo = {pool.submit(run_world, seed, size, a.turns, plan,
                                kind == 'sample', a.out / f'world-{seed}.json'): seed""",
"""            todo = {pool.submit(run_world, seed, size, a.turns, plan,
                                kind == 'sample', a.out / f'world-{seed}.json',
                                not a.no_observe_cache): seed""")
p.write_text(s,encoding='utf-8')
print('ok')
