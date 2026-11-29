"""Court tool captions with verbs scoped to the diplomat DLC."""

VERBS = ('gift', 'letter', 'invite', 'accept', 'decline', 'pay', 'decline_funds', 'spy')


def court_caption(args, actor, receipt, ctx):
    verb = args.get('action')
    if verb not in VERBS:
        return None
    parts = [ctx.text(f'diplomat.court.{verb}')]
    diplomat = args.get('diplomat')
    if isinstance(diplomat, str):
        parts.append(ctx.name(diplomat, ctx._names))
    amount = args.get('amount')
    if verb in ('gift', 'pay') and type(amount) is int:
        parts.append(ctx.money(amount))
    role = args.get('role')
    if role in ('monarch', 'minister'):
        parts.append(ctx.label('content', role))
    return ' '.join(parts)


CAPTIONS = {'court': court_caption}
