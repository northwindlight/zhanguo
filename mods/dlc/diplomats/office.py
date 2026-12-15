"""Landless careers, their gold, and formal operations of the host court."""
from copy import deepcopy
from math import ceil, hypot

from engine.player import wire
from engine.runtime import GameMod, RuleSection, Tool
from mods.dlc import DIPLOMAT_COURT_DESCRIPTION
from engine.state import active_unit
from .config import ZHOU
from . import strategy
from .targets import resolve_reference

CAPABILITY = 'native:diplomats'
TOWN_HALL = 'native:town-hall'
GOLD = 'native:gold'
ROLES = ('monarch', 'minister')
ROLE_ALIASES = {'君主':'monarch', '首辅':'minister'}
AUDIENCE_LIMIT = 8
TEXT_LIMIT = 4000
HISTORY_LIMIT = 50
REPORT_FEE = 5
LETTER_BASE_FEE = 5
LETTER_CHARS_PER_GOLD = 10
SPY_FEE = 100
SPY_DELAY = 1
OBSERVER = 'observer'
OBSERVER_SENDER = '神秘人'
ACADEMIC_TITLES = ('不学无术', '初窥门径', '博览群书', '学贯百家', '学富五车')
TITLE_DECAY = 5
TRAVEL_REVISIT = 10
TRAVEL_TITLES = ('闭门塞听', '初涉四方', '见多识广', '周游列国', '博闻广见')
DEBUT_TURN = 10
COURT_OPENS = 20
COURT_CLOSED = f'第 0–{COURT_OPENS - 1} 回合禁止朝廷接见及纵横家致君主书信，第 {COURT_OPENS} 回合起开放。'


def court_open(period):
    return period >= COURT_OPENS


def diplomat_debut(period):
    return period >= DEBUT_TURN


def academic_title(person):
    return ACADEMIC_TITLES[person['academic']['level'] - 1]


def initial_title():
    return {'level': 1, 'next_decay': None, 'promoted_at': None}


def travel_title(person):
    return TRAVEL_TITLES[person['travel_rank']['level'] - 1]


def promote_title(standing, titles, period):
    if standing['promoted_at'] != period and standing['level'] < len(titles):
        standing['level'] += 1
        standing['promoted_at'] = period
        if standing['next_decay'] is None:
            standing['next_decay'] = period + TITLE_DECAY


def peer_meeting_terms(period):
    return (f'若接受，第 {period} 回合开始时双方直接进入密谈，占用届时各自的个人活动。'
            '邀请与答复当回合仍可正常活动。任何一方提前离开约定地点，密谈取消，双方都会收到说明。')


def text_field(text, *, limit=TEXT_LIMIT):
    if not isinstance(text, str) or not text.strip() or len(text.strip()) > limit:
        raise ValueError(f'正文须为 1–{limit} 字')
    return text.strip()


def positive_gold(amount):
    if type(amount) is not int or not 0 < amount <= 2**53 - 1:
        raise ValueError('金额须为正整数金币')
    return amount


def letter_fee(text='', *, length=None):
    if length is None:
        length = len(text_field(text))
    elif type(length) is not int or not 1 <= length <= TEXT_LIMIT:
        raise ValueError(f'正文长度须为 1–{TEXT_LIMIT} 字')
    return LETTER_BASE_FEE + length // LETTER_CHARS_PER_GOLD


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


def normalize_court_role(role):
    if not isinstance(role, str):
        return role
    text = role.strip().lower()
    return ROLE_ALIASES.get(text, text)


class DiplomatOffice:
    def __init__(self, call):
        self.call = call
        self.people = {}
        self.roles = {}
        self.invited_at = {}
        self.pending_letters = []
        self.peer_meetings = []
        self.investigations = []
        self.ranking = None
        self.library_enabled = False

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

    def initialize(self, configs, *, strategy_book=True):
        self._write()
        self.library_enabled = True
        if configs:
            self._nation(ZHOU)
        self.people = {cfg['id']: {'name': cfg['name'], 'host': ZHOU, 'gold': cfg['start_gold'],
                                  'last_period': -1, 'funds': None, 'audience': None,
                                  'journey': None, 'history': [], 'inbox': [], 'model_state': None,
                                  'academic': initial_title(),
                                  'travel_rank': {**initial_title(), 'arrivals': {ZHOU: self._period()}},
                                  'evidence': {'complete': True, 'income': [{
                                      'period': self._period(), 'source': ZHOU, 'kind': 'opening',
                                      'amount': cfg['start_gold']}], 'letters': []},
                                  'notices': []}
                       for cfg in configs}
        for ident, person in self.people.items():
            if strategy_book:
                person['strategy_book'] = None
            if self._period() >= DEBUT_TURN:
                self._arrival_notice(ident, person, ZHOU, '已在周王室')

    def has_library(self):
        return self.library_enabled

    def register_court(self, actor, roles):
        self._write()
        self.roles[actor] = list(roles)

    def advance_visitors(self, captors):
        self._write()
        period = self._period()
        alive = self._alive()
        # Mail due on a walker's arrival boundary is included in the arrival notice.
        self._deliver_letters(period, alive)
        for person in self.people.values():
            for key in ('academic', 'travel_rank'):
                standing = person[key]
                if standing['next_decay'] == period:
                    standing['level'] -= 1
                    standing['next_decay'] = period + TITLE_DECAY if standing['level'] > 1 else None
        if not alive:
            return
        if period == DEBUT_TURN:
            for ident, person in self.people.items():
                if person['host'] in alive:
                    person['travel_rank']['arrivals'][ZHOU] = period
                    for income in person['evidence']['income']:
                        if income.get('kind') == 'opening' and income.get('period') < period:
                            income['period'] = period
                    self._arrival_notice(ident, person, person['host'], '已在周王室')
        refuge = ZHOU if ZHOU in alive else alive[0]
        def successor(nation, default):
            seen = set()
            while nation not in alive:
                if nation in seen or nation not in captors:
                    return default
                seen.add(nation)
                nation = captors[nation]
            return nation

        for ident, person in self.people.items():
            journey = person['journey']
            if journey:
                redirects = journey.get('redirects', [])
                target = redirects[-1]['destination'] if redirects else journey['target']
                if target not in alive:
                    fallback = journey['from'] if journey['from'] in alive else refuge
                    destination = successor(target, fallback)
                    redirects.append({'source': target, 'destination': destination, 'captor': captors.get(target)})
                    journey['redirects'] = redirects
                    target = destination
                if period < journey['arrival']:
                    continue
                person['host'], person['journey'] = target, None
                self._history(person, 'walk_arrival', host=target)
                self._walk_notices(person, journey)
                self._record_travel(person, target, qualifies=target != journey['from'])
                self._arrival_notice(ident, person, target, '徒步抵达')
            elif person['host'] not in alive:
                previous = person['host']
                target = successor(previous, refuge)
                person['host'] = target
                self._record_travel(person, target, qualifies=False)
                person['funds'] = person['audience'] = None
                self._history(person, 'refuge', source=previous, host=target)
                self._notice('arrival', person, target, f'{person["name"]} 避难抵达。', id=ident)

    def _arrival_notice(self, ident, person, host, reason):
        availability = ('可使用 court 召见。' if court_open(self._period())
                        else f'第 {COURT_OPENS} 回合起可召见。')
        self._notice('arrival', person, host, f'{person["name"]} {reason}，{availability}', id=ident)

    def _walk_notices(self, person, journey):
        period = self._period()
        def name(actor):
            return self.call('native:nation-inspection', 'get', actor).name

        for route in journey.get('redirects', ()):
            text = f'你原准备前往的{name(route["source"])}已灭国。'
            if route['captor'] is not None:
                text += f'{name(route["captor"])}占领了该国最后一座市政厅。'
            text += f'你的徒步行程改往{name(route["destination"])}。'
            person['notices'].append({'kind': 'destination_extinct', 'period': period, **route, 'text': text})
        waiting = journey.get('letters_waiting', 0)
        if waiting:
            person['notices'].append({'kind': 'travel_mail', 'period': period, 'count': waiting,
                                      'text': f'你在徒步途中收到 {waiting} 封来信，可在个人信箱查阅。'})

    def _country_names(self):
        return {actor: self.call('native:nation-inspection', 'get', actor).name for actor in self._alive()}

    def _visible_people(self):
        return self.people if diplomat_debut(self._period()) else {}

    def resolve_diplomat(self, value):
        if not diplomat_debut(self._period()):
            raise ValueError(f'纵横家第 {DEBUT_TURN} 回合起登场')
        return resolve_reference(value, {ident: person['name'] for ident, person in self.people.items()},
                                 kind='纵横家', query='diplomat_status 的 contacts')

    def resolve_contact(self, value):
        contacts = {**self._country_names(), **{ident: person['name'] for ident, person in self._visible_people().items()}}
        return resolve_reference(value, contacts, kind='目标',
                                 query='foreign（国家）或 diplomat_status 的 contacts（纵横家）')

    def _person(self, ident, host=None):
        if not diplomat_debut(self._period()):
            raise ValueError(f'纵横家第 {DEBUT_TURN} 回合起登场')
        if not isinstance(ident, str) or ident not in self.people:
            raise ValueError('请选择有效的纵横家 ID')
        person = self.people[ident]
        if host is not None and host != person['host']:
            raise ValueError(f'该纵横家目前不在本国。{person["name"]}（{ident}）未列在本国访客中，'
                             '请查 diplomat_status 的 visitors 确认当前驻留。')
        return person

    def _notice(self, category, person, host, message, **details):
        return self.call('native:intelligence', 'emit', f'diplomat-{category}', message,
                  parties=(host,), details={'diplomat': person['name'], **details})

    def _history(self, person, action, **data):
        person['history'].append({'period': self._period(), 'action': action, **deepcopy(data)})
        del person['history'][:-HISTORY_LIMIT]

    def _role(self, host, role):
        role = normalize_court_role(role)
        roles = self.roles.get(host, ())
        if not role and roles:
            return roles[0]
        if role not in roles:
            raise ValueError('该国没有所选的接见角色')
        return role

    def status(self, actor):
        visible = self.people if diplomat_debut(self._period()) else {}
        return {'visitors': [{'id': ident, 'name': p['name'], 'audience': deepcopy(p['audience']),
                              'funds': deepcopy(p['funds']), 'academic_title': academic_title(p),
                              'travel_title': travel_title(p)}
                             for ident, p in visible.items() if p['host'] == actor],
                'contacts': [{'id': ident, 'name': person['name']} for ident, person in visible.items()],
                'roles': list(self.roles.get(actor, ())),
                'court_opens': COURT_OPENS,
                'invitations_remaining': int(court_open(self._period()) and self.invited_at.get(actor) != self._period()),
                'investigations': [{key: deepcopy(value) for key, value in row.items()
                                   if key != 'evidence' or row['ready'] <= self._period()}
                                  for row in self.investigations if row['investigator'] == actor],
                'ranking': None if self.ranking is None else [
                    {**row, 'ratings': [
                        vote if vote['country'] == actor else {key: value for key, value in vote.items() if key != 'reason'}
                        for vote in row['ratings']]} for row in deepcopy(self.ranking)]}

    def court(self, actor, action, diplomat, *, role='', amount=0, text=''):
        self._write()
        diplomat = self.resolve_diplomat(diplomat)
        person = self.people[diplomat]
        name = {'diplomat_name': person['name']}
        if action in ('invite', 'accept'):
            self._require_open_court()
            name.update(academic_title=academic_title(person), travel_title=travel_title(person))
        if action in ('gift', 'letter'):
            return {**self.send_from_court(actor, diplomat, action, amount, text), **name}
        if action == 'spy':
            return {**self.investigate(actor, diplomat), **name}
        self._nation(actor)
        person = self._person(diplomat, actor)
        if action == 'invite':
            period = self._period()
            if self.invited_at.get(actor) == period:
                raise ValueError('本国本回合已主动召见过一名纵横家，君主与首辅共用此额度。')
            existing = person['audience']
            if existing and existing['kind'] == 'request' and not existing['accepted']:
                handler = '首辅' if 'minister' in self.roles[actor] else '朝廷'
                raise ValueError(f'{person["name"]}已请求接见。请由{handler}用 court(action=accept) 同意'
                                 '或用 court(action=decline) 拒绝。')
            if existing:
                raise ValueError(f'{person["name"]}已有接见安排，请查 diplomat_status 的 visitors。')
            if person['last_period'] >= period:
                raise ValueError('该纵横家本回合已活动')
            data = {'role': self._role(actor, role), 'accepted': False, 'kind': 'invitation',
                    'text': text_field(text or '朝廷邀请你面谈。')}
            person['audience'] = data
            self.invited_at[actor] = period
        elif action in ('accept', 'decline'):
            existing = person['audience']
            if not existing or existing['kind'] != 'request' or existing['accepted']:
                raise ValueError('该纵横家没有待答复的请见请求')
            if normalize_court_role(role) not in ('', None, existing['role']):
                raise ValueError('请见对象以纵横家申请为准')
            if action == 'accept':
                if person['last_period'] >= self._period():
                    raise ValueError('该纵横家本回合已活动')
                existing['accepted'] = True
                data = deepcopy(existing)
            else:
                data = {'text': text_field(text or '本次请见未获同意。')}
                person['audience'] = None
        elif action == 'pay':
            if person['funds'] is None:
                raise ValueError(f'{person["name"]}没有待支付的请款。如要额外给钱，请用赠金。')
            if positive_gold(amount) > person['funds']['amount']:
                raise ValueError(f'{person["name"]}的请款只剩 {person["funds"]["amount"]} 金待付。请按实际余额支付。')
            return {**self.pay(actor, diplomat, amount, text=text), **name}
        elif action == 'decline_funds':
            if person['funds'] is None:
                raise ValueError('该纵横家没有待答复的资金请求')
            data = {'text': text_field(text or '本次资助请求未获同意。')}
            person['funds'] = None
        else:
            raise ValueError('朝廷动作须为 gift、letter、invite、accept、decline、pay、decline_funds 或 spy')
        self._history(person, action, host=actor, **data)
        return {'diplomat': diplomat, **name, **data}

    def meeting_status(self, ident):
        person = self._person(ident)
        host = person['host']
        available = [{'id': other, 'name': peer['name']} for other, peer in self.people.items()
                     if other != ident and host is not None and peer['host'] == host]
        meeting = next((row for row in self.peer_meetings if ident in row['participants']), None)
        return {'nearby': available,
                'appointment': deepcopy(meeting) if meeting and meeting['accepted'] else None}

    def propose_meeting(self, ident, target, text):
        self._write()
        person = self._person(ident)
        target = self.resolve_diplomat(target)
        if target == ident:
            raise ValueError('不能邀请自己密谈。')
        host = person['host']
        if host is None or self.people[target]['host'] != host:
            raise ValueError('只能邀请同处一国的纵横家。徒步途中不能预约密谈。')
        participants = [ident, target]
        if any(peer in row['participants'] for row in self.peer_meetings for peer in participants):
            raise ValueError('你或对方已有正在答复或已约好的同行密谈。')
        meeting = {'participants': participants, 'host': host, 'period': self._period() + 1,
                   'text': text_field(text), 'departed': [], 'accepted': False}
        self.peer_meetings.append(meeting)
        return deepcopy(meeting)

    def answer_meeting(self, participants, consent):
        self._write()
        meeting = next(row for row in self.peer_meetings if row['participants'] == participants)
        source, target = participants
        if consent:
            meeting['accepted'] = True
            message = (f'{self.people[target]["name"]}已接受{self.people[source]["name"]}的密谈邀请。'
                       + peer_meeting_terms(meeting['period']))
        else:
            self.peer_meetings.remove(meeting)
            outcome = '拒绝了' if consent is False else '未明确答复，自动拒绝了'
            message = f'{self.people[target]["name"]}{outcome}{self.people[source]["name"]}的密谈邀请。'
        self._meeting_notice(meeting, 'peer_meeting_reply', message)
        return {**deepcopy(meeting), 'message': message}

    def _meeting_notice(self, meeting, kind, message):
        for ident in meeting['participants']:
            notices = self.people[ident]['notices']
            notices.append({'kind': kind, 'period': self._period(), 'text': message})
            self._history(self.people[ident], kind, host=meeting['host'], text=message)

    def _mark_departure(self, ident):
        for row in self.peer_meetings:
            if ident in row['participants'] and ident not in row['departed']:
                row['departed'].append(ident)

    def take_peer_meetings(self):
        self._write()
        period = self._period()
        meetings = [row for row in self.peer_meetings if row['period'] <= period]
        self.peer_meetings = [row for row in self.peer_meetings if row['period'] > period]
        ready = []
        for meeting in meetings:
            if not meeting['accepted']:
                continue
            host = meeting['host']
            participants = meeting['participants']
            departed = [ident for ident in participants
                        if ident in meeting['departed'] or self.people[ident]['host'] != host]
            if departed:
                names = '、'.join(self.people[ident]['name'] for ident in departed)
                self._meeting_notice(meeting, 'peer_meeting_cancelled',
                                     f'第 {period} 回合同行密谈取消。{names}提前离开了约定地点，未能赴约。')
            elif host not in self._alive():
                self._meeting_notice(meeting, 'peer_meeting_cancelled',
                                     f'第 {period} 回合同行密谈取消。约定地点已经不复存在，双方均未主动离开。')
            else:
                for ident in participants:
                    self.begin(ident, host)
                ready.append(meeting)
        return ready

    def finish_peer_meeting(self, meeting, turns, *, interrupted):
        self._write()
        for ident in meeting['participants']:
            peer = next(other for other in meeting['participants'] if other != ident)
            self._history(self.people[ident], 'peer_meeting', host=meeting['host'], target=peer,
                          turns=turns, interrupted=interrupted)

    def correspondents(self, ident):
        self._person(ident)
        return {
            'nations': [{'id': actor, 'name': self._nation(actor).name} for actor in self._alive()],
            'diplomats': [{'id': actor, 'name': person['name']} for actor, person in self.people.items()
                          if actor != ident],
        }

    @staticmethod
    def _receive_mail(person, message):
        journey = person['journey']
        if message['kind'] == 'letter':
            message = {**message, 'unread': True}
            if journey is not None:
                journey['letters_waiting'] = journey.get('letters_waiting', 0) + 1
        person['inbox'].append(message)
        del person['inbox'][:-HISTORY_LIMIT]

    def _queue_letter(self, target, message):
        self.pending_letters.append({'target': target, 'message': message})
        return message['period'] if message['from'] in self.roles else message['period'] + 1

    def deliver_court_letters(self):
        self._write()
        self._deliver_letters(self._period(), self._alive(), court_dispatch=True)

    def _deliver_letters(self, period, alive, *, court_dispatch=False):
        pending = []
        for entry in self.pending_letters:
            target, message = entry['target'], entry['message']
            source, text = message['from'], message['text']
            due_from_court = court_dispatch and message['period'] == period and source in self.roles
            if message['period'] >= period and not due_from_court:
                pending.append(entry)
                continue
            if target in self.people:
                person = self.people[target]
                self._receive_mail(person, message)
                if source != OBSERVER:
                    self._record_letter(person, source, 'received', text)
            elif target in alive:
                self.call('native:intelligence', 'receive_diplomat_letter', target, source, message['sender'], text)
        self.pending_letters = pending

    def send_from_observer(self, ident, text):
        self._write()
        self._person(ident)
        return self._queue_letter(ident, {
            'period': self._period(), 'from': OBSERVER, 'sender': OBSERVER_SENDER,
            'kind': 'letter', 'text': text_field(text),
        })

    def grant_from_observer(self, ident, amount):
        self._write()
        person = self._person(ident)
        message = {'period': self._period(), 'from': OBSERVER, 'sender': OBSERVER_SENDER,
                   'kind': 'gift', 'text': '观战方赠金', 'amount': positive_gold(amount)}
        self._receive_gift(person, message)
        return {'diplomat': ident, 'amount': amount, 'gold': person['gold']}

    def _record_letter(self, person, correspondent, direction, text):
        peer = self.people.get(correspondent)
        identity = ({'diplomat': correspondent, 'name': peer['name']} if peer is not None
                    else {'nation': correspondent})
        person['evidence']['letters'].append({
            'period': self._period(), **identity, 'direction': direction, 'text': text,
        })

    def court_letter_quote(self, actor, target, text='', *, length=None):
        self._nation(actor)
        ident = self.resolve_diplomat(target)
        if length is None:
            length = len(text_field(text))
        fee = letter_fee(length=length)
        cash = self.call(GOLD, 'balance', actor)
        return {'target': ident, 'name': self.people[ident]['name'], 'length': length, 'fee': fee,
                'currency': GOLD, 'cash': cash, 'can_send': cash >= fee,
                'arrival': self._period(), 'send_with': 'court(action=letter)'}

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
        result = {'diplomat': ident, 'fee': fee, **deepcopy(message)}
        if action == 'gift':
            self._receive_gift(person, message)
            result.update(self._credit_funding_request(actor, person, message['amount']))
        else:
            result['arrival'] = self._queue_letter(ident, message)
        return result

    def _receive_gift(self, person, message):
        person['gold'] += message['amount']
        person['evidence']['income'].append({'period': message['period'], 'source': message['from'],
                                             'kind': 'gift', 'amount': message['amount']})
        self._receive_mail(person, message)

    @staticmethod
    def _credit_funding_request(actor, person, amount):
        request = person['funds']
        if actor != person['host'] or request is None:
            return {}
        remaining = max(0, request['amount'] - amount)
        person['funds'] = {**request, 'amount': remaining} if remaining else None
        return {'funding_remaining': remaining}

    def pay(self, actor, ident, amount, *, text='', audience=False):
        self._write()
        self._nation(actor)
        person = self._person(ident, actor)
        amount = positive_gold(amount)
        reason = text_field(text) if text else ''
        if self.call(GOLD, 'balance', actor) < amount:
            raise ValueError('本国国库金币不足')
        self.call(GOLD, 'consume', actor, amount)
        person['gold'] += amount
        person['evidence']['income'].append({'period': self._period(), 'source': actor,
                                             'kind': 'payment', 'amount': amount})
        funding = self._credit_funding_request(actor, person, amount)
        self._history(person, 'paid', host=actor, amount=amount, text=reason)
        event = self._notice('payment', person, actor,
                             f'{person["name"]} 获得本国国库支付的 {amount} 金。', amount=amount, text=reason)
        result = {'diplomat': ident, 'amount': amount, 'text': reason, 'event_id': event.id, **funding}
        if audience:
            result['event'] = event
        return result

    def investigate(self, actor, ident):
        self._write()
        nation = self._nation(actor)
        person = self._person(ident, actor)
        period = self._period()
        if self.call(GOLD, 'balance', actor) < SPY_FEE:
            raise ValueError('本国国库金币不足，调查需 100 金')
        evidence = deepcopy(person['evidence'])
        self.call(GOLD, 'consume', actor, SPY_FEE)
        record = {'id': len(self.investigations) + 1, 'investigator': actor,
                  'diplomat': ident, 'sampled': period, 'ready': period + SPY_DELAY, 'evidence': evidence}
        self.investigations.append(record)
        person['notices'].append({'kind': 'spy', 'period': period, 'investigator': actor,
                                  'text': f'{nation.name} 已开始调查你的资金来源和历史书信，可照常行动。'})
        return {key: value for key, value in record.items() if key != 'evidence'} | {'fee': SPY_FEE}

    def _spend(self, person, amount):
        if person['gold'] < amount:
            raise ValueError(f'个人资金不足，需 {amount} 金，现有 {person["gold"]} 金')
        person['gold'] -= amount

    def buy_report(self, ident, target, turn=None):
        self._write()
        person = self._person(ident)
        if person['journey'] is not None:
            raise ValueError('徒步途中无法购买报表')
        target = resolve_reference(target, self._country_names(), kind='国家', query='query(panel=contacts)')
        reports = self.call('native:economy', 'reports', target)
        if turn is not None:
            if type(turn) is not int or turn < 0:
                raise ValueError('turn 须为报表结束回合的非负整数')
            reports = tuple(report for report in reports if report.end == turn)
        if not reports:
            raise ValueError('该国没有符合条件的已发布经济报表，可省略 turn 查询是否有最新一期')
        report = reports[-1]
        purchased = person.get('reports', [])
        if any(row['target'] == target and row['turn'] == report.end for row in purchased):
            raise ValueError(f'你已购买该国第 {report.end} 回合结束的报表，请用 query(panel=reports) 重读')
        period = self._period()
        data = wire(report)
        self._spend(person, REPORT_FEE)
        person['reports'] = [*purchased, {'target': target, 'turn': report.end, 'period': period}]
        self._history(person, 'buy_report', target=target, turn=report.end, fee=REPORT_FEE)
        return {'fee': REPORT_FEE, 'gold': person['gold'], 'period': period, 'report': data}

    def purchased_reports(self, ident, target=None, turn=None):
        purchased = self._person(ident).get('reports', [])
        if target is None and turn is None:
            return deepcopy(purchased)
        if target is None or turn is not None and (type(turn) is not int or turn < 0):
            raise ValueError('重读报表需提供 arguments.target，可另填结束回合 arguments.turn')
        names = {row['target']: self.call('native:nation-inspection', 'get', row['target']).name
                 for row in purchased}
        target = resolve_reference(target, names, kind='已购报表的国家', query='query(panel=reports)')
        matches = [row['turn'] for row in purchased
                   if row['target'] == target and (turn is None or row['turn'] == turn)]
        if not matches:
            raise ValueError('你没有购买该国这一期经济报表')
        return wire(next(report for report in self.call('native:economy', 'reports', target)
                         if report.end == max(matches)))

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
        target = resolve_reference(target, self._country_names(), kind='国家', query='contacts')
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
        target = quote['target']
        if mode == 'walk':
            if not quote['can_walk']:
                raise ValueError('可负担车马费用，徒步用于资金不足时离境')
            arrival = self._period() + quote['walk_turns']
            p['journey'] = {'from': p['host'], 'target': target,
                            'departure': self._period(), 'arrival': arrival, 'letters_waiting': 0}
            p['host'] = p['funds'] = p['audience'] = None
            self._mark_departure(ident)
            self._history(p, 'walk', source=quote['from'], target=target, arrival=arrival)
            return {**quote, 'fee': 0, 'arrival': arrival, 'ended': True}
        if mode != 'paid':
            raise ValueError('出行方式须为 paid（车马）或 walk（徒步）')
        if quote['can_walk']:
            raise ValueError(f'车马要 {quote["fee"]} 金、个人只有 {p["gold"]} 金。可用 mode=walk 徒步 {quote["walk_turns"]} 回合。')
        self._spend(p, quote['fee'])
        p['host'] = target
        p['funds'] = p['audience'] = None
        self._mark_departure(ident)
        self._record_travel(p, target)
        self._history(p, 'travel', source=quote['from'], host=target, amount=quote['fee'])
        self._arrival_notice(ident, p, target, '抵达本国')
        return {**quote, 'gold': p['gold'], 'travel_title': travel_title(p), 'ended': True}

    def write_letter(self, ident, target, text):
        self._write()
        person = self._person(ident)
        target = self.resolve_contact(target)
        if target == ident:
            raise ValueError('不能给自己寄信')
        if target not in self.people:
            self._require_open_court()
            self._nation(target)
        text = text_field(text)
        fee = letter_fee(text)
        self._spend(person, fee)
        message = {'period': self._period(), 'from': ident, 'sender': person['name'],
                   'kind': 'letter', 'text': text}
        arrival = self._queue_letter(target, message)
        self._record_letter(person, target, 'sent', text)
        self._history(person, 'letter', target=target, amount=fee, text=text)
        return {'target': target, 'message': deepcopy(message), 'fee': fee,
                'gold': person['gold'], 'arrival': arrival}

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

    def _require_open_court(self):
        if not court_open(self._period()):
            raise ValueError(COURT_CLOSED)

    def request_audience(self, ident, role, text):
        self._write()
        self._require_open_court()
        person = self._person(ident)
        host = person['host']
        self._nation(host)
        data = {'role': self._role(host, role), 'accepted': False, 'kind': 'request', 'text': text_field(text)}
        if person['audience'] is not None:
            raise ValueError('已有待答复的请见或已受邀接见')
        person['audience'] = data
        self._history(person, 'request_audience', host=host, **data)
        title, travel = academic_title(person), travel_title(person)
        self._notice('audience-request', person, host, f'{person["name"]}（{title} · {travel}）请求接见：{data["text"]}',
                     id=ident, academic_title=title, travel_title=travel, **data)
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

    def activities(self):
        if not diplomat_debut(self._period()):
            return ()
        alive = self._alive()
        return tuple((ident, person['host']) for ident, person in self.people.items()
                     if person['journey'] is not None or person['host'] in alive)

    def strategy_status(self, ident):
        person = self._person(ident)
        if 'strategy_book' not in person:
            return None
        book = person['strategy_book']
        period = self._period()
        due_period = book['period'] + strategy.INTERVAL if book is not None else period
        return {'book': deepcopy(book), 'review_due': period >= due_period, 'next_review': due_period}

    def write_strategy(self, ident, answers):
        self._write()
        person = self._person(ident)
        if 'strategy_book' not in person:
            raise ValueError('本局未启用纵横战略书。')
        person['strategy_book'] = {'period': self._period(), **strategy.normalize(answers)}
        return self.strategy_status(ident)

    def academic_status(self, ident):
        person = self._person(ident)
        return {**person['academic'], 'title': academic_title(person)}

    def record_reading(self, ident, book, size, edition, start, end):
        self._write()
        person = self._person(ident)
        if start >= end:
            return
        reading = person.setdefault('reading', {})
        previous = reading.get(book)
        read = previous['ranges'] if previous and (previous['size'], previous['edition']) == (size, edition) else []
        ranges = []
        for left, right in sorted([*read, [start, end]]):
            if ranges and left <= ranges[-1][1]:
                ranges[-1][1] = max(right, ranges[-1][1])
            else:
                ranges.append([left, right])
        if ranges == [[0, size]]:
            reading.pop(book, None)
            promote_title(person['academic'], ACADEMIC_TITLES, self._period())
        else:
            reading[book] = {'size': size, 'edition': edition, 'ranges': ranges}
        if not reading:
            del person['reading']

    def travel_status(self, ident):
        person = self._person(ident)
        return {**deepcopy(person['travel_rank']), 'title': travel_title(person)}

    def _record_travel(self, person, target, *, qualifies=True):
        standing = person['travel_rank']
        period = self._period()
        previous = standing['arrivals'].get(target)
        standing['arrivals'][target] = period
        if qualifies and (previous is None or period - previous >= TRAVEL_REVISIT):
            promote_title(standing, TRAVEL_TITLES, period)

    def read(self, ident):
        return deepcopy({key: value for key, value in self._person(ident).items() if key != 'model_state'})

    def open_inbox(self, ident, *, since=0):
        self._write()
        inbox = [message for message in self._person(ident)['inbox'] if message['period'] >= since]
        for message in inbox:
            message.pop('unread', None)
        return deepcopy(inbox)

    def begin(self, ident, host):
        self._write()
        period = self._period()
        person = self._person(ident, host)
        if person['host'] != host or person['last_period'] >= period:
            return False
        person['last_period'] = period
        return True

    def pending_minister(self, host):
        if not court_open(self._period()):
            return []
        return [{'id': ident, 'name': p['name'], 'academic_title': academic_title(p)}
                for ident, p in self.people.items()
                if p['host'] == host and p['audience'] and p['audience']['kind'] == 'request'
                and p['audience']['role'] == 'minister' and not p['audience']['accepted']]

    def reopen_audience(self, ident, host):
        self._write()
        meeting = self._person(ident, host)['audience']
        if meeting and meeting['kind'] == 'request':
            meeting['accepted'] = False

    def take_audience(self, ident, host, *, consent=True):
        self._write()
        self._require_open_court()
        person = self._person(ident, host)
        meeting = person['audience']
        if not meeting or (meeting['kind'] == 'request' and not meeting['accepted']):
            return None
        person['audience'] = None
        if not consent:
            action = 'auto_decline_invitation' if consent is None else 'decline_invitation'
            self._history(person, action, host=host, role=meeting['role'])
            return None
        if self.begin(ident, host):
            return meeting
        return None

    def publish_ranking(self, ranking):
        self._write()
        if self.ranking is None:
            self.ranking = deepcopy(ranking)

    def finish_audience(self, ident, role, turns, *, interrupted):
        self._write()
        person = self._person(ident)
        host = person['host']
        self._history(person, 'audience', host=host, role=role, turns=turns, interrupted=interrupted)
        reference = '接见中断' if interrupted else '接见结束'
        self._notice('audience-ended', person, host, f'{person["name"]} 的{reference}。',
                     id=ident, role=role, interrupted=interrupted)

    def remember(self, ident, state):
        self._write()
        self._person(ident)['model_state'] = deepcopy(state)

    def to_save(self):
        data = {'people': self.people, 'roles': self.roles,
                'investigations': self.investigations, 'ranking': self.ranking}
        if self.library_enabled:
            data['library_enabled'] = True
        if self.invited_at:
            data['invited_at'] = self.invited_at
        if self.pending_letters:
            data['pending_letters'] = self.pending_letters
        if self.peer_meetings:
            data['peer_meetings'] = self.peer_meetings
        return deepcopy(data)

    def restore(self, data):
        self._write()
        complete = {'people', 'roles', 'investigations', 'ranking'}
        if not isinstance(data, dict) or (data.keys() != {'people', 'roles'} and not
                complete <= data.keys() <= complete | {'library_enabled', 'invited_at', 'pending_peer_letters', 'pending_letters', 'peer_meetings'}):
            raise ValueError('Invalid diplomat save')
        if 'library_enabled' in data and data['library_enabled'] is not True:
            raise ValueError('Invalid diplomat library setting')
        data = deepcopy(data)
        legacy = 'investigations' not in data
        people, roles = data['people'], data['roles']
        investigations, ranking = data.get('investigations', []), data.get('ranking')
        invited_at = data.get('invited_at', {})
        if not isinstance(investigations, list) or ranking is not None and not isinstance(ranking, list):
            raise ValueError('Invalid diplomat investigations or ranking')
        if not isinstance(people, dict) or not isinstance(roles, dict):
            raise ValueError('Invalid diplomat records')
        if not isinstance(invited_at, dict) or any(
                actor not in roles or type(period) is not int or not 0 <= period <= self._period()
                for actor, period in invited_at.items()):
            raise ValueError('Invalid diplomat invitation periods')
        for ident, row in people.items():
            if not isinstance(ident, str) or not ident.startswith('diplomat:') or not isinstance(row, dict):
                raise ValueError('Invalid diplomat identity')
            fields = {'host', 'name', 'gold', 'last_period', 'funds', 'audience', 'journey', 'history', 'inbox', 'model_state'}
            required = fields if legacy else fields | {'evidence', 'notices'}
            if not required <= row.keys() <= required | {'reports', 'academic', 'strategy_book', 'travel_rank', 'reading'}:
                raise ValueError('Invalid diplomat record')
            self._validate_reports(row.get('reports', []))
            self._validate_reading(row.get('reading', {}))
            if row.get('strategy_book') is not None:
                strategy.validate(row['strategy_book'], self._period())
            period = self._period()
            self._validate_title(row.setdefault('academic', initial_title()), ACADEMIC_TITLES, period)
            journey = row['journey']
            if journey is None:
                self.call('native:nation-inspection', 'get', row['host'])
            else:
                fields = {'from', 'target', 'departure', 'arrival'}
                # With no country to receive a visitor, settlement leaves
                # the journey in progress with its original arrival date.
                if (not isinstance(journey, dict) or fields - journey.keys()
                        or journey.keys() - fields - {'letters_waiting', 'redirects'}
                        or any(row[key] is not None for key in ('host', 'funds', 'audience'))
                        or journey['from'] == journey['target']
                        or type(journey['departure']) is not int or type(journey['arrival']) is not int
                        or not 0 <= journey['departure'] < min(period, journey['arrival'])
                        or (journey['arrival'] <= period and self._alive())):
                    raise ValueError('Invalid diplomat journey')
                for key in ('from', 'target'):
                    self.call('native:nation-inspection', 'get', journey[key])
                self._validate_redirects(journey)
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
                    if record['action'] == 'peer_meeting':
                        peer = record.get('target')
                        if (not isinstance(peer, str) or peer == ident or peer not in people
                                or any(turn.get('speaker') not in (ident, peer) for turn in turns)):
                            raise ValueError('Invalid diplomat peer dialogue')
            if 'travel_rank' not in row:
                arrivals = {ZHOU: 0}
                for record in history:
                    target = record.get('host')
                    if record['action'] in ('travel', 'walk_arrival', 'refuge') and isinstance(target, str):
                        arrivals[target] = max(arrivals.get(target, 0), record['period'])
                row['travel_rank'] = {**initial_title(), 'arrivals': arrivals}
            rank = row['travel_rank']
            if not isinstance(rank, dict) or 'arrivals' not in rank:
                raise ValueError('Invalid diplomat travel standing')
            self._validate_title({key: value for key, value in rank.items() if key != 'arrivals'}, TRAVEL_TITLES, period)
            arrivals = rank['arrivals']
            if (not isinstance(arrivals, dict) or ZHOU not in arrivals
                    or any(not isinstance(target, str) or type(when) is not int or not 0 <= when <= period
                           for target, when in arrivals.items())):
                raise ValueError('Invalid diplomat travel arrivals')
            for target in arrivals:
                self.call('native:nation-inspection', 'get', target)
            inbox = row['inbox']
            if not isinstance(inbox, list) or len(inbox) > HISTORY_LIMIT:
                raise ValueError('Invalid diplomat inbox')
            for message in inbox:
                if (not isinstance(message, dict) or message.get('kind') not in ('gift', 'letter')
                        or type(message.get('period')) is not int or not 0 <= message['period'] <= self._period()
                        or not isinstance(message.get('text'), str) or not isinstance(message.get('sender'), str)):
                    raise ValueError('Invalid diplomat mail')
                keys = {'kind', 'period', 'from', 'sender', 'text'}
                if message['kind'] == 'gift':
                    keys.add('amount')
                    positive_gold(message.get('amount'))
                elif 'unread' in message:
                    if message['unread'] is not True:
                        raise ValueError('Invalid diplomat unread mark')
                    keys.add('unread')
                if set(message) != keys:
                    raise ValueError('Invalid diplomat mail fields')
                sender = message['from']
                if not isinstance(sender, str):
                    raise ValueError('Invalid diplomat mail sender')
                if message['period'] == self._period() and (sender != OBSERVER or message['kind'] != 'gift'):
                    raise ValueError('Invalid diplomat mail period')
                if sender == OBSERVER:
                    if message['sender'] != OBSERVER_SENDER:
                        raise ValueError('Invalid observer diplomat mail')
                elif sender in people:
                    if sender == ident or message['kind'] != 'letter':
                        raise ValueError('Invalid peer diplomat mail')
                else:
                    self.call('native:nation-inspection', 'get', sender)
            if journey is not None and 'letters_waiting' not in journey:
                journey['letters_waiting'] = sum(
                    m['kind'] == 'letter' and m['period'] >= journey['departure'] for m in inbox)
            if row['funds'] is not None:
                funds = row['funds']
                if not isinstance(funds, dict) or set(funds) != {'amount', 'text'}:
                    raise ValueError('Invalid diplomat funding request')
                positive_gold(funds['amount'])
                text_field(funds['text'])
            if row['audience'] is not None:
                audience = row['audience']
                keys = {'role', 'text', 'accepted'}
                if (not isinstance(audience, dict) or set(audience) != (keys if legacy else keys | {'kind'})
                        or audience['role'] not in ROLES or type(audience['accepted']) is not bool):
                    raise ValueError('Invalid diplomat audience')
                text_field(audience['text'])
                if legacy:
                    if audience['accepted']:
                        row['audience'] = None
                    else:
                        audience['kind'] = 'request'
                if row['audience'] is not None and audience['kind'] not in ('invitation', 'request'):
                    raise ValueError('Invalid diplomat audience kind')
            if legacy:
                row['notices'] = []
                row['evidence'] = self._legacy_evidence(row)
            evidence = row['evidence']
            if (not isinstance(row['notices'], list) or not isinstance(evidence, dict)
                    or set(evidence) != {'complete', 'income', 'letters'} or type(evidence['complete']) is not bool
                    or any(not isinstance(evidence[key], list) for key in ('income', 'letters'))):
                raise ValueError('Invalid diplomat evidence')
        if 'pending_letters' in data and 'pending_peer_letters' in data:
            raise ValueError('Duplicate pending diplomat letter queue')
        pending_letters = self._validate_pending_letters(
            data.get('pending_letters', data.get('pending_peer_letters', [])), people, roles)
        for actor, values in roles.items():
            self.call('native:nation-inspection', 'get', actor)
            if not isinstance(values, list) or values not in ([], ['monarch'], ['minister', 'monarch']):
                raise ValueError('Invalid court delegation')
        self.peer_meetings = self._validate_peer_meetings(data.get('peer_meetings', []), people, roles)
        self.people, self.roles = people, roles
        self.invited_at = invited_at
        self.pending_letters = pending_letters
        self.investigations, self.ranking = investigations, ranking
        self.library_enabled = data.get('library_enabled', False)

    @staticmethod
    def _validate_reading(reading):
        if not isinstance(reading, dict):
            raise ValueError('Invalid diplomat reading')
        for book, progress in reading.items():
            if (not isinstance(book, str) or not book.startswith('book:') or not isinstance(progress, dict)
                    or set(progress) != {'size', 'edition', 'ranges'}
                    or type(progress['edition']) is not int or progress['edition'] < 0
                    or type(progress['size']) is not int or progress['size'] < 1
                    or not isinstance(progress['ranges'], list) or not progress['ranges']):
                raise ValueError('Invalid diplomat reading progress')
            previous = -1
            for pair in progress['ranges']:
                if (not isinstance(pair, list) or len(pair) != 2 or any(type(value) is not int for value in pair)
                        or not previous < pair[0] < pair[1] <= progress['size']):
                    raise ValueError('Invalid diplomat reading ranges')
                previous = pair[1]

    def _validate_peer_meetings(self, meetings, people, roles):
        if not isinstance(meetings, list):
            raise ValueError('Invalid diplomat meetings')
        booked = set()
        for row in meetings:
            if (not isinstance(row, dict)
                    or set(row) != {'participants', 'host', 'period', 'text', 'departed', 'accepted'}
                    or row['accepted'] is not True or type(row['period']) is not int
                    or row['period'] != self._period() or row['period'] < 1
                    or not isinstance(row['host'], str) or row['host'] not in roles):
                raise ValueError('Invalid diplomat meeting')
            participants, departed = row['participants'], row['departed']
            if (not isinstance(participants, list) or len(participants) != 2
                    or any(not isinstance(ident, str) or ident not in people or ident in booked for ident in participants)
                    or participants[0] == participants[1] or not isinstance(departed, list)
                    or any(ident not in participants for ident in departed) or len(set(departed)) != len(departed)
                    or any(ident not in departed and people[ident]['host'] != row['host'] for ident in participants)):
                raise ValueError('Invalid diplomat meeting participants')
            text_field(row['text'])
            booked.update(participants)
        return meetings

    @staticmethod
    def _validate_title(standing, titles, period):
        if not isinstance(standing, dict) or set(standing) != set(initial_title()):
            raise ValueError('Invalid diplomat title standing')
        level, decay, promoted = (standing[key] for key in ('level', 'next_decay', 'promoted_at'))
        if (type(level) is not int or not 1 <= level <= len(titles)
                or (level == 1 and decay is not None)
                or (level > 1 and (type(decay) is not int or not period < decay <= period + TITLE_DECAY))
                or (level > 1 and promoted is None)
                or (promoted is not None and (type(promoted) is not int or not 0 <= promoted <= period))):
            raise ValueError('Invalid diplomat title level or period')

    def _validate_reports(self, entries):
        if not isinstance(entries, list):
            raise ValueError('Invalid diplomat report purchases')
        seen = set()
        for row in entries:
            if (not isinstance(row, dict) or set(row) != {'target', 'turn', 'period'}
                    or not isinstance(row['target'], str) or type(row['turn']) is not int
                    or type(row['period']) is not int or not 0 <= row['turn'] < row['period'] <= self._period()):
                raise ValueError('Invalid diplomat report purchase')
            key = row['target'], row['turn']
            if key in seen or not any(report.end == row['turn']
                                      for report in self.call('native:economy', 'reports', row['target'])):
                raise ValueError('Invalid or duplicate diplomat report purchase')
            seen.add(key)

    def _validate_pending_letters(self, entries, people, roles):
        if not isinstance(entries, list):
            raise ValueError('Invalid pending diplomat letters')
        period = self._period()
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {'target', 'message'}:
                raise ValueError('Invalid pending diplomat letter')
            target, message = entry['target'], entry['message']
            if (not isinstance(target, str) or target not in people and target not in roles
                    or not isinstance(message, dict) or set(message) != {'period', 'from', 'sender', 'kind', 'text'}):
                raise ValueError('Invalid pending diplomat mail')
            source = message['from']
            if (not isinstance(source, str) or source == target or message['kind'] != 'letter'
                    or type(message['period']) is not int or not 0 <= message['period'] <= period):
                raise ValueError('Invalid pending diplomat letter sender or period')
            if source in people:
                name = people[source]['name']
            elif target in people and source in roles:
                name = self.call('native:nation-inspection', 'get', source).name
            elif target in people and source == OBSERVER:
                name = OBSERVER_SENDER
            else:
                raise ValueError('Invalid pending diplomat letter route')
            if message['sender'] != name:
                raise ValueError('Invalid pending diplomat letter signature')
            text_field(message['text'])
        return entries

    def _validate_redirects(self, journey):
        waiting, redirects = journey.get('letters_waiting', 0), journey.get('redirects', [])
        if type(waiting) is not int or waiting < 0 or not isinstance(redirects, list):
            raise ValueError('Invalid diplomat journey notices')
        origin = journey['target']
        for redirect in redirects:
            if (not isinstance(redirect, dict) or set(redirect) != {'source', 'destination', 'captor'}
                    or redirect['source'] != origin or not isinstance(redirect['destination'], str)
                    or redirect['destination'] == origin):
                raise ValueError('Invalid diplomat journey redirect')
            for actor in (redirect['destination'], redirect['captor']):
                if actor is not None:
                    self.call('native:nation-inspection', 'get', actor)
            origin = redirect['destination']

    @staticmethod
    def _legacy_evidence(row):
        income = [{'period': m['period'], 'source': m['from'], 'kind': 'gift', 'amount': m['amount']}
                  for m in row['inbox'] if m['kind'] == 'gift']
        income.extend({'period': record['period'], 'source': record['host'], 'kind': 'payment',
                       'amount': record['amount']}
                      for record in row['history'] if record['action'] == 'paid')
        letters = [{'period': m['period'], 'nation': m['from'], 'direction': 'received', 'text': m['text']}
                   for m in row['inbox'] if m['kind'] == 'letter']
        letters.extend({'period': record['period'], 'nation': record['target'],
                        'direction': 'sent', 'text': record['text']}
                       for record in row['history'] if record['action'] == 'letter')
        return {'complete': False, 'income': sorted(income, key=lambda row: row['period']),
                'letters': sorted(letters, key=lambda row: row['period'])}


class DiplomatMod(GameMod):
    def mixins(self):
        return ()

    def initialize_world(self, world):
        world.diplomats = DiplomatOffice(lambda cap, method, *args, **kwargs:
            self.runtime.object_call(world, cap, method, *args, **kwargs))

    def objects(self, world):
        return {CAPABILITY: world.diplomats}

    def rule_sections(self, world=None):
        return (RuleSection('纵横家往来',
            'query(panel=manual,doc=manual) 有本局纵横家附录。query(panel=diplomat_status) 查来客、请见待办、剩余召见额度和本国调查。'
            'contacts 可用于远程联系，visitors 才是本国访客。court 可用纵横家姓名、短 ID 或完整 ID；'
            '信费可查 query(panel=quote,action=letter,target=纵横家)。朝廷给纵横家的信在本回合国事后送达，纵横家回信于次回合开场送达。指定纵横家为 intelligence 的 spy 目标，100 金调查本国访客，'
            '次回合得资金来源和真实书信。接见在国事期间进行，可与纵横家当面讨论国策或改革。'
            f'第 {COURT_OPENS} 回合起，每国每回合可主动召见一人，君主与首辅共用额度。'
            '对方拒绝也占额度。同意纵横家发起的请见不占召见额度。首辅结束回合前先处理请见首辅的待办。',
            keywords=('纵横家','court','spy','接见'), system=True),)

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
             description=DIPLOMAT_COURT_DESCRIPTION),
        Tool('diplomat_status', diplomat_status, owner=CAPABILITY, api=('status',), read_only=True,
             fact=True, panel=True, description='查询可远程联系的纵横家，以及本国来访者的请见与资金请求。'),
    )
