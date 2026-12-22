"""Turn-local production orders. No live account changes during planning."""
from collections import defaultdict
from math import floor
from copy import deepcopy

GOLD = 'native:gold'
TAX_PERCENT = 30


class ProductionBatch:
    def __init__(self, people):
        self.accounts = {key: dict(p['industry']['accounts']) for key, p in people.items()}
        self.carry = {key: deepcopy(p['industry']['carry']) for key, p in people.items()}
        self.pending = {}
        self.results = {}
        self.hosts = {}
        self.taxes = defaultdict(int)

    def reserve(self, quote, investor, host, identity, inputs, sold):
        account = self.accounts[investor]
        balance = account.get(host, 0)
        # Both slippage and fractional currency belong to this local account.
        owner = f'{investor}@{host}'
        orders = [(key, n, 'buy') for key, n in inputs]
        orders.extend((key, n, 'sell') for key, n in sold if key != GOLD)
        try:
            trades = quote(owner, orders, balance, self.pending) if orders else ()
        except ValueError:
            return 'market-unavailable'
        if trades is None:
            return 'insufficient-funds'
        self.hosts[owner] = host
        cost = sum(t.gold for t in trades if t.side == 'buy')
        gross = sum(t.gold for t in trades if t.side == 'sell') + dict(sold).get(GOLD, 0)
        income, tax = gross, 0
        if not inputs:
            # Split cleared gold only. Market carry has already been applied.
            carry = self.carry[investor]
            def split(pct, previous):
                exact = gross * pct / 100 + previous
                paid = floor(exact + 1e-9)
                return paid, max(0., exact - paid)
            income, carry['personal'][host] = split(100 - TAX_PERCENT, carry['personal'].get(host, 0.))
            tax, carry['tax'][host] = split(TAX_PERCENT, carry['tax'].get(host, 0.))
            self.taxes[host] += tax
        account[host] = balance - cost + income
        self.results[identity] = dict(gross=gross, income=income, tax=tax, cost=cost, profit=income-cost)
        return 'running'

    def credits(self):
        return [{'owner': host, 'debits': {}, 'credits': {GOLD: tax}}
                for host, tax in self.taxes.items() if tax]
