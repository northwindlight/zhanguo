"""Resource assets reserved by building orders, separate from spendable stock."""
from dataclasses import replace


def reserved_costs(call, owner):
    return dict(call('native:buildings','reserved_costs',owner))


def inventory_assets(call, owner):
    stocks=call('native:resource-inspection','snapshot',owner)
    prepaid=reserved_costs(call,owner)
    return tuple(replace(row,amount=row.amount+prepaid.get(row.id,0)) for row in stocks)
