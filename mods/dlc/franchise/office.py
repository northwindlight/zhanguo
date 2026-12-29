"""The extended office is the sole writer of both personal and local cash."""
from copy import deepcopy
from math import floor, isfinite

from mods.native.contracts.economy import quoted_total
from ..diplomats.office import DiplomatOffice, GOLD, TEXT_LIMIT, text_field, positive_gold

INDUSTRY_LEDGER_LIMIT = 8
INDUSTRY_PHASES = ('gather', 'industry')
COURT_ACTIONS = ('accept_franchise', 'decline_franchise', 'revoke_franchise',
                 'confiscate_industry', 'accept_sale', 'decline_sale')


class FranchiseOffice(DiplomatOffice):
    court_actions = DiplomatOffice.court_actions + COURT_ACTIONS
    court_request_hint = ('特许申请用 court(action=accept_franchise, diplomat=纵横家ID) 批准，'
                          '用 decline_franchise 拒绝。收购用 accept_sale/decline_sale，须传 building。')

    @staticmethod
    def _new_industry():
        return {'franchises': {}, 'capital': {}, 'sales': [], 'ledger': [], 'accounts': {},
                'carry': {'personal': {}, 'tax': {}}, 'history': {}, 'losses': {}}

    def initialize(self, *args, **kwargs):
        super().initialize(*args, **kwargs)
        for person in self.people.values():
            person['industry'] = self._new_industry()

    def restore(self, data):
        # Keep base save validation and cross-check property against the building registry.
        data = deepcopy(data)
        books = {key: p.pop('industry', None) for key, p in data['people'].items()}
        super().restore(data)
        holdings = {key: {} for key in self.people}
        for item in self.call('native:buildings', 'private_holdings'):
            if item['investor'] not in holdings:
                raise ValueError('私人产业缺少投资者')
            holdings[item['investor']][str(item['id'])] = item
        for ident, book in books.items():
            self._validate_industry(book, self.people[ident])
            if book['capital'].keys() != holdings[ident].keys():
                raise ValueError('私人产业造价账与产权不一致')
            for offer in book['sales']:
                item = holdings[ident].get(str(offer['building']))
                if not item or not item['completed'] or item['host'] != offer['host']:
                    raise ValueError('私人产业出售申请与产权不一致')
            self.people[ident]['industry'] = book

    def status(self, actor):
        data = super().status(actor)
        for row in data['visitors']:
            row['franchise'] = deepcopy(self._franchise(self.people[row['id']], actor))
        return data

    def court(self, actor, action, diplomat, *, building=0, **kwargs):
        if action not in COURT_ACTIONS:
            return super().court(actor, action, diplomat, **kwargs)
        ident = self.resolve_diplomat(diplomat)
        if action in ('accept_sale', 'decline_sale'):
            decide = self.accept_industry_sale if action == 'accept_sale' else self.decline_industry_sale
            result = decide(actor, ident, building)
        else:
            result = getattr(self, action)(actor, ident)
        # The court sees the transaction, not the investor's personal cash.
        result.pop('gold', None)
        result.pop('balance', None)
        return {**result, 'diplomat_name': self.people[ident]['name']}

    def travel(self, ident, target, mode):
        p = self._person(ident)
        host = p['host']
        result = super().travel(ident, target, mode)
        self._withdraw_pending_franchises(p, host)
        p['industry']['sales'].clear()
        return {**result, 'gold': p['gold']}

    def reconcile_industry(self, alive=None, *, captors=None, seized=None):
        self._write()
        alive = set(self._alive() if alive is None else alive)
        for identity, ident, host in self.call('native:buildings', 'private_transfers'):
            person = self.people[ident]
            book = person['industry']
            book['sales'] = [r for r in book['sales'] if r['building'] != identity]
            if host is None or self._franchise_active(person, host):
                continue
            if self.call('native:buildings', 'confiscate_private', ident, host, (identity,)):
                book['capital'].pop(str(identity))
                self._history(person, 'industry_confiscated', host=host, buildings=[identity], reason='occupation')
                if host in alive:
                    self._notice('industry-confiscated', person, host,
                                 f'领土易主，{person["name"]}的产业 #{identity} 因无当地特许被没收。')
        for person in self.people.values():
            book = person['industry']
            for host in sorted(set(book['franchises']) - alive):
                record = book['franchises'].pop(host)
                deposit = record['deposit']
                if record['status'] == 'pending':
                    person['gold'] += deposit
                    outcome = '待批押金已解冻'
                else:
                    book['losses'][host] = book['losses'].get(host, 0) + deposit
                    outcome = '已入库押金核销为损失'
                self._history(person, 'franchise_ended', host=host, deposit=deposit, text=outcome)
                person['notices'].append({'kind': 'franchise_ended', 'period': self._period(), 'host': host,
                                          'text': f'{host} 已灭亡，{outcome} {deposit} 金。'})
            accounts = book['accounts']
            for host in sorted(set(accounts) - alive):
                successor, seen = host, set()
                while successor not in alive and successor not in seen:
                    seen.add(successor)
                    successor = (captors or {}).get(successor)
                if successor not in alive or seized is None:
                    continue
                amount = accounts[host]
                retained = self._franchise_active(person, successor)
                if retained:
                    accounts[successor] = accounts.get(successor, 0) + amount
                elif amount:
                    seized[host] = seized.get(host, 0) + amount
                del accounts[host]
                outcome = '本人属地账户' if retained else '国库'
                self._history(person, 'industry_succession', source=host, host=successor, amount=amount,
                              text=f'{host} 灭亡，余额 {amount} 金转入 {successor} 的{outcome}。')

    def _local(self, person, host):
        if host is None or person['host'] != host or person['journey'] is not None:
            raise ValueError('须亲自驻在产业所在国才能管理特许经营和属地资金')
        self._nation(host)
        return person['industry']['accounts']

    def _transfer(self, ident, amount, *, collect):
        self._write()
        person = self._person(ident)
        host = person['host']
        accounts = self._local(person, host)
        balance = accounts.get(host, 0)
        amount = positive_gold(amount)
        if amount > (balance if collect else person['gold']):
            raise ValueError('属地账户余额不足' if collect else '钱袋余额不足')
        delta = amount if collect else -amount
        accounts[host] = balance - delta
        person['gold'] += delta
        self._history(person, 'industry_collect' if collect else 'industry_fund', host=host, amount=amount)
        return {'host': host, 'balance': accounts[host], 'gold': person['gold']}

    def fund_industry(self, ident, amount):
        return self._transfer(ident, amount, collect=False)

    def collect_industry(self, ident, amount):
        return self._transfer(ident, amount, collect=True)

    def _industry_value(self, amounts, side):
        amounts = dict(amounts)
        if not amounts:return 0.0
        rows = self.call('economy:valuation', 'quote', amounts, side)
        return quoted_total(amounts, rows)

    def _franchise(self, person, host):
        return person['industry']['franchises'].get(host)

    def _franchise_active(self, person, host):
        record = self._franchise(person, host)
        return bool(record and record['status'] == 'active')

    def _withdraw_pending_franchises(self, person, host):
        record = self._franchise(person, host)
        if record and record['status'] == 'pending':
            person['gold'] += record['deposit']
            person['industry']['franchises'].pop(host, None)
            self._history(person, 'franchise_withdrawn', host=host, deposit=record['deposit'])

    def request_franchise(self, ident, deposit, text=''):
        self._write()
        person = self._person(ident)
        host = person['host']
        if host is None:raise ValueError('出行途中不能申请特许经营')
        self._nation(host)
        if type(deposit) is not int or deposit < 0:raise ValueError('押金须为非负整数金币')
        if deposit > person['gold']:raise ValueError(f'个人资金不足，押金需 {deposit} 金，现有 {person["gold"]} 金')
        message = text_field(text) if text else ''
        if self._franchise(person, host):raise ValueError('你已持有或已申请该国的特许经营')
        person['gold'] -= deposit
        person['industry']['franchises'][host] = {'status': 'pending', 'deposit': deposit,
                                                   'period': self._period(), 'text': message}
        self._history(person, 'franchise_request', host=host, deposit=deposit, text=message)
        nation = self._nation(host)
        self._notice('franchise-request', person, host,
                     f'{person["name"]}申请在{nation.name}开办特许经营，押金 {deposit} 金。',
                     deposit=deposit, text=message)
        return {'host': host, 'deposit': deposit, 'status': 'pending', 'gold': person['gold'], 'text': message}

    def accept_franchise(self, actor, ident):
        self.reconcile_industry()
        self._write(); nat = self._nation(actor); person = self.people.get(ident)
        if person is None:raise ValueError('请选择有效的纵横家')
        record = self._franchise(person, actor)
        if not record or record['status'] != 'pending':raise ValueError('该纵横家没有待答复的特许经营申请')
        self._local(person, actor)
        if record['deposit']:
            self.call(GOLD, 'credit', actor, record['deposit'])
        record['status'] = 'active'; record['period'] = self._period()
        self._history(person, 'franchise_granted', host=actor, deposit=record['deposit'])
        self._notice('franchise-granted', person, actor,
                     f'{person["name"]}已获{nat.name}特许经营；押金 {record["deposit"]} 金已入库并计为负债。',
                     deposit=record['deposit'])
        return {'host': actor, 'deposit': record['deposit'], 'status': 'active', 'gold': person['gold'],
                'text': record['text']}

    def decline_franchise(self, actor, ident):
        self._write(); nat = self._nation(actor); person = self.people.get(ident)
        if person is None:raise ValueError('请选择有效的纵横家')
        record = self._franchise(person, actor)
        if not record or record['status'] != 'pending':raise ValueError('该纵横家没有待答复的特许经营申请')
        person['gold'] += record['deposit']
        person['industry']['franchises'].pop(actor, None)
        self._history(person, 'franchise_rejected', host=actor, deposit=record['deposit'])
        self._notice('franchise-rejected', person, actor,
                     f'{nat.name}拒绝{person["name"]}的特许经营申请，押金 {record["deposit"]} 金已退还。',
                     deposit=record['deposit'])
        return {'host': actor, 'deposit': record['deposit'], 'status': 'rejected', 'gold': person['gold']}

    def revoke_franchise(self, actor, ident):
        self.reconcile_industry()
        self._write(); nat = self._nation(actor); person = self.people.get(ident)
        if person is None:raise ValueError('请选择有效的纵横家')
        record = self._franchise(person, actor)
        if not record or record['status'] != 'active':raise ValueError('该纵横家没有有效的特许经营')
        self.call('native:bank-cash', 'adjust', GOLD, {actor: -record['deposit']})
        person['gold'] += record['deposit']
        person['industry']['franchises'].pop(actor, None)
        self._history(person, 'franchise_revoked', host=actor, deposit=record['deposit'])
        self._notice('franchise-revoked', person, actor,
                     f'{nat.name}废除了{person["name"]}的特许经营，押金 {record["deposit"]} 金已退还；'
                     '现有产业仍归其所有，但不得新增建设。', deposit=record['deposit'])
        return {'host': actor, 'deposit': record['deposit'], 'status': 'revoked', 'gold': person['gold']}

    def confiscate_industry(self, actor, ident):
        self.reconcile_industry()
        self._write(); nat = self._nation(actor); person = self.people.get(ident)
        if person is None:raise ValueError('请选择有效的纵横家')
        record = self._franchise(person, actor)
        if record and record['status'] == 'active':raise ValueError('必须先废除特许经营，才能没收地产')
        if record and record['status'] == 'pending':raise ValueError('请先拒绝待答复的特许经营申请，或等对方撤回')
        removed = tuple(self.call('native:buildings', 'confiscate_private', ident, actor))
        industry = person['industry']
        for identity in removed:
            industry['capital'].pop(str(identity), None)
        industry['sales'] = [row for row in industry['sales'] if row['building'] not in removed]
        if removed:
            self._history(person, 'industry_confiscated', host=actor, buildings=list(removed))
            self._notice('industry-confiscated', person, actor,
                         f'{person["name"]}在{nat.name}的 {len(removed)} 处私人产业已被{nat.name}没收。',
                         buildings=list(removed))
        return {'host': actor, 'diplomat': ident, 'buildings': list(removed), 'count': len(removed),
                'gold': person['gold']}

    def _replacement(self, identity):
        costs = self.call('native:buildings', 'private_replacement', identity)
        value = self._industry_value(costs, 'mid')
        return value, floor(value / 2 + 1e-9)

    def build_industry(self, ident, kind, site=None, x=None, y=None):
        self._write(); person = self._person(ident)
        host = person['host']
        accounts = self._local(person, host)
        try:
            site_id = self.call('native:buildings', 'resolve_site', host, site, x, y)
        except ValueError as exc:
            raise ValueError(f'特许经营仅限当前驻在国：{exc}') from exc
        if not self._franchise_active(person, host):
            raise ValueError('该地块所在国家没有你获得的特许经营；请先向首辅申请')
        quote = self.call('native:buildings', 'private_quote', ident, site_id, kind)
        price = quote['price']
        local = min(accounts.get(host, 0), price)
        if person['gold'] + local < price:
            raise ValueError(f'个人资金不足，建造需 {price} 金')
        result = self.call('native:buildings', 'build_private', ident, site_id, kind, price)
        accounts[host] = accounts.get(host, 0) - local
        person['gold'] -= price - local
        person['industry']['capital'][str(result['id'])] = price
        self._history(person, 'industry_build', host=host, building=result['id'], kind=kind,
                      site=site_id, price=price)
        nation = self._nation(host)
        self._notice('industry-build', person, host,
                     f'{person["name"]}在{nation.name}动工建设私人产业 #{result["id"]}（{kind}），支付 {price} 金。',
                     building=result['id'], kind=kind, price=price)
        return {**result, 'host': host, 'gold': person['gold'], 'kind': kind}

    def demolish_industry(self, ident, identity):
        self.reconcile_industry()
        self._write(); person = self._person(ident)
        if type(identity) is not int or identity < 1:raise ValueError('建筑 ID 须为正整数')
        holding = next((row for row in self.call('native:buildings', 'private_holdings', ident)
                        if row['id'] == identity), None)
        if holding is None:raise ValueError('未找到你的私人产业')
        host = holding['host']
        accounts = self._local(person, host)
        receipt = self.call('native:buildings', 'demolish_private', ident, identity)
        refund_gold = int(floor(float(dict(receipt.refunds).get(GOLD, 0)) + 1e-9))
        accounts[host] = accounts.get(host, 0) + refund_gold
        person['industry']['capital'].pop(str(identity), None)
        person['industry']['sales'] = [row for row in person['industry']['sales'] if row['building'] != identity]
        self._history(person, 'industry_demolished', host=host, building=identity, refund=refund_gold)
        if host is not None and host in self._alive():
            nation = self._nation(host)
            self._notice('industry-demolished', person, host,
                         f'{person["name"]}拆除了在{nation.name}的私人产业 #{identity}。', building=identity)
        return {'building': identity, 'host': host, 'refund': refund_gold, 'balance': accounts[host], 'gold': person['gold']}

    def request_industry_sale(self, ident, identity):
        self.reconcile_industry()
        self._write(); person = self._person(ident)
        if type(identity) is not int or identity < 1:raise ValueError('建筑 ID 须为正整数')
        holding = next((row for row in self.call('native:buildings', 'private_holdings', ident)
                        if row['id'] == identity), None)
        if holding is None:raise ValueError('未找到你的私人产业')
        if not holding['completed']:raise ValueError('在建私人产业不能出售')
        host = holding['host']
        self._local(person, host)
        sales = person['industry']['sales']
        if any(row['building'] == identity for row in sales):raise ValueError('该建筑已有待答复的出售申请')
        _, price = self._replacement(identity)
        sales.append({'host': host, 'building': identity, 'price': price, 'period': self._period()})
        self._history(person, 'industry_sale_request', host=host, building=identity, price=price)
        nation = self._nation(host)
        self._notice('industry-sale-request', person, host,
                     f'{person["name"]}申请以 {price} 金将私人产业 #{identity} 折价出售给{nation.name}。',
                     building=identity, price=price)
        return {'building': identity, 'host': host, 'price': price, 'status': 'pending', 'gold': person['gold']}

    def accept_industry_sale(self, actor, ident, building):
        self.reconcile_industry()
        self._write(); nat = self._nation(actor); person = self.people.get(ident)
        if person is None:raise ValueError('请选择有效的纵横家')
        if type(building) is not int or building < 1:raise ValueError('建筑 ID 须为正整数')
        sales = person['industry']['sales']
        offer = next((row for row in sales if row['building'] == building and row['host'] == actor), None)
        if offer is None:raise ValueError('该纵横家没有这项出售申请')
        holding = next((row for row in self.call('native:buildings', 'private_holdings', ident)
                        if row['id'] == building), None)
        if holding is None or holding['host'] != actor or not holding['completed']:
            raise ValueError('该产业已不在本国或不能出售')
        price = offer['price']
        if self.call(GOLD, 'balance', actor) < price:raise ValueError(f'本国国库金币不足，收购需 {price} 金')
        accounts = self._local(person, actor)
        self.call(GOLD, 'consume', actor, price)
        try:
            self.call('native:buildings', 'sell_private', ident, building)
        except Exception:
            self.call(GOLD, 'credit', actor, price)
            raise
        accounts[actor] = accounts.get(actor, 0) + price
        sales.remove(offer)
        person['industry']['capital'].pop(str(building), None)
        self._history(person, 'industry_sold', host=actor, building=building, price=price)
        self._notice('industry-sold', person, actor,
                     f'{nat.name}以 {price} 金买下{person["name"]}的私人产业 #{building}。',
                     building=building, price=price)
        return {'diplomat': ident, 'host': actor, 'building': building, 'price': price, 'balance': accounts[actor], 'gold': person['gold']}

    def decline_industry_sale(self, actor, ident, building):
        self.reconcile_industry()
        self._write(); nat = self._nation(actor); person = self.people.get(ident)
        if person is None:raise ValueError('请选择有效的纵横家')
        if type(building) is not int or building < 1:raise ValueError('建筑 ID 须为正整数')
        sales = person['industry']['sales']
        offer = next((row for row in sales if row['building'] == building and row['host'] == actor), None)
        if offer is None:raise ValueError('该纵横家没有这项出售申请')
        sales.remove(offer)
        self._history(person, 'industry_sale_declined', host=actor, building=building, price=offer['price'])
        self._notice('industry-sale-declined', person, actor,
                     f'{nat.name}拒绝以 {offer["price"]} 金收购{person["name"]}的私人产业 #{building}。',
                     building=building, price=offer['price'])
        return {'diplomat': ident, 'host': actor, 'building': building, 'price': offer['price'],
                'gold': person['gold']}

    @staticmethod
    def _accumulate(book, entry):
        key = str(entry['building'])
        totals = book['history'].setdefault(key, dict(income=0, tax=0, cost=0, profit=0))
        for field in totals:
            totals[field] += entry[field]

    def prepare_industry(self):
        from .production import ProductionBatch
        self.reconcile_industry()
        return ProductionBatch(self.people)

    def settle_private_industry(self, records, batch):
        self._write()
        grouped = {}
        for record in records:
            result = batch.results.get(record.id, dict(gross=0, income=0, tax=0, cost=0, profit=0))
            entry = {'period': self._period(), 'building': record.id, 'host': record.owner,
                     'site': record.site, 'kind': record.kind, 'phase': record.phase, 'status': record.status,
                     **{field: [list(pair) for pair in getattr(record, field)]
                        for field in ('inputs', 'outputs', 'state_outputs', 'sold_outputs')},
                     **result, 'output_value': round(self._industry_value(record.outputs, 'mid'), 6),
                     'state_value': round(self._industry_value(record.state_outputs, 'mid'), 6),
                     'input_value': result['cost']}
            grouped.setdefault(record.investor, []).append(entry)
        self.call('native:market', 'commit_external', batch.pending)
        for ident, rows in grouped.items():
            book = self.people[ident]['industry']
            book.update(accounts=batch.accounts[ident], carry=batch.carry[ident])
            for entry in rows:
                self._accumulate(book, entry)
            book['ledger'].append({'period': self._period(), 'rows': rows})
            del book['ledger'][:-INDUSTRY_LEDGER_LIMIT]

    def _industry_views(self, ident, holdings, *, detail=False, host=None):
        book = self.people[ident]['industry']
        ledger = book['ledger']
        offers = {row['building']: row for row in book['sales']}
        views = []
        for item in holdings:
            key = str(item['id'])
            rows = [row for snapshot in ledger for row in snapshot['rows']
                    if row['building'] == item['id'] and (host is None or row['host'] == host)]
            last = rows[-1] if rows and rows[-1]['period'] == self._period() - 1 else None
            value, price = self._replacement(item['id'])
            view = {**item, 'capital': book['capital'][key], 'valuation': value,
                    'last': deepcopy(last), 'sale_requested': deepcopy(offers.get(item['id'])),
                    'sale_price': price if item['completed'] and item['host'] else None}
            if host is None:
                view['cumulative'] = deepcopy(book['history'].get(key, {}))
            if detail:
                view['history'] = deepcopy(rows)
            views.append(view)
        return views

    @staticmethod
    def _totals(views):
        totals = {k: sum((v['last'] or {}).get(k, 0) for v in views)
                  for k in ('income', 'tax', 'cost', 'profit', 'output_value', 'state_value')}
        return {**totals, 'expense': totals['cost'], 'net': totals['profit'], 'count': len(views),
                'capital': sum(v['capital'] for v in views), 'valuation': sum(v['valuation'] for v in views)}

    def industry_status(self, ident, building=None):
        person = self._person(ident)
        book = person['industry']
        holdings = self.call('native:buildings', 'private_holdings', ident)
        if building is not None:
            if type(building) is not int:raise ValueError('建筑 ID 须为整数')
            holdings = tuple(row for row in holdings if row['id'] == building)
            if not holdings:raise ValueError('未找到你的私人产业')
        views = self._industry_views(ident, holdings, detail=building is not None)
        franchises = [{'host': host, 'name': self._nation(host).name, **deepcopy(record)}
                      for host, record in book['franchises'].items()]
        return {'period': self._period(), 'gold': person['gold'], 'franchises': franchises,
                'accounts': dict(book['accounts']), 'deposit_losses': dict(book['losses']),
                'deposits': sum(r['deposit'] for r in franchises if r['status'] == 'active'),
                'buildings': views, 'last_period': self._period()-1 if book['ledger'] else None,
                'totals': self._totals(views), 'host': person['host'],
                'cumulative': {k: sum(r[k] for key, r in book['history'].items()
                                      if building is None or key == str(building))
                               for k in ('income', 'tax', 'cost', 'profit')},
                'kinds': list(self.call('native:buildings', 'private_kinds')),
                'pending_sales': deepcopy(book['sales'])}

    def private_industry_status(self, actor):
        self._nation(actor)
        holdings = self.call('native:buildings', 'private_holdings')
        rows = []
        for ident, person in self.people.items():
            record = self._franchise(person, actor)
            owned = [r for r in holdings if r['host'] == actor and r['investor'] == ident]
            if not owned and not record:
                continue
            views = self._industry_views(ident, owned, host=actor)
            rows.append({'diplomat': ident, 'name': person['name'], 'franchise': deepcopy(record),
                         'buildings': views, 'totals': self._totals(views)})
        return {'period': self._period(), 'host': actor, 'investors': rows,
                'local_cash': sum(p['industry']['accounts'].get(actor, 0) for p in self.people.values()),
                'totals': self._totals([v for row in rows for v in row['buildings']]),
                'deposits': sum(r['franchise']['deposit'] for r in rows
                                if r['franchise'] and r['franchise']['status'] == 'active')}

    def _validate_industry(self, data, row):
        def finite(value):
            return type(value) in (int, float) and isfinite(value)
        period = self._period()
        if not isinstance(data, dict) or data.keys() != self._new_industry().keys():
            raise ValueError('Invalid diplomat industry state')
        for field in ('accounts', 'losses'):
            values = data[field]
            if not isinstance(values, dict) or any(k not in self.roles or type(v) is not int or v < 0
                                                   for k,v in values.items()):
                raise ValueError('Invalid industry account')
        if not isinstance(data['history'], dict):
            raise ValueError('Invalid industry history')
        for key, totals in data['history'].items():
            if (not key.isdecimal() or not isinstance(totals, dict)
                    or set(totals) != {'cost', 'income', 'profit', 'tax'}
                    or any(type(v) is not int or k != 'profit' and v < 0 for k,v in totals.items())
                    or totals['profit'] != totals['income'] - totals['cost']):
                raise ValueError('Invalid industry totals')
        franchises = data['franchises']
        if not isinstance(franchises, dict): raise ValueError('Invalid diplomatic franchises')
        for host, record in franchises.items():
            if (not isinstance(host, str) or not host or not isinstance(record, dict)
                    or set(record) != {'status', 'deposit', 'period', 'text'}
                    or record['status'] not in ('pending', 'active') or host not in self._alive()
                    or record['status']=='pending' and host != row['host']
                    or type(record['deposit']) is not int or record['deposit'] < 0
                    or type(record['period']) is not int or not 0 <= record['period'] <= period
                    or not isinstance(record['text'], str) or len(record['text']) > TEXT_LIMIT
                    or '\x00' in record['text']):
                raise ValueError('Invalid diplomatic franchise')
        capital = data['capital']
        if not isinstance(capital, dict): raise ValueError('Invalid industry capital')
        for key, value in capital.items():
            if not isinstance(key, str) or not key.isdigit() or type(value) is not int or value < 0:
                raise ValueError('Invalid industry capital')
        sales = data['sales']
        if not isinstance(sales, list): raise ValueError('Invalid industry sale offers')
        sale_ids = set()
        for offer in sales:
            if (not isinstance(offer, dict) or set(offer) != {'building', 'price', 'period', 'host'} or offer['host'] != row['host']
                    or type(offer['building']) is not int or offer['building'] < 1
                    or offer['building'] in sale_ids or type(offer['price']) is not int or offer['price'] < 0
                    or type(offer['period']) is not int or not 0 <= offer['period'] <= period):
                raise ValueError('Invalid industry sale offer')
            sale_ids.add(offer['building'])
        carry = data['carry']
        if not isinstance(carry, dict) or set(carry) != {'personal', 'tax'}:
            raise ValueError('Invalid industry carry')
        for balances in carry.values():
            if not isinstance(balances, dict) or any(host not in self.roles or not finite(v) or not 0 <= v < 1
                                                     for host,v in balances.items()):
                raise ValueError('Invalid industry money carry')
        ledger = data['ledger']
        if not isinstance(ledger, list) or len(ledger) > INDUSTRY_LEDGER_LIMIT:
            raise ValueError('Invalid industry ledger')
        pair_fields = ('inputs', 'outputs', 'state_outputs', 'sold_outputs')
        row_fields = {'period', 'building', 'host', 'site', 'kind', 'phase', 'status', *pair_fields,
                      'gross', 'income', 'tax', 'cost', 'profit', 'output_value', 'state_value', 'input_value'}
        for snapshot in ledger:
            if (not isinstance(snapshot, dict) or set(snapshot) != {'period', 'rows'}
                    or type(snapshot['period']) is not int or not 0 <= snapshot['period'] <= period
                    or not isinstance(snapshot['rows'], list)):
                raise ValueError('Invalid industry ledger period')
            for entry in snapshot['rows']:
                if (not isinstance(entry, dict) or set(entry) != row_fields
                        or type(entry['period']) is not int or not 0 <= entry['period'] <= period
                        or type(entry['building']) is not int or entry['building'] < 1
                        or not (entry['host'] is None or isinstance(entry['host'], str))
                        or not isinstance(entry['site'], str) or not isinstance(entry['kind'], str)
                        or entry['phase'] not in INDUSTRY_PHASES or not isinstance(entry['status'], str)
                        or type(entry['income']) is not int or entry['income'] < 0
                        or type(entry['cost']) is not int or entry['cost'] < 0
                        or type(entry['profit']) is not int or entry['profit'] != entry['income'] - entry['cost']
                        or type(entry['tax']) is not int or entry['tax'] < 0
                        or any(not finite(entry[key]) or entry[key] < 0
                               for key in ('gross', 'output_value', 'state_value', 'input_value'))):
                    raise ValueError('Invalid industry ledger entry')
                for key in pair_fields:
                    if (not isinstance(entry[key], list) or any(
                            not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str)
                            or not finite(pair[1]) or pair[1] < 0 for pair in entry[key])):
                        raise ValueError('Invalid industry ledger resources')
