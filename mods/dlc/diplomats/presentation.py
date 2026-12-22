"""Render diplomatic actions and the private audience panel."""
from .office import LETTER_BASE_FEE, LETTER_CHARS_PER_GOLD

VERBS = ('gift', 'letter', 'invite', 'accept', 'decline', 'pay', 'decline_funds', 'spy',
         'accept_franchise', 'decline_franchise', 'revoke_franchise', 'confiscate_industry',
         'accept_sale', 'decline_sale')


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
        elif verb in ('accept_franchise', 'decline_franchise', 'revoke_franchise'):
            values.update(deposit=ctx.money(data['deposit']))
        elif verb == 'confiscate_industry':
            values.update(count=data['count'])
        elif verb in ('accept_sale', 'decline_sale'):
            values.update(building=data['building'], price=ctx.money(data['price']))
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
    if book is not None and (in_audience or not data['review_due']):
        lines.append(text('diplomat.strategy.dates', written=book['period'], next_review=data['next_review']))
    if data['review_due']:
        if in_audience and book is not None:
            lines.append(text('diplomat.strategy.audience_due'))
        elif not in_audience:
            lines.append(text('diplomat.strategy.due'))
    if book is not None:
        lines.append(book['text'])
    return '\n'.join(lines) if len(lines) > 1 else None


def _activity_opening(text, facts):
    period = facts['period']
    if journey := facts.get('journey'):
        names = facts['names']
        redirects = journey.get('redirects', ())
        source = journey['from']
        target = redirects[-1]['destination'] if redirects else journey['target']
        location = text('diplomat.opening.road', period=period, source=names.get(source, source),
                        target=names.get(target, target), remaining=journey['arrival'] - period)
    else:
        location = text('diplomat.opening.inn', period=period, host=facts['host_name'])
    activities = text('diplomat.opening.library') if facts.get('library_enabled') else ''
    return text('diplomat.opening.private', location=location, activities=activities)


def personal_panel(ctx, facts, *, in_audience=False):
    text = ctx.text
    names = facts.get('names', {})
    journey = facts.get('journey')
    head = 'diplomat.panel.personal' if in_audience else 'diplomat.panel.activity'
    lines = [text(head, name=facts['name'], gold=ctx.money(facts['gold']))]
    if not in_audience:
        lines.insert(0, _activity_opening(text, facts) + '\n')
    if restriction := facts.get('court_restriction'):
        lines.append(restriction)
    if not in_audience and (meetings := facts.get('peer_meetings')):
        if meetings['nearby']:
            nearby = '、'.join(f'{peer["name"]}（{peer["id"]}）' for peer in meetings['nearby'])
            lines.append(text('diplomat.panel.nearby', peers=nearby))
        if appointment := meetings['appointment']:
            lines.append(text('diplomat.panel.peer_appointment', period=appointment['period'],
                              location=names[appointment['host']], topic=appointment['text']))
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
            lines.append(text('diplomat.panel.route', name=route['name'], fare=ctx.money(route['fee']),
                              turns=route['walk_turns'], arrival=facts['period'] + route['walk_turns']))
    if not in_audience and facts.get('industry_active'):
        lines.append(text('diplomat.panel.industry_help'))
    if not in_audience and journey is None:
        lines.append(text('diplomat.panel.host_help'))
    return '\n'.join(lines)


def state_panel(data, args, actor, ctx):
    if isinstance(data, dict) and 'host_name' in data and 'recent_history' in data:
        return personal_panel(ctx, data)
    return None


def dialogue_text(text, transcript, visitor, host, *, speakers=None):
    lines = [text('diplomat.dialogue.head')]
    for turn in transcript:
        role = turn['speaker']
        if speakers is None:
            speaker = visitor if role == 'diplomat' else host + ' ' + text(f'content.{role}')
        else:
            speaker = speakers[role]
        if turn['text']:
            lines.append(text('diplomat.dialogue.spoke', speaker=speaker, words=turn['text']))
        payment = turn.get('payment')
        if payment is not None:
            if payment['ok']:
                lines.append(text('diplomat.dialogue.award', amount=payment['amount']))
            else:
                lines.append(text('diplomat.dialogue.award_failed', reason=payment['message']))
    return '\n'.join(lines)


def _named(ident, ctx):
    label = ctx.name(ident, ctx._names)
    return f'{label}（{ident}）' if label != ident else ident


def _inbox(data, args, actor, ctx):
    if not isinstance(data, list):
        return None
    lines = []
    for row in data:
        sender = row['sender']
        period = row['period']
        ident = row['from']
        who = f'{sender}（{ident}）' if sender != ident else sender
        title = f'第{period}回合，{who}'
        if row['kind'] == 'gift':
            title += f'赠你{ctx.money(row["amount"])}。'
        else:
            title += '来信。'
        if row.get('text'):
            title += '\n' + row['text']
        lines.append(title)
    return '\n\n'.join(lines) or '暂无私人来信或赠金。'


HISTORY_ACTIONS = {
    'accept':'准予请见','decline':'拒绝请见','invite':'收到召见',
    'request_funds':'请款','decline_funds':'拒绝资助','paid':'到账',
    'request_audience':'请见','decline_invitation':'谢绝召见','auto_decline_invitation':'未答复，自动谢绝召见',
    'letter':'寄信','travel':'乘车出行','walk':'徒步出发','walk_arrival':'徒步抵达',
    'refuge':'避难抵达','donated':'向国库献金','buy_report':'购买报表','audience':'密谈',
    'peer_meeting':'同行密谈','peer_meeting_reply':'密谈邀约答复','peer_meeting_cancelled':'同行密谈取消',
    'franchise_request':'申请特许经营','franchise_granted':'获得特许经营','franchise_rejected':'特许经营被拒',
    'franchise_revoked':'特许经营被废除','franchise_withdrawn':'撤回特许经营申请','franchise_ended':'特许经营终止',
    'industry_collect':'领取属地资金','industry_fund':'补充属地资金','industry_succession':'亡国属地结算',
    'industry_build':'建设私人产业','industry_demolished':'拆除私人产业','industry_sale_request':'申请出售私人产业',
    'industry_sold':'售出私人产业','industry_sale_declined':'出售申请被拒','industry_confiscated':'私人产业被没收',
}


def _personal_history(data, args, actor, ctx):
    if not isinstance(data, list):
        return None
    lines = []
    for row in data:
        action = row['action']
        if action not in HISTORY_ACTIONS:
            lines.append(ctx.format(row,ctx._names))
            continue
        parts = [f'第{row["period"]}回合 {HISTORY_ACTIONS[action]}']
        if row.get('source'):
            parts.append(f'自{_named(row["source"],ctx)}')
        if target := row.get('target') or row.get('host'):
            parts.append(_named(target,ctx))
        if row.get('role'):
            parts.append(ctx.label('content',row['role']))
        if 'amount' in row:
            parts.append(ctx.money(row['amount']))
        if 'turn' in row:
            parts.append(f'报表第{row["turn"]}期')
        if 'fee' in row:
            parts.append(f'费用{ctx.money(row["fee"])}')
        if 'arrival' in row:
            parts.append(f'预计第{row["arrival"]}回合抵达')
        if action in ('audience', 'peer_meeting'):
            parts.append('中断' if row['interrupted'] else '完成')
        line = '，'.join(parts)+'。'
        if row.get('text'):
            line += '\n' + row['text']
        if row.get('turns'):
            host = ctx.name(row['host'],ctx._names)
            speakers = ({turn['speaker']: ctx.name(turn['speaker'], ctx._names) for turn in row['turns']}
                        if action == 'peer_meeting' else None)
            line += '\n' + dialogue_text(ctx.text, row['turns'], ctx.name(actor, ctx._names), host, speakers=speakers)
        lines.append(line)
    return '\n\n'.join(lines) or '暂无个人活动记录。'


def _contacts(data, args, actor, ctx):
    if not isinstance(data, dict) or 'diplomats' not in data or 'nations' not in data:
        return None
    return '\n'.join(title+'：'+('、'.join(f'{row["name"]}（{row["id"]}）' for row in data[key]) or '无')
                     for key,title in (('nations','可通信国家'),('diplomats','可通信纵横家')))


def _diplomat_status(data, args, actor, ctx):
    if not isinstance(data, dict) or 'visitors' not in data:
        return None
    roles = '、'.join(ctx.label('content',role) for role in data['roles']) or '无'
    lines = [f'第 {data["court_opens"]} 回合起可接见纵横家。',
             f'本国本期还可主动召见{data["invitations_remaining"]}人。可接见者：{roles}。', '本国访客：']
    if not data['visitors']:
        lines.append('暂无访客。')
    for row in data['visitors']:
        line = f'{row["name"]}（{row["id"]}）'
        if audience := row.get('audience'):
            role = ctx.label('content',audience['role'])
            if audience['kind'] == 'request':
                status = '已获准请见' if audience['accepted'] else '请求见'
            else:
                status = '已同意召见' if audience['accepted'] else '待答复召见'
            line += f'。{status}{role}：{audience["text"]}'
        if funds := row.get('funds'):
            line += f'。待答复请款{ctx.money(funds["amount"])}：{funds["text"]}'
        if franchise := row.get('franchise'):
            status = '待答复特许经营申请' if franchise['status'] == 'pending' else '已获特许经营'
            line += f'。{status}，押金{ctx.money(franchise["deposit"])}'
            if franchise.get('text'):line += f'：{franchise["text"]}'
        lines.append(line)
    lines.append('可通信名录：'+('、'.join(f'{row["name"]}（{row["id"]}）' for row in data['contacts']) or '无'))
    for key,label in (('investigations','调查'),('ranking','排名')):
        if data.get(key):
            lines.extend([label+'：',ctx.format(data[key],ctx._names)])
    return '\n'.join(lines)


def _write_letter(args, receipt, actor, ctx):
    data = receipt.get('data')
    if not receipt['ok'] or not isinstance(data,dict) or 'message' not in data:
        return None
    line = (f'已寄给{_named(data["target"],ctx)}，花费{ctx.money(data["fee"])}。'
            f'个人余{ctx.money(data["gold"])}，预计第{data["arrival"]}回合送达。')
    body = data['message'].get('text')
    return line+'\n'+body if body else line


def _book_title(row):
    origin = row.get('author_role') or f'第{row["period"]}回合刊藏'
    return f'《{row["title"]}》（{row["id"]}），{row["author"]}著，{row["category"]}，{row["characters"]}字，{origin}。'


def _library(data, args, actor, ctx):
    if not isinstance(data,dict) or 'books' not in data:
        return None
    lines = [_book_title(row) for row in data['books']]
    if data.get('next_cursor') is not None:
        lines.append(f'下一页传 arguments.cursor={data["next_cursor"]}。')
    return '\n'.join(lines) or '没有符合条件的书。'


def _book(data, args, actor, ctx):
    if not isinstance(data,dict) or 'next_offset' not in data:
        return None
    lines = [_book_title(data),f'本页从 offset={data["offset"]} 开始。',data['text']]
    offset = data['next_offset']
    lines.append(f'续读传 arguments.offset={offset}。' if offset is not None else '已到书末。')
    return '\n'.join(lines)


def _industry_num(value):
    return f'{value:g}' if isinstance(value, (int, float)) else str(value)


def _industry_pairs(pairs, ctx):
    if not pairs:return '无'
    return '、'.join(f'{ctx.label("content", key)}{_industry_num(amount)}' for key, amount in pairs)


def _industry_status_text(status):
    return {'insufficient-funds':'属地资金不足停产', 'market-unavailable':'市场无法成交停产',
            'running': '运行', 'idle': '无产出', 'missing-input': '缺原料停产',
            'energy-shortage': '电力不足停产', 'unowned': '无主停工'}.get(status, status)


def _industry_building_lines(view, ctx):
    name = ctx.label('content', view['kind'])
    status = '已落成' if view['completed'] else '施工中'
    lines = [f'#{view["id"]} {name} · {view["site"]}（{view["position"][0]},{view["position"][1]}） · {status} · '
             f'所在国 {view["host"] or "无主"} · 建造成本 {ctx.money(view.get("capital", 0))} · 重造估值 {ctx.money(view["valuation"])}' ]
    if view['completed'] and view.get('sale_price') is not None:
        request = view.get('sale_requested')
        if request:
            lines.append(f'   折价出售：{ctx.money(request["price"])}（已向首辅申请，待答复）。')
        else:
            lines.append(f'   折价出售：{ctx.money(view["sale_price"])}。')
    last = view.get('last')
    if last:
        if last['status'] == 'running':
            detail = f'   上期（第{last["period"]}回合）：产出 {_industry_pairs(last["outputs"], ctx)}'
            if last['phase'] == 'industry':
                detail += f'，其中入国库 {_industry_pairs(last["state_outputs"], ctx)}、出售 {_industry_pairs(last["sold_outputs"], ctx)}'
            elif view["kind"] != "native:gold-mine":
                detail += f'，按市价出售 {_industry_pairs(last["sold_outputs"], ctx)}'
            detail += f'；产出市值约 {_industry_num(last["output_value"])} 金'
            detail += f'；投资者收入 {ctx.money(last["income"])}'
            if last['tax']:detail += f'，税 {ctx.money(last["tax"])}'
            if last['inputs']:
                detail += f'；原料 {_industry_pairs(last["inputs"], ctx)}，私人采购 {ctx.money(last["cost"])}，经营利润 {ctx.money(last["profit"])}'
            lines.append(detail + '。')
        else:
            lines.append(f'   上期（第{last["period"]}回合）：{_industry_status_text(last["status"])}。')
    if totals := view.get('cumulative'):
        lines.append(f'   累计收入 {ctx.money(totals["income"])}，购料 {ctx.money(totals["cost"])}，利润 {ctx.money(totals["profit"])}。')
    history = view.get('history')
    if history and len(history) > 1:
        older = '；'.join(f'第{row["period"]}回合 收入 {ctx.money(row["income"])} 成本 {ctx.money(row["cost"])} 利润 {ctx.money(row["profit"])}'  +
                          (f'（税 {ctx.money(row["tax"])}）' if row['tax'] else '') for row in history[:-1])
        lines.append(f'   更早记录：{older}。')
    return lines


def _industry_panel(data, args, actor, ctx):
    if not isinstance(data, dict) or 'franchises' not in data or 'buildings' not in data:return None
    lines = ['【产业面板】', f'个人钱袋：{ctx.money(data["gold"])}。']
    for host, amount in data['accounts'].items():
        access = '可补资或领取' if data['host'] == host else '须到场领取'
        lines.append(f'{host} 属地余额 {ctx.money(amount)}（{access}）。')
    for host, amount in data['deposit_losses'].items():
        lines.append(f'{host} 亡国押金损失 {ctx.money(amount)}。')
    history = data['cumulative']
    lines.append(f'累计收入 {ctx.money(history["income"])}，购料 {ctx.money(history["cost"])}，经营利润 {ctx.money(history["profit"])}，'
                 f'押金债权 {ctx.money(data["deposits"])}。')
    if data.get('last_period') is not None:
        totals = data['totals']
        lines.append(f'上期（第{data["last_period"]}回合）合计：实得 {ctx.money(totals["income"])}，'
                     f'税 {ctx.money(totals["tax"])}，购料 {ctx.money(totals["cost"])}，经营利润 {ctx.money(totals["net"])}。')
        lines.append(f'现有产业累计建造成本：{ctx.money(totals.get("capital", 0))}。')
    else:
        lines.append('尚无产业结算记录。')
    if data['franchises']:
        lines.append('特许经营：')
        for row in data['franchises']:
            state = '待首辅答复' if row['status'] == 'pending' else '有效（可新建）'
            text = f'{row["name"]}（{row["host"]}）：{state}，押金 {ctx.money(row["deposit"])}，第{row["period"]}回合'
            if row.get('text'):text += f'，说明：{row["text"]}'
            lines.append(text + '。')
    else:
        lines.append('尚未持有特许经营。可用 request_franchise(deposit=押金) 向驻在国首辅申请。')
    if data.get('kinds'):
        lines.append('可建经济建筑：' + '、'.join(ctx.label('content', row['kind']) for row in data['kinds']) + '。')
    if data['buildings']:
        lines.append('我的私人产业：')
        for view in data['buildings']:
            lines.extend(_industry_building_lines(view, ctx))
    elif not data['franchises']:
        lines.append('暂无私人产业。')
    if data.get('pending_sales'):
        lines.append('待答复的出售申请：' + '、'.join(f'#{row["building"]}（{ctx.money(row["price"])}）'
                                                  for row in data['pending_sales']) + '。')
    return '\n'.join(lines)


def _private_industry_panel(data, args, actor, ctx):
    if not isinstance(data, dict) or 'investors' not in data:return None
    lines = ['【私人产业收入】', f'第 {data["period"]} 回合。']
    totals = data['totals']
    lines.append(f'共 {totals["count"]} 栋，重造估值 {ctx.money(totals["valuation"])}，押金负债 {ctx.money(data["deposits"])}，上期税收 {ctx.money(totals["tax"])}。')
    if not data['investors']:
        lines.append('本国暂无特许经营申请或私人产业。')
        return '\n'.join(lines)
    for row in data['investors']:
        franchise = row.get('franchise')
        if franchise is None:text = '无特许经营'
        elif franchise['status'] == 'pending':text = f'特许经营申请待答复（押金 {ctx.money(franchise["deposit"])}）'
        else:text = f'有效特许经营（押金 {ctx.money(franchise["deposit"])}）'
        totals = row['totals']
        lines.append(f'{row["name"]}（{row["diplomat"]}）：{text}。上期投资者实得 {ctx.money(totals["income"])}，'
                     f'税 {ctx.money(totals["tax"])}，产出市值约 {_industry_num(totals["output_value"])} 金，'
                     f'入国库产出市值约 {_industry_num(totals["state_value"])} 金。')
        if franchise and franchise.get('text'):lines.append(f'   申请说明：{franchise["text"]}')
        for view in row['buildings']:
            lines.extend(_industry_building_lines(view, ctx))
    return '\n'.join(lines)


RECEIPTS = {'court': court_receipt, 'request_audience': request_audience_receipt, 'write_letter': _write_letter,
            'request_meeting': lambda args, receipt, actor, ctx: receipt['message'] if receipt['ok'] else None,
            'revise_strategy': lambda args, receipt, actor, ctx: strategy_panel(receipt.get('data'), args, actor, ctx)}
PANELS = {'state': state_panel, 'strategy': strategy_panel, 'diplomat_status': _diplomat_status,
          'inbox': _inbox, 'history': _personal_history, 'contacts': _contacts,
          'library': _library, 'book': _book}

INDUSTRY_PANELS = {'industry': _industry_panel, 'private_industry': _private_industry_panel}
