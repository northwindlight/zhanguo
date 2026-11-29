"""Court tool captions with verbs scoped to the diplomat DLC."""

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
            return ctx.text(f'diplomat.caption.{verb}', name=name)
        parts.append(name)
    amount = args.get('amount')
    if verb in ('gift', 'pay') and type(amount) is int:
        parts.append(ctx.money(amount))
    return ' '.join(parts)


CAPTIONS = {'court': court_caption}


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
    if data.get('text'):
        result += '\n' + ctx.text('diplomat.result.words', words=data['text'])
    return result


def dialogue_text(text, transcript, visitor, host):
    lines = [text('diplomat.dialogue.head')]
    for turn in transcript:
        role = turn['speaker']
        speaker = visitor if role == 'diplomat' else host + ' ' + text(f'content.{role}')
        lines.append(text('diplomat.dialogue.spoke', speaker=speaker, words=turn['text']))
        payment = turn.get('payment')
        if payment is not None:
            if payment['ok']:
                lines.append(text('diplomat.dialogue.award', amount=payment['amount']))
            else:
                lines.append(text('diplomat.dialogue.award_failed', reason=payment['message']))
    return '\n'.join(lines)


RECEIPTS = {'court': court_receipt}
