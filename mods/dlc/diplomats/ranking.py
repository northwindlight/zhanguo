"""Final rankings from a diplomat's chosen countries and role-scoped evidence."""
import json
from fractions import Fraction

from clients.provider import EndpointError
from engine.runtime import Tool

MIN_JUDGES = 3


def select_judges(world, actor, countries: list[str]):
    pass


def submit_score(world, actor, score: int, reason: str):
    pass


SELECTION = Tool('select_judges', select_judges, description='自行选出至少三个不同国家的君主。亡国君主也可入选。')
VOTE = Tool('submit_score', submit_score, description='给出 0 到 100 的整数评分和简短理由。')


def _model_choice(client, tool, system, facts, validate, *, period, on_fault, on_thought):
    error = ''
    for attempt in range(1, 4):
        try:
            response, stats = client._chat_turn(
                [{'role': 'system', 'content': system},
                 {'role': 'user', 'content': json.dumps({**facts, 'previous_error': error}, ensure_ascii=False)}],
                [tool.schema()], period=period, phase=tool.name, on_thought=on_thought,
                on_continuation_error=lambda exc: on_fault(exc, attempt))
            client._usage(stats)
            calls = response.get('tool_calls') or []
            if len(calls) != 1 or calls[0].get('function', {}).get('name') != tool.name:
                raise ValueError(f'请只调用 {tool.name} 一次')
            args = json.loads(calls[0]['function'].get('arguments') or '{}')
            validate(args)
            return args
        except (EndpointError, TimeoutError, ValueError, TypeError) as exc:
            on_fault(exc, attempt)
            if tool is SELECTION and isinstance(exc, (EndpointError, TimeoutError)):
                raise
            error = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
    return None


def _selection(args, roster):
    if not isinstance(args, dict) or set(args) != {'countries'} or not isinstance(args['countries'], list):
        raise ValueError('请提供 countries 国家列表')
    choices = args['countries']
    if (any(type(country) is not str or country not in roster for country in choices)
            or len(choices) < MIN_JUDGES or len(set(choices)) != len(choices)):
        raise ValueError('须选出至少三个不同的本局参赛国')


def _score(args):
    if (not isinstance(args, dict) or set(args) != {'score', 'reason'}
            or type(args['score']) is not int or not 0 <= args['score'] <= 100
            or not isinstance(args['reason'], str) or not args['reason'].strip()):
        raise ValueError('请给出 0 到 100 的整数评分和理由')


def _score_evidence(person, country):
    records = person['evidence']
    history = [entry for entry in person['history'] if entry.get('host') == country]
    letters = [entry for entry in records['letters'] if entry.get('nation') == country]
    payments = [entry for entry in records['income'] if entry['source'] == country and entry['kind'] != 'opening']
    audiences = [entry for entry in history if entry['action'] == 'audience' and entry['role'] == 'monarch']
    return {
        'diplomat': person['name'],
        'letters': [{**entry, 'text': entry['text'][:800]} for entry in letters[-12:]],
        'payments': payments[-12:],
        'monarch_audiences': [
            {'period': entry['period'], 'turns': [
                {**turn, 'text': turn['text'][:500]} for turn in entry['turns']]}
            for entry in audiences[-2:]],
        'totals': {'letters': len(letters), 'payments': len(payments)},
        'evidence_complete': records['complete'],
    }


def _rule_score(facts):
    # A non-model court can judge recorded cooperation with an explicit rubric.
    totals = facts['totals']
    cooperation = min(30, 8 * totals['payments'])
    communication = min(5, totals['letters'])
    return {'score': 50 + cooperation + communication,
            'reason': '规则评议以 50 分为中性，按实际资助和书信往来补分。'}


def calculate(session, people, *, emit=None):
    def logger(speaker, phase):
        def log_thought(text, *, interrupted, discarded):
            if emit:
                suffix = ' · 未完成' if interrupted else ''
                emit(f'💭 {speaker} 【第 {session.clock()} 回合 · {phase}{suffix}】{text}')
        return log_thought

    roster = session.roster
    alive = set(session.actors())
    candidates = [{'id': actor, 'name': data['name'], 'extinct': actor not in alive}
                  for actor, data in roster.items()]
    results = []
    for ident, person in people.items():
        result = {'id': ident, 'name': person['name'], 'judges': [], 'ratings': [],
                  'position': None, 'score': None}
        results.append(result)
        if len(roster) < MIN_JUDGES:
            result['reason'] = '本局参赛国不足三个'
            continue
        client = session.diplomat_clients[ident]
        selection = _model_choice(
            client, SELECTION, '你是纵横家。游戏已结束，选择亲自了解你工作的君主评分。名单确认后才收集评分。',
            {'candidates': candidates, 'history': [
                {**{key: value for key, value in entry.items() if key not in ('turns', 'text')},
                 **({'text': entry['text'][:400]} if 'text' in entry else {})}
                for entry in person['history'][-12:]],
             'correspondence_with': list(dict.fromkeys(m['nation'] for m in person['evidence']['letters'] if 'nation' in m))},
            lambda args: _selection(args, roster), period=session.clock(),
            on_fault=lambda exc, attempt: session.record_fault(
                '终局评委选择', exc, actor=ident, stage=f'第 {attempt}/3 次'),
            on_thought=logger(f'[纵横家] {person["name"]}', '选择评委'))
        session.diplomat_call('remember', ident, client.to_save())
        if selection is None:
            result['reason'] = '纵横家未提交有效评委名单'
            continue
        result['judges'] = selection['countries']
        for country in result['judges']:
            judge = session.clients.get(country)
            facts = _score_evidence(person, country)
            if getattr(judge, 'kind', None) == 'llm':
                vote = _model_choice(
                    getattr(judge, 'monarch', judge), VOTE,
                    '你是本局参赛国的君主。请按所见的纵横家实际贡献和可信度评分，每份评分独立。',
                    {'court': roster[country]['name'], **facts}, _score, period=session.clock(),
                    on_fault=lambda exc, attempt: session.record_fault(
                        '终局评分', exc, actor=country, stage=f'{person["name"]} · 第 {attempt}/3 次'),
                    on_thought=logger(f'{roster[country]["name"]}君主', f'评分 · {person["name"]}'))
            else:
                vote = _rule_score(facts)
            if vote is not None:
                result['ratings'].append({'country': country, 'name': roster[country]['name'], **vote})
        scores = sorted(row['score'] for row in result['ratings'])
        if len(scores) < MIN_JUDGES:
            result['reason'] = '有效评分不足三份'
            continue
        result['score'] = Fraction(sum(scores[1:-1]), len(scores) - 2)
    results.sort(key=lambda row: (row['score'] is None, -(row['score'] or 0), row['id']))
    previous = None
    rank = 0
    for index, row in enumerate(results, 1):
        score = row['score']
        if score is None:
            continue
        if score != previous:
            rank, previous = index, score
        row['position'], row['score'] = rank, float(score)
    return results
