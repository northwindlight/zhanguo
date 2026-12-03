from pathlib import Path

p = Path('probe_mixed.py')
s = p.read_text(encoding='utf-8')

s = s.replace("""def make_learner(sampling):""",
"""@contextmanager
def memo_observe(player):
    \"\"\"一次编码内复用完整观测（不改观测内容，只省重复遍历 player_facts）。

    编码期间不执行任何动作、世界公开事实不变，所以复用与重新观测等价；
    作用域结束即失效，下一次决策重新观测。
    \"\"\"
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


def make_learner(sampling, observe_cache=True):""")

s = s.replace("""            self.sampling = sampling""",
"""            self.sampling = sampling
            self.observe_cache = observe_cache""")

s = s.replace("""                        encoded = planner.encode()""",
"""                        if self.observe_cache:
                            with memo_observe(ledger.player):
                                encoded = planner.encode()
                        else:
                            encoded = planner.encode()""")

s = s.replace("""def run_world(seed, size, turns, plan, sampling, out_path):""",
"""def run_world(seed, size, turns, plan, sampling, out_path, observe_cache=True):""")
s = s.replace("""    Learner = make_learner(sampling)""",
"""    Learner = make_learner(sampling, observe_cache)""")
s = s.replace("""    start = time.monotonic()""",
"""    start = time.monotonic()
    cpu_start = time.process_time()""")
s = s.replace("""        seconds=round(time.monotonic() - start, 1),""",
"""        seconds=round(time.monotonic() - start, 1),
        cpu_seconds=round(time.process_time() - cpu_start, 1),""")

if 'contextmanager' not in s.split('\n')[0:20].__str__():
    s = s.replace('from collections import Counter, defaultdict',
                  'from collections import Counter, defaultdict\nfrom contextlib import contextmanager')

p.write_text(s, encoding='utf-8')
print('patched')
