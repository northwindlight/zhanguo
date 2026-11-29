"""Landless careers, their gold, and formal operations of the host court."""
from copy import deepcopy
from math import ceil, hypot

from engine.player import wire
from engine.runtime import GameMod, Tool
from engine.state import active_unit
from .config import ZHOU

CAPABILITY = 'native:diplomats'
TOWN_HALL = 'native:town-hall'
GOLD = 'native:gold'
ROLES = ('monarch', 'minister')
AUDIENCE_LIMIT = 8
TEXT_LIMIT = 4000
HISTORY_LIMIT = 50


def text_field(text, *, limit=TEXT_LIMIT):
    if not isinstance(text, str) or not text.strip() or len(text.strip()) > limit:
        raise ValueError(f'正文须为 1–{limit} 字')
    return text.strip()


def positive_gold(amount):
    if type(amount) is not int or not 0 < amount <= 2**53 - 1:
        raise ValueError('金额须为正整数金币')
    return amount


def letter_fee(text):
    return 5 + len(text_field(text)) // 10


def town_centers(snapshot):
    sites = {site.id: site for site in snapshot.sites}
    halls = {}
    for building in snapshot.instances:
        if building.kind == TOWN_HALL and building.remaining == 0:
            site = sites[building.site]
            if site.owner is not None:
                halls.setdefault(site.owner, []).append(site.position)
    return {owner: (sum(x for x, _ in points) / len(points), sum(y for _, y in points) / len(points))
            for owner, points in halls.items()}


class DiplomatOffice:
    def __init__(self, call):
        self.call = call
        self.people = {}
        self.roles = {}

    def _write(self):
        if active_unit.get() not in (None, CAPABILITY):
            raise ValueError('须通过纵横家能力接口修改状态')

    def _period(self):
        return self.call('native:government', 'period')

    def _alive(self):
        return self.call('native:nation-inspection', 'ids')

    def _nation(self, actor):
        if not isinstance(actor, str) or actor not in self._alive():
            raise ValueError('请选择存续国家的 ID')
        return self.call('native:nation-inspection', 'get', actor)

    def initialize(self, configs):
        self._write()
        if configs:
            self._nation(ZHOU)
        self.people = {cfg['id']: {'name': cfg['name'], 'host': ZHOU, 'gold': cfg['start_gold'],
                                  'last_period': -1, 'funds': None, 'audience': None,
                                  'journey': None, 'history': [], 'inbox': [], 'model_state': None}
                       for cfg in configs}
        for ident, person in self.people.items():
            self._notice('arrival', person, ZHOU, f'{person["name"]} 已在周王室等待召见。', id=ident)

    def register_court(self, actor, roles):
        self._write()
        self.roles[actor] = list(roles)

    def advance_visitors(self):
        self._write()
        alive = self._alive()
        if not alive:
            return
        period = self._period()
        refuge = ZHOU if ZHOU in alive else alive[0]
        for ident, person in self.people.items():
            journey = person['journey']
            if journey:
                if period < journey['arrival']:
                    continue
                target = next(a for a in (journey['target'], journey['from'], refuge) if a in alive)
                person['host'], person['journey'] = target, None
                self._history(person, 'walk_arrival', host=target)
                self._notice('arrival', person, target, f'{person["name"]} 徒步抵达，可以召见。', id=ident)
            elif person['host'] not in alive:
                person['host'] = refuge
                person['funds'] = person['audience'] = None
                self._notice('arrival', person, refuge, f'{person["name"]} 避难抵达。', id=ident)

    def _person(self, ident, host=None):
        if not isinstance(ident, str) or ident not in self.people:
            raise ValueError('请选择有效的纵横家 ID')
        person = self.people[ident]
        if host is not None and host != person['host']:
            raise ValueError('该纵横家目前不在本国')
        return person

    def _notice(self, kind, person, host, message, **details):
        self.call('native:intelligence', 'emit', f'diplomat-{kind}', message,
                  parties=(host,), details={'diplomat': person['name'], **details})

    def _history(self, person, action, **data):
        person['history'].append({'period': self._period(), 'action': action, **deepcopy(data)})
        del person['history'][:-HISTORY_LIMIT]

    def _role(self, host, role):
        roles = self.roles.get(host, ())
        if not role and roles:
            return roles[0]
        if role not in roles:
            raise ValueError('该国没有所选的接见角色')
        return role

    def status(self, actor):
        return {'roles': list(self.roles.get(actor, ())),
                'contacts': [{'id': ident, 'name': person['name']} for ident, person in self.people.items()],
                'visitors': [{'id': ident, 'name': p['name'], 'audience': deepcopy(p['audience']),
                              'funds': deepcopy(p['funds'])}
                             for ident, p in self.people.items() if p['host'] == actor]}

    def court(self, actor, action, diplomat, *, role='', amount=0, text=''):
        self._write()
        if action in ('gift', 'letter'):
            return self.send_from_court(actor, diplomat, action, amount, text)
        self._nation(actor)
        person = self._person(diplomat, actor)
        if action == 'invite':
            data = {'role': self._role(actor, role), 'accepted': True,
                    'text': text_field(text or '国君邀请你面谈。')}
            if person['audience'] == data:
                raise ValueError('该召见已经登记')
            person['audience'] = data
        elif action in ('accept', 'decline'):
            existing = person['audience']
            if not existing or existing['accepted']:
                raise ValueError('该纵横家没有待答复的接见请求')
            if action == 'accept':
                existing['role'] = self._role(actor, role or existing['role'])
                existing['accepted'] = True
                data = deepcopy(existing)
            else:
                data = {'text': text_field(text or '本次请见未获同意。')}
                person['audience'] = None
        elif action == 'pay':
            return self.pay(actor, diplomat, amount, text=text)
        elif action == 'decline_funds':
            if person['funds'] is None:
                raise ValueError('该纵横家没有待答复的资金请求')
            data = {'text': text_field(text or '本次资助请求未获同意。')}
            person['funds'] = None
        else:
            raise ValueError('朝廷动作须为 gift、letter、invite、accept、decline、pay 或 decline_funds')
        self._history(person, action, host=actor, **data)
        return {'diplomat': diplomat, **data}

    def send_from_court(self, actor, ident, action, amount, text):
        self._write()
        sender = self._nation(actor)
        person = self._person(ident)
        message = {'period': self._period(), 'from': actor, 'sender': sender.name, 'kind': action}
        if action == 'letter':
            if amount:
                raise ValueError('寄信与赠金分别办理，请用 gift 支付金币')
            message['text'] = text_field(text)
            fee = letter_fee(message['text'])
        elif action == 'gift':
            message['text'] = text_field(text) if text else ''
            message['amount'] = positive_gold(amount)
            fee = 0
        else:
            raise ValueError('远程往来须为 gift 或 letter')
        cost = fee + message.get('amount', 0)
        if self.call(GOLD, 'balance', actor) < cost:
            raise ValueError('本国国库金币不足')
        self.call(GOLD, 'consume', actor, cost)
        if action == 'gift':
            person['gold'] += message['amount']
        person['inbox'].append(message)
        del person['inbox'][:-HISTORY_LIMIT]
        return {'diplomat': ident, 'fee': fee, **deepcopy(message)}

    def pay(self, actor, ident, amount, *, text=''):
        self._write()
        self._nation(actor)
        person = self._person(ident, actor)
        amount = positive_gold(amount)
        reason = text_field(text) if text else ''
        if self.call(GOLD, 'balance', actor) < amount:
            raise ValueError('本国国库金币不足')
        self.call(GOLD, 'consume', actor, amount)
        person['gold'] += amount
        person['funds'] = None
        self._history(person, 'paid', host=actor, amount=amount, text=reason)
        self._notice('payment', person, actor, f'{person["name"]} 获得本国国库支付的 {amount} 金。',
                     amount=amount, text=reason)
        return {'diplomat': ident, 'amount': amount, 'text': reason}

    def _spend(self, person, amount):
        if person['gold'] < amount:
            raise ValueError(f'个人资金不足，需 {amount} 金，现有 {person["gold"]} 金')
        person['gold'] -= amount

    def routes(self, host):
        centers = town_centers(self.call('native:buildings', 'snapshot'))
        if host not in centers:
            return {}
        x, y = centers[host]
        routes = {}
        for actor in self._alive():
            if actor == host or actor not in centers:
                continue
            tx, ty = centers[actor]
            distance = max(1, ceil(hypot(tx - x, ty - y)))
            routes[actor] = {'distance': distance, 'fee': 3 * distance, 'walk_turns': (distance + 1) // 2}
        return routes

    def quote(self, ident, target):
        person = self._person(ident)
        self._nation(target)
        routes = self.routes(person['host'])
        if target not in routes:
            raise ValueError('目的地须为异国，且两国均须有已落成的市政厅')
        route = routes[target]
        return {'from': person['host'], 'target': target, **route,
                'gold': person['gold'], 'can_walk': person['gold'] < route['fee']}

    def travel(self, ident, target, mode):
        self._write()
        p = self._person(ident)
        quote = self.quote(ident, target)
        if mode == 'walk':
            if not quote['can_walk']:
                raise ValueError('可负担车马费用，徒步用于资金不足时离境')
            arrival = self._period() + quote['walk_turns']
            p['journey'] = {'from': p['host'], 'target': target, 'departure': self._period(), 'arrival': arrival}
            p['host'] = p['funds'] = p['audience'] = None
            self._history(p, 'walk', source=quote['from'], target=target, arrival=arrival)
            return {**quote, 'fee': 0, 'arrival': arrival, 'ended': True}
        if mode != 'paid':
            raise ValueError('出行方式须为 paid（车马）或 walk（徒步）')
        if quote['can_walk']:
            raise ValueError(f'车马要 {quote["fee"]} 金、个人只有 {p["gold"]} 金。可用 mode=walk 徒步 {quote["walk_turns"]} 回合。')
        self._spend(p, quote['fee'])
        p['host'] = target
        p['funds'] = p['audience'] = None
        self._history(p, 'travel', source=quote['from'], host=target, amount=quote['fee'])
        self._notice('arrival', p, target, f'{p["name"]} 抵达本国，可使用 court 召见。', id=ident)
        return {**quote, 'gold': p['gold'], 'ended': True}

    def current_intelligence(self, ident):
        host = self._person(ident)['host']
        self._nation(host)
        return {'country': host, 'sampled': self._period(),
                **self.call('native:intelligence', 'spy_snapshot', host)}

    def write_letter(self, ident, target, text):
        self._write()
        person = self._person(ident)
        self._nation(target)
        text = text_field(text)
        fee = letter_fee(text)
        self._spend(person, fee)
        message = self.call('native:intelligence', 'receive_diplomat_letter', target, ident, person['name'], text)
        self._history(person, 'letter', target=target, amount=fee, text=text)
        return {'target': target, 'message': message, 'fee': fee, 'gold': person['gold']}

    def request_funds(self, ident, amount, text):
        self._write()
        person = self._person(ident)
        host = person['host']
        self._nation(host)
        data = {'amount': positive_gold(amount), 'text': text_field(text)}
        if person['funds'] is not None:
            raise ValueError('已有待答复的资金请求')
        person['funds'] = data
        self._history(person, 'request_funds', host=host, **data)
        self._notice('funds', person, host, f'{person["name"]} 请求资助 {amount} 金：{data["text"]}',
                     id=ident, **data)
        return deepcopy(data)

    def request_audience(self, ident, role, text):
        self._write()
        person = self._person(ident)
        host = person['host']
        self._nation(host)
        data = {'role': self._role(host, role), 'accepted': False, 'text': text_field(text)}
        if person['audience'] is not None:
            raise ValueError('已有待答复的请见或已受邀接见')
        person['audience'] = data
        self._history(person, 'request_audience', host=host, **data)
        self._notice('audience-request', person, host, f'{person["name"]} 请求接见：{data["text"]}',
                     id=ident, **data)
        return deepcopy(data)

    def donate(self, ident, amount, text=''):
        self._write()
        person = self._person(ident)
        host = person['host']
        self._nation(host)
        amount = positive_gold(amount)
        reason = text_field(text) if text else ''
        if person['gold'] < amount:
            raise ValueError(f'个人资金不足，需 {amount} 金，现有 {person["gold"]} 金')
        self.call(GOLD, 'credit', host, amount)
        person['gold'] -= amount
        self._history(person, 'donated', host=host, amount=amount, text=reason)
        self._notice('donation', person, host, f'{person["name"]} 向本国国库献金 {amount} 金。',
                     id=ident, amount=amount, text=reason)
        return {'host': host, 'gold': person['gold'], 'amount': amount}

    def propose_reform(self, ident, text):
        self._write()
        person = self._person(ident)
        host = person['host']
        self._nation(host)
        text = text_field(text)
        self._history(person, 'reform', host=host, text=text)
        self._notice('reform', person, host, f'{person["name"]} 献策：{text}', id=ident, text=text)
        return {'host': host, 'text': text}

    def visitors(self, host):
        return tuple(ident for ident, person in self.people.items() if person['host'] == host)

    def read(self, ident):
        return deepcopy({key: value for key, value in self._person(ident).items() if key != 'model_state'})

    def begin(self, ident, host):
        self._write()
        period = self._period()
        person = self._person(ident, host)
        if person['last_period'] >= period:
            return False
        person['last_period'] = period
        return True

    def take_audience(self, ident):
        self._write()
        person = self._person(ident)
        meeting = person['audience']
        if meeting and meeting['accepted']:
            person['audience'] = None
            return meeting
        return None

    def finish_audience(self, ident, role, turns, *, interrupted):
        self._write()
        person = self._person(ident)
        host = person['host']
        self._history(person, 'audience', host=host, role=role, turns=turns, interrupted=interrupted)
        reference = '接见中断' if interrupted else '接见结束'
        subject = next((row['text'] for row in reversed(turns) if row['speaker'] == 'diplomat'), '')
        title = f'{person["name"]} 的{reference}。'
        if subject:
            title += f' 对方最后陈述：{subject}'
        self._notice('audience-ended', person, host, title, id=ident, role=role,
                     interrupted=interrupted, turns=turns)

    def remember(self, ident, state):
        self._write()
        self._person(ident)['model_state'] = deepcopy(state)

    def to_save(self):
        return deepcopy({'people': self.people, 'roles': self.roles})

    def restore(self, data):
        self._write()
        if not isinstance(data, dict) or set(data) != {'people', 'roles'}:
            raise ValueError('Invalid diplomat save')
        people, roles = data['people'], data['roles']
        if not isinstance(people, dict) or not isinstance(roles, dict):
            raise ValueError('Invalid diplomat records')
        for ident, row in people.items():
            if not isinstance(ident, str) or not ident.startswith('diplomat:') or not isinstance(row, dict):
                raise ValueError('Invalid diplomat identity')
            if set(row) != {'host', 'name', 'gold', 'last_period', 'funds', 'audience', 'journey', 'history', 'inbox', 'model_state'}:
                raise ValueError('Invalid diplomat record')
            journey = row['journey']
            if journey is None:
                self.call('native:nation-inspection', 'get', row['host'])
            else:
                if (not isinstance(journey, dict) or set(journey) != {'from', 'target', 'departure', 'arrival'}
                        or any(row[key] is not None for key in ('host', 'funds', 'audience'))
                        or journey['from'] == journey['target']
                        or type(journey['departure']) is not int or type(journey['arrival']) is not int
                        or not 0 <= journey['departure'] < self._period() < journey['arrival']):
                    raise ValueError('Invalid diplomat journey')
                for key in ('from', 'target'):
                    self.call('native:nation-inspection', 'get', journey[key])
            text_field(row['name'], limit=40)
            if type(row['gold']) is not int or row['gold'] < 0 or type(row['last_period']) is not int:
                raise ValueError('Invalid diplomat gold or period')
            if not -1 <= row['last_period'] < self._period():
                raise ValueError('Invalid diplomat activity boundary')
            history = row['history']
            if not isinstance(history, list) or len(history) > HISTORY_LIMIT:
                raise ValueError('Invalid diplomat history')
            for record in history:
                if (not isinstance(record, dict) or not isinstance(record.get('action'), str)
                        or type(record.get('period')) is not int or not 0 <= record['period'] <= self._period()):
                    raise ValueError('Invalid diplomat history record')
                if 'text' in record and not isinstance(record['text'], str):
                    raise ValueError('Invalid diplomat history text')
                if 'turns' in record:
                    turns = record['turns']
                    if (not isinstance(turns, list) or len(turns) > AUDIENCE_LIMIT * 2
                            or any(not isinstance(turn, dict) or not isinstance(turn.get('text'), str) for turn in turns)):
                        raise ValueError('Invalid diplomat audience history')
            inbox = row['inbox']
            if not isinstance(inbox, list) or len(inbox) > HISTORY_LIMIT:
                raise ValueError('Invalid diplomat inbox')
            for message in inbox:
                if (not isinstance(message, dict) or message.get('kind') not in ('gift', 'letter')
                        or type(message.get('period')) is not int or not 0 <= message['period'] < self._period()
                        or not isinstance(message.get('text'), str) or not isinstance(message.get('sender'), str)):
                    raise ValueError('Invalid diplomat mail')
                keys = {'kind', 'period', 'from', 'sender', 'text'}
                if message['kind'] == 'gift':
                    keys.add('amount')
                    positive_gold(message.get('amount'))
                if set(message) != keys:
                    raise ValueError('Invalid diplomat mail fields')
                self.call('native:nation-inspection', 'get', message['from'])
            if row['funds'] is not None:
                funds = row['funds']
                if not isinstance(funds, dict) or set(funds) != {'amount', 'text'}:
                    raise ValueError('Invalid diplomat funding request')
                positive_gold(funds['amount'])
                text_field(funds['text'])
            if row['audience'] is not None:
                audience = row['audience']
                if (not isinstance(audience, dict) or set(audience) != {'role', 'text', 'accepted'}
                        or audience['role'] not in ROLES or type(audience['accepted']) is not bool):
                    raise ValueError('Invalid diplomat audience')
                text_field(audience['text'])
        for actor, values in roles.items():
            self.call('native:nation-inspection', 'get', actor)
            if not isinstance(values, list) or values not in ([], ['monarch'], ['minister', 'monarch']):
                raise ValueError('Invalid court delegation')
        self.people, self.roles = deepcopy(people), deepcopy(roles)


class DiplomatMod(GameMod):
    def mixins(self):
        return ()

    def initialize_world(self, world):
        world.diplomats = DiplomatOffice(lambda cap, method, *args, **kwargs:
            self.runtime.object_call(world, cap, method, *args, **kwargs))

    def objects(self, world):
        return {CAPABILITY: world.diplomats}

    def player_api(self, world):
        return world.diplomats

    def save_state(self, world):
        return world.diplomats.to_save()

    def load_state(self, world, state):
        world.diplomats.restore(state)


def tools(runtime):
    def court(world, actor, action: str, diplomat: str, role: str = '', amount: int = 0, text: str = ''):
        return runtime.player_api(world, CAPABILITY).court(actor, action, diplomat, role=role, amount=amount, text=text)

    def diplomat_status(world, actor):
        return wire(runtime.player_api(world, CAPABILITY).status(actor))

    return (
        Tool('court', court, owner=CAPABILITY, api=('court',),
             description='查 diplomat_status 取得纵横家 ID。gift 向任何纵横家赠送 amount 金，可附 text；letter 寄署名信，可邀请来本国，费用 5 金加每满十字 1 金。驻在本国的纵横家可用 invite 召见、accept 同意请见、decline 拒见、pay 支付资助、decline_funds 拒绝资助。接见在本国结束国事后进行，role 可选本国 monarch 或 minister。'),
        Tool('diplomat_status', diplomat_status, owner=CAPABILITY, api=('status',), read_only=True,
             fact=True, panel=True, description='查询可远程联系的纵横家，以及本国来访者的请见与资金请求。'),
    )
