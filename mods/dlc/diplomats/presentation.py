"""Render diplomatic actions and the private audience panel."""
from .office import LETTER_BASE_FEE, LETTER_CHARS_PER_GOLD
from .strategy import MODES, QUESTIONS

VERBS = ('gift', 'letter', 'invite', 'accept', 'decline', 'pay', 'decline_funds', 'spy')


def court_caption(args, actor, receipt, ctx):
    verb = args.get('action')
    if verb not in VERBS:
        return None
    parts = [ctx.text(f'diplomat.court.{verb}')]
    data = receipt.get('data') or {}
    diplomat = data.get('diplomat_name') or args.get('diplomat')
    if isinstance(diplomat, str):
        name = ctx.name(diplomat, ctx._names)
        if verb in ('invite', 'accept'):
            title = data.get('academic_title')
            return ctx.text(f'diplomat.caption.{verb}', name=f'{name}〔{title}〕' if title else name)
        parts.append(name)
    amount = args.get('amount')
    if verb in ('gift', 'pay') and type(amount) is int:
        parts.append(ctx.money(amount))
    return ' '.join(parts)


CAPTIONS = {'court': court_caption, 'revise_strategy': lambda args, actor, receipt, ctx: ctx.text('diplomat.strategy.revise')}


def court_receipt(args, receipt, actor, ctx):
    verb = args.get('action')
    if not receipt['ok'] or verb not in VERBS:
        return None
    data = receipt.get('data') or {}
    name = data.get('diplomat_name') or ctx.name(data.get('diplomat', args.get('diplomat')), ctx._names)
    values = {'name': name}
    if verb in ('invite', 'accept'):
        role = ctx.label('content', data.get('role', args.get('role', 'monarch')))
        outcome = data.get('meeting', 'pending')
        result = ctx.text(f'diplomat.result.{verb}.{outcome}', name=name, role=role)
        if title := data.get('academic_title'):
            result += '\n' + ctx.text('diplomat.panel.academic_title', title=title)
        policy = data.get('policy')
        if isinstance(policy, dict):
            result += '\n' + ctx.receipt_body('ask_monarch', {}, policy, actor)
    else:
        if verb in ('gift', 'pay'):
            values['amount'] = ctx.money(data['amount'])
        elif verb == 'letter':
            values.update(fee=ctx.money(data['fee']), arrival=data['arrival'])
        elif verb == 'spy':
            values.update(fee=ctx.money(data['fee']), ready=data['ready'], number=data['id'])
        result = ctx.text(f'diplomat.result.{verb}', **values)
        if 'funding_remaining' in data:
            remaining = data['funding_remaining']
            result += ' ' + (ctx.text('diplomat.result.funds_remaining', amount=ctx.money(remaining))
                             if remaining else ctx.text('diplomat.result.funds_paid'))
    if data.get('text'):
        result += '\n' + ctx.text('diplomat.result.words', words=data['text'])
    return result


def request_audience_receipt(args, receipt, actor, ctx):
    if not receipt['ok']:
        return None
    role = ctx.label('content', receipt['data']['role'])
    return ctx.text('diplomat.result.request_audience', role=role, period=receipt['period'] + 1)


def strategy_panel(data, args, actor, ctx, *, in_audience=False):
    if not isinstance(data, dict) or 'review_due' not in data:
        return None
    text = ctx.text
    lines = [text('diplomat.strategy.head')]
    book = data['book']
    if data['review_due'] and not in_audience:
        lines.append(text('diplomat.strategy.due'))
    elif book is not None and not in_audience:
        lines.append(text('diplomat.strategy.dates', written=book['period'], next_review=data['next_review']))
    if book is not None:
        lang = int(text.language.split('-')[0].lower() == 'en')
        fields = QUESTIONS[4:6] if in_audience else QUESTIONS
        for key, zh, en in fields:
            lines.extend(((zh, en)[lang], book[key]))
        lines.append(text('diplomat.strategy.mode', mode=MODES[book['mode']][lang]))
    return '\n'.join(lines) if len(lines) > 1 else None


def personal_panel(ctx, facts, *, in_audience=False):
    text = ctx.text
    names = facts.get('names', {})
    journey = facts.get('journey')
    head = 'diplomat.panel.personal' if in_audience else 'diplomat.panel.activity'
    if journey is not None:
        head = 'diplomat.panel.travel_activity'
    lines = [text(head, name=facts['name'], period=facts['period'], host=facts['host_name'],
                  gold=ctx.money(facts['gold']))]
    if title := facts.get('academic_title'):
        lines.append(text('diplomat.panel.academic_title', title=title))
        if facts.get('study_soon'):
            lines.append(text('diplomat.panel.study_soon'))
    if journey is not None:
        redirects = journey.get('redirects', ())
        target = redirects[-1]['destination'] if redirects else journey['target']
        lines.append(text('diplomat.panel.travel_help', target=names.get(target, target),
                          remaining=journey['arrival'] - facts['period']))
    if current := strategy_panel(facts.get('strategy'), {}, None, ctx, in_audience=in_audience):
        lines.append(current)
    if gift := facts.get('last_observer_gift'):
        lines.append(text('diplomat.panel.observer_gift', period=gift['period'], amount=ctx.money(gift['amount'])))
    inbox = [row for row in facts.get('recent_inbox', []) if row['kind'] == 'letter']
    if count := facts.get('unread_count'):
        lines.append(text('diplomat.panel.unread_count', count=count))
        latest = next(row for row in reversed(inbox) if row.get('unread'))
        lines.append(text('diplomat.panel.unread_mail', period=latest['period'], sender=latest['sender'], words=latest['text']))
        if not in_audience:
            lines.append(text('diplomat.panel.unread_help'))
        inbox = [row for row in inbox if row is not latest]
    if not in_audience:
        for row in facts['recent_history']:
            if row['period'] == facts['period'] and row['action'] in ('decline_invitation', 'auto_decline_invitation'):
                lines.append(text('diplomat.panel.' + row['action'],
                                  host=names.get(row['host'], row['host']), role=text(f'content.{row["role"]}')))
        if audience := facts.get('audience'):
            role = text(f'content.{audience["role"]}')
            lines.append(text('diplomat.panel.appointment', role=role, reason=audience['text']))
        if funds := facts.get('funds'):
            lines.append(text('diplomat.panel.funding', amount=ctx.money(funds['amount']), reason=funds['text']))
        notices = facts.get('recent_notices', [])
        if notices:
            lines.append(text('diplomat.panel.notices'))
            lines.extend(row['text'] for row in notices)
        if inbox:
            lines.append(text('diplomat.panel.inbox'))
            for row in inbox:
                key = 'unread_mail' if row.get('unread') else 'mail'
                lines.append(text(f'diplomat.panel.{key}', period=row['period'], sender=row['sender'], words=row['text']))
    peers = {'letter': 'target', 'travel': 'host', 'donated': 'host', 'paid': 'host'}
    entries = []
    for row in facts['recent_history']:
        action = row['action']
        if action in peers:
            peer = row[peers[action]]
            entries.append((row['period'], text(f'diplomat.panel.ledger_{action}',
                            name=names.get(peer, peer), amount=ctx.money(row['amount']))))
    for row in facts['recent_inbox']:
        if row['kind'] == 'gift':
            entries.append((row['period'], text('diplomat.panel.ledger_gift',
                            name=row['sender'], amount=ctx.money(row['amount']))))
    if entries:
        lines.append(text('diplomat.panel.ledger'))
        lines.extend(text('diplomat.panel.ledger_row', period=period, entry=entry)
                     for period, entry in sorted(entries, key=lambda row: row[0])[-4:])
    lines.append(text('diplomat.panel.letter', base=ctx.money(LETTER_BASE_FEE), chars=LETTER_CHARS_PER_GOLD))
    routes = facts.get('routes', {})
    if routes:
        lines.append(text('diplomat.panel.routes'))
        for route in routes.values():
            key = 'route' if route['fee'] <= facts['gold'] else 'route_walk'
            lines.append(text(f'diplomat.panel.{key}', name=route['name'], fare=ctx.money(route['fee']),
                              turns=route['walk_turns']))
    if not in_audience and journey is None:
        lines.append(text('diplomat.panel.host_help'))
    return '\n'.join(lines)


def state_panel(data, args, actor, ctx):
    if isinstance(data, dict) and 'host_name' in data and 'recent_history' in data:
        return personal_panel(ctx, data)
    return None


def dialogue_text(text, transcript, visitor, host):
    lines = [text('diplomat.dialogue.head')]
    for turn in transcript:
        role = turn['speaker']
        speaker = visitor if role == 'diplomat' else host + ' ' + text(f'content.{role}')
        if turn['text']:
            lines.append(text('diplomat.dialogue.spoke', speaker=speaker, words=turn['text']))
        payment = turn.get('payment')
        if payment is not None:
            if payment['ok']:
                lines.append(text('diplomat.dialogue.award', amount=payment['amount']))
            else:
                lines.append(text('diplomat.dialogue.award_failed', reason=payment['message']))
    return '\n'.join(lines)


RECEIPTS = {'court': court_receipt, 'request_audience': request_audience_receipt,
            'revise_strategy': lambda args, receipt, actor, ctx: strategy_panel(receipt.get('data'), args, actor, ctx)}
PANELS = {'state': state_panel, 'strategy': strategy_panel}
