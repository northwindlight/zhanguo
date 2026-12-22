from engine.runtime import GameMod, Stage, RuleSection
from engine.state import active_unit
from engine.runtime import ModError


class Succession:
    def __init__(self, call):self._call=call;self._enrolled=set();self._world=None;self._domain=None
    def bind_state(self, world, key):self._world,self._domain=world,world.runtime.state_owners[key];return self
    def _write(self):
        if active_unit.get() not in (None,self._domain):raise ModError('Use succession interface')
    def enroll(self, owner):
        self._write()
        if owner not in self._call('native:nation-inspection','ids'):raise ValueError('Nation is not alive')
        self._enrolled.add(owner)
    def settle(self):
        self._write();dead=[]
        for owner in self._call('native:nation-inspection','ids'):
            if owner not in self._enrolled:continue
            sites=self._call('native:nation-inspection','overview',owner).sites
            if any(self._call('native:buildings','has_role',site.id,'capital') for site in sites):continue
            for site in sites:self._call('native:buildings','transfer_site',site.id,None)
            survivors=self._call('native:diplomacy','eliminate',owner)
            self._call('native:army','remove_nation',owner);self._call('native:army','disengage',survivors)
            self._call('native:nations','extinguish',owner,'No completed capital remains')
            self._world.runtime.deactivate_actor(self._world,owner)
            dead.append(owner)
        return tuple(dead)
    def to_save(self):return {'enrolled':sorted(self._enrolled)}
    def restore(self, data):
        self._write()
        if not isinstance(data,dict) or set(data)!={'enrolled'} or not isinstance(data['enrolled'],list) or len(set(data['enrolled']))!=len(data['enrolled']):raise ValueError('Invalid succession save')
        for owner in data['enrolled']:self._call('native:nation-inspection','get',owner)
        self._enrolled=set(data['enrolled'])


class SuccessionMod(GameMod):
    def mixins(self):return ()
    def initialize_world(self, world):world.succession=Succession(lambda cap,method,*args:self.runtime.object_call(world,cap,method,*args))
    def objects(self, world):return {'native:succession':world.succession}
    def save_state(self, world):return world.succession.to_save()
    def load_state(self, world, state):world.succession.restore(state)
    def rule_sections(self, world=None):
        return (RuleSection('灭国缴获', '夺取最后一座已完工市政厅使对方灭国，下一回合开始时缴获其余下的正数金币和实物库存。'
                            '负余额和贷款不转移。缴获直接入库，收款国收到明细，不计产出、税收或贸易。',
                            keywords=('灭国', '缴获', '市政厅')),)

    def stages(self):
        return (Stage('native:succession.settle', self._settle, hook='succession',
                      needs=('claims.resolved',), provides=('actors.eliminated',)),
                Stage('native:succession.loot', self._loot, hook='cycle.end',
                      after=('native:government.advance',)))

    def _settle(self, world, context):
        losses = self.runtime.object_call(world, 'native:buildings', 'take_capital_losses')
        dead = world.succession.settle()
        context['extinct_nations'] = dead
        alive = set(self.runtime.object_call(world, 'native:nation-inspection', 'ids'))
        captors = {}
        for source in dead:
            target, seen = source, set()
            while target in losses and target not in seen:
                seen.add(target)
                target = losses[target]
            if target in alive:
                captors[source] = target
        context['captors'] = captors

    def _loot(self, world, context):
        """After the clock ticks, before any new actions or the boundary save."""
        def call(cap, method, *args, **kwargs):
            return self.runtime.object_call(world, cap, method, *args, **kwargs)

        operations, receipts = [], []
        for source, target in context['captors'].items():
            goods = {r.id: r.amount for r in call('native:resource-exchange', 'snapshot', source)
                     if r.amount > 0}
            private = context.get('seized_cash', {}).get(source, 0)
            if goods:
                operations.append(dict(owner=source, debits=goods, credits={}))
            credits = dict(goods)
            if private:
                credits['native:gold'] = credits.get('native:gold', 0) + private
            if credits:
                operations.append(dict(owner=target, debits={}, credits=credits))
            receipts.append(dict(source=source, target=target, resources=goods, **(
                {'seized_cash': private} if private else {})))
        if operations:
            call('native:resource-exchange', 'exchange_batch', operations)
        labels = {'native:gold': '金币', 'native:wood': '木材', 'native:food': '粮食',
                  'native:ore': '矿石', 'native:oil': '石油', 'native:supply': '补给',
                  'native:equipment': '装备'}
        for row in receipts:
            name = call('native:nation-inspection', 'get', row['source']).name
            items = [f'{labels.get(k, k)} {v}' for k, v in row['resources'].items()]
            if row.get('seized_cash'):
                items.append(f'没收属地余额 {row["seized_cash"]} 金')
            detail = '、'.join(items) or '无可缴获库存'
            call('native:intelligence', 'emit', 'conquest-loot', f'灭国缴获已入库（{name}）：{detail}。',
                 parties=(row['target'],), details={**row, 'importance': 'major'})
        context['conquest_loot'] = tuple(receipts)
