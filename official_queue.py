"""QQ 官方机器人友谊等车：状态持久化、独立计时、按钮和可靠通知。"""
import asyncio
import copy
import html
import json
import math
import os
import re
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

try:
    from .command_args import format_roster_name, parse_command_args, single_name
except ImportError:
    from command_args import format_roster_name, parse_command_args, single_name

REFRESH = 240
GATHER_TIMEOUT = READY_TIMEOUT = 600
AUTO_DISBAND_NOTICE_TTL = 600
ROLE_LOOKUP_TIMEOUT = 1.0
CALL_ALL_COOLDOWN = 1800
CALL_ALL_CALLBACK = 'battle_report:queue:call_all:v1'
CALL_ALL_DEFAULT_HOURS = (8, 24)
BEIJING_TZ = timezone(timedelta(hours=8))
PLATFORMS = {'qq_official', 'qq_official_webhook'}
COMMANDS = ('友谊等车帮助', '友谊等车', '进队等车', '发送群号', '解散队伍', '离队', '解散', '人齐了发车', '跑路了再见',
            '我也要等车', '再开一车', '等车帮助', '等车ID', '等车', '蹲车', '呼叫全体')
_COMMAND_ACTIONS = {name.casefold(): name for name in COMMANDS}
_COMMAND_ACTIONS.update({
    '友谊等车': '等车', '友谊等车帮助': '等车帮助',
    '进队等车': '我也要等车', '发送群号': '人齐了发车',
    '离队': '跑路了再见', '解散': '解散队伍',
})
_LEGACY_GROUP_NUMBER_RE = re.compile(
    r'^(?P<heading>[0-9]+号车发车啦！)群号：<qqbot-cmd-input text="(?P<number>[1-9][0-9]{4,11})" '
    r'show="(?P=number)" reference="false" />\n')
_LEGACY_AUTO_DISBAND_RE = re.compile(r'[0-9]+号车(?:未凑满3人|满员后长时间未发车)，已自动解散喵。')
HELP = ('友谊等车流程喵～\n/友谊等车：查看车次，当前没有车次时创建并加入\n'
        '/进队等车 [车号]：加入车次，当前没有车次时创建并加入\n'
        '/再开一车：新增车次，已在队伍中时创建空车\n/离队：退出当前队伍\n'
        '/发送群号 群号：通知同车成员，发送群号和参赛名单并结束该车\n/解散：解散当前队伍\n'
        '/呼叫全体：由SnowLuma @全体摇人友谊，默认北京时间08:00–24:00开放，成功后同群冷却30分钟\n'
        '入队后自动定位你的队伍，不用填写车号。\n'
        '/等车ID 角色或参赛ID：关联原账号，首次用原 QQ /确认关联 确认码\n'
        '指令名和车次编号里的字母不区分大小写喵。\n'
        '每4分钟统一广播；建队10分钟清理，首次满3人重新计10分钟并提醒接友谊。\n'
        '之后进出不延时，一人同时只在一队；车次号按北京时间每日重新从1编号喵。\n'
        '满员超时后，未加入新车仍可补发一次群号喵。')


class QueueSendError(RuntimeError):
    def __init__(self, result):
        self.code = None
        self.platform_message = ''
        if isinstance(result, dict):
            for key in ('code', 'err_code', 'retcode'):
                value = result.get(key)
                if type(value) is int and value != 0:
                    self.code = value
                    break
            self.platform_message = str(result.get('message') or result.get('msg') or '')[:500]
        super().__init__('QQ 官方消息发送未确认' + (f'，错误码 {self.code}' if self.code is not None else ''))


class PassiveReplyUnavailable(RuntimeError):
    """The room has no usable passive reply for this notification."""


class ProactivePermissionDenied(RuntimeError):
    """QQ explicitly rejected a request sent without a passive reply ID."""


class CallAllClosed(ValueError):
    """An official send reached the end of the open hours during its checks."""


def call_all_closed_message(now, config=None):
    """未到开放时段时返回提示，起始整点包含在内，结束整点不包含。"""
    start, end = CALL_ALL_DEFAULT_HOURS
    if config is not None:
        configured_start = config.get('call_all_start_hour', start)
        configured_end = config.get('call_all_end_hour', end)
        if (type(configured_start) is int and 0 <= configured_start < 24
                and type(configured_end) is int and 1 <= configured_end <= 24
                and configured_start != configured_end):
            start, end = configured_start, configured_end
    hour = datetime.fromtimestamp(now, BEIJING_TZ).hour
    allowed = start <= hour < end if start < end else hour >= start or hour < end
    if allowed:
        return None
    return f'呼叫全体开放时段为北京时间 {start:02d}:00–{end:02d}:00，请在开放时段重新发起喵。'


def require_receipt(result):
    if (not isinstance(result, dict) or not isinstance(result.get('id'), str) or not result['id'].strip()
            or any(result.get(key, 0) != 0 for key in ('code', 'err_code', 'retcode'))
            or result.get('status') == 'failed'):
        raise QueueSendError(result)
    return result


def call_all_failure(error):
    # botpy 1.2.1 ServerError retains only the QQ message, not its numeric code.
    message = str(getattr(error, 'platform_message', '') or error)
    if getattr(error, 'code', None) == 40034142 or '@全体成员次数超限' in message:
        return 'QQ @全体次数已达上限，本次未进入冷却喵。'
    if isinstance(error, TimeoutError):
        return '呼叫全体请求超时，发送结果未确认，本次未进入冷却喵。'
    if getattr(error, 'code', None) is not None:
        return f'呼叫全体失败，QQ错误码 {error.code}，本次未进入冷却喵。'
    if isinstance(error, QueueSendError):
        return '呼叫全体发送结果未确认，本次未进入冷却喵。'
    return '呼叫全体发送失败，本次未进入冷却喵。'


def parse_command(text):
    if re.fullmatch(r'\s*/?(?:帮助|战报帮助)\s+(?:友谊等车|等车)\s*', text):
        return '等车帮助', ''
    parts = text.split(maxsplit=1)
    if not parts:
        return None
    action = _COMMAND_ACTIONS.get(parts[0].removeprefix('/').casefold())
    if action is None:
        return None
    return action, parts[1].strip() if len(parts) > 1 else ''


def _matches_car(car, target):
    return str(car['number']) == target or car['id'].casefold() == target.casefold()


def day_key(now):
    return datetime.fromtimestamp(now, BEIJING_TZ).strftime('%Y-%m-%d')


def input_text(text, show):
    # QQ 的参数指令是填入输入框，不自动发送；两个属性都须 URL 编码。
    return f'<qqbot-cmd-input text="{quote(str(text)[:100], safe="")}" show="{quote(str(show)[:100], safe="")}" reference="false" />'


def group_nickname(source, fallback=''):
    """群名片优先，未提供时按用户要求回退 QQ 昵称。"""
    def get(obj, key):
        return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
    raw = get(source, 'raw_data') or source
    card_keys = ('card', 'member_nickname', 'member_name', 'group_nickname')
    for obj, keys in [(get(raw, 'member'), (*card_keys, 'nick')),
                      (get(source, 'member'), (*card_keys, 'nick')),
                      (get(raw, 'author'), card_keys), (get(source, 'author'), card_keys),
                      (raw, card_keys)]:
        for key in keys:
            value = get(obj, key)
            if isinstance(value, str) and value.strip():
                return value.strip().replace('\n', ' ').replace('\r', ' ')
    author = get(raw, 'author') or get(source, 'author')
    for value in (get(author, 'username'), get(author, 'nickname'), fallback):
        if isinstance(value, str) and value.strip():
            return value.strip().replace('\n', ' ').replace('\r', ' ')
    return ''


def safe(text):
    text = html.escape(str(text).replace('\n', ' ').replace('\r', ' '), quote=True)
    return re.sub(r'([\\`*_{}\[\]()#+.!|>~-])', r'\\\1', text)


def call_all_invitation(name, timestamp, *, button=False, markdown=False):
    # 昵称只占一行，不能伪造时间、CQ 码或官方 Markdown 标签。
    name = ' '.join(name.split())[:64].replace('[CQ:', '［CQ:') or '未获取到群昵称'
    stamp = datetime.fromtimestamp(timestamp, BEIJING_TZ)
    label = '点击时间' if button else '请求时间'
    return ('来打友谊喵！发送 /友谊等车 查看或创建队伍，一起接友谊～\n'
            f'请求人：{safe(name) if markdown else name}\n{label}：{stamp:%Y-%m-%d %H:%M:%S}')


def mention(uid):
    return f'<qqbot-at-user id="{html.escape(str(uid), quote=True)}" />'


def member_name(uid, member, role_names):
    return role_names.get(uid) or member['name'] or f'车友{uid[-4:]}'


def avatar(appid, uid):
    """官方头像由同一应用的原始 OpenID 定位，不依赖 QQ 身份关联。"""
    url = f'https://q.qlogo.cn/qqapp/{quote(str(appid), safe="")}/{quote(str(uid), safe="")}/100'
    return f'![头像 #32px #32px]({url})'


def keyboard(car=None, *, show_call_all=True):
    # 所有队伍共用操作，每行至多三个；呼叫全体与车次无关。
    actions = [('join', '进队等车', '/进队等车', True),
               ('leave', '离队', '/离队', True),
               ('go', '发送群号', '/发送群号 ', False),
               ('new', '再开一车', '/再开一车', True),
               ('dissolve', '解散队伍', '/解散', True),
               ('help', '等车帮助', '/等车帮助', True)]
    if show_call_all:
        actions.append(('call_all', '呼叫全体', '/呼叫全体', True))
    buttons = [{'id': key, 'render_data': {'label': label, 'visited_label': label, 'style': 1},
                'action': {'type': 1 if key == 'call_all' else 2, 'permission': {'type': 2},
                           'data': CALL_ALL_CALLBACK if key == 'call_all' else data,
                           **({} if key == 'call_all' else {'enter': enter, 'reply': True}),
                           'unsupport_tips': '请直接发送 /呼叫全体' if key == 'call_all' else '请发送对应文字指令'}}
               for key, label, data, enter in actions]
    return {'content': {'rows': [{'buttons': buttons[i:i + 3]} for i in range(0, len(buttons), 3)]}}


class WaitingQueues:
    """插件注入消息发送及身份回调，发送可接收 plain 或 call_all 标志。"""

    def __init__(self, path, send, roster, bind, *, proactive=True, clock=time.time, log=None,
                 call_all_closed=call_all_closed_message):
        self.path = Path(path)
        self.send = send
        self.roster = roster
        self.bind = bind
        self.proactive = proactive
        self.clock = clock
        self.log = log
        self.call_all_closed = call_all_closed
        self.locks = {}
        self.state = {'version': 2, 'rooms': {}}
        if self.path.exists():
            state = json.loads(self.path.read_text('utf-8'))
            if type(state.get('version')) is not int or state['version'] not in (1, 2) or not isinstance(state.get('rooms'), dict):
                raise ValueError('等车存档格式错误')
            for key, room in state['rooms'].items():
                if (not isinstance(room, dict) or not isinstance(room.get('scope'), list)
                        or len(room['scope']) != 3 or self.key(room['scope']) != key
                        or not isinstance(room.get('cars'), list) or not isinstance(room.get('outbox'), list)
                        or not isinstance(room.get('bindings'), dict) or not isinstance(room.get('seen'), list)
                        or type(room.get('next_number')) is not int or room['next_number'] < 1):
                    raise ValueError('等车存档格式错误')
                users = set()
                cooldown = room.get('call_all_until', 0)
                if type(cooldown) not in (int, float) or not math.isfinite(cooldown) or cooldown < 0:
                    raise ValueError('等车呼叫全体冷却格式错误')
                late = room.get('late_cars', {})
                if not isinstance(late, dict):
                    raise ValueError('等车超时发车存档错误')
                eligible = set()
                for cid, car in late.items():
                    if (not isinstance(car, dict) or car.get('id') != cid or not isinstance(cid, str)
                            or not cid.startswith('C') or type(car.get('number')) is not int or car['number'] < 1
                            or not isinstance(car.get('members'), dict) or not isinstance(car.get('eligible'), list)
                            or not car['eligible'] or any(not isinstance(u,str) for u in car['eligible'])
                            or len(set(car['eligible'])) != len(car['eligible'])
                            or not set(car['eligible']).issubset(car['members']) or eligible.intersection(car['eligible'])
                            or any(not isinstance(u,str) or not isinstance(m,dict) or not isinstance(m.get('name'),str)
                                   for u,m in car['members'].items())):
                        raise ValueError('等车超时发车存档错误')
                    eligible.update(car['eligible'])
                for car in room['cars']:
                    if (not isinstance(car.get('id'), str) or not car['id'].startswith('C')
                            or type(car.get('number')) is not int or car['number'] < 1
                            or not isinstance(car.get('members'), dict)
                            or type(car.get('ready')) is not bool):
                        raise ValueError('等车存档格式错误')
                    if any(not isinstance(member, dict) or not isinstance(member.get('name'), str)
                           for member in car['members'].values()):
                        raise ValueError('等车存档成员错误')
                    if users.intersection(car['members']):
                        raise ValueError('等车存档存在重复入队成员')
                    users.update(car['members'])
                    times = ([car.get('deadline')]
                             + ([car.get('next_refresh')] if state['version'] == 1 else [])
                             + [member.get('joined_at') for member in car['members'].values()])
                    for value in times:
                        if type(value) not in (int, float) or not math.isfinite(value):
                            raise ValueError('等车存档计时错误')
                if users.intersection(eligible):
                    raise ValueError('已进入新车次的成员不能保留旧车发车权限')
                for notice in room['outbox']:
                    if (not isinstance(notice, dict) or not isinstance(notice.get('id'), str)
                            or not isinstance(notice.get('text'), str) or not isinstance(notice.get('users'), list)
                            or not isinstance(notice.get('retry_at'), (int, float))
                            or not math.isfinite(notice['retry_at'])
                            or type(notice.get('awaiting_passive_reply', False)) is not bool):
                        raise ValueError('等车待发提醒格式错误')
                    if ('names' in notice and (not isinstance(notice['names'], dict)
                            or any(not isinstance(name, str) for name in notice['names'].values()))):
                        raise ValueError('等车通知昵称格式错误')
                    if ('expires_at' in notice and (type(notice['expires_at']) not in (int, float)
                                                   or not math.isfinite(notice['expires_at']))):
                        raise ValueError('等车通知有效期格式错误')
                    if (notice.get('format', 'markdown') not in ('markdown', 'text', 'roster')
                            or ('after' in notice and (not isinstance(notice['after'], str)
                                                       or notice['after'] == notice['id']))):
                        raise ValueError('等车通知发送格式错误')
                    if (notice.get('format') == 'text'
                            and (notice['users'] or not re.fullmatch(r'[1-9][0-9]{4,11}', notice['text']))):
                        raise ValueError('等车群号通知格式错误')
                    if (notice.get('format') == 'roster'
                            and (notice['users'] or not re.fullmatch(r'[^\r\n]+:[^\r\n]+', notice['text']))):
                        raise ValueError('等车参赛名单格式错误')
                if state['version'] == 2:
                    if (not isinstance(room.get('next_refresh'), (int, float))
                            or not math.isfinite(room['next_refresh'])
                            or not isinstance(room.get('number_day'), str)):
                        raise ValueError('等车广播或编号格式错误')
                    if any(not isinstance(car.get('day'), str) for car in room['cars']):
                        raise ValueError('等车车次日期错误')
            self.state = state
            if state['version'] == 1:
                with self.edit():
                    now = self.clock()
                    for room in state['rooms'].values():
                        room['number_day'] = day_key(now)
                        room['next_refresh'] = min([car['next_refresh'] for car in room['cars']] or [now + REFRESH])
                        for car in room['cars']:
                            start = min([m['joined_at'] for m in car['members'].values()] or [now])
                            car['day'] = day_key(start)
                            # 不复活已过期的旧车，不给旧车重新赠送一整段等待时间。
                            car['deadline'] = min(car['deadline'], now + GATHER_TIMEOUT)
                            car.pop('next_refresh', None)
                        room['next_number'] = max([c['number'] for c in room['cars'] if c['day'] == room['number_day']] or [0]) + 1
                    state['version'] = 2
            if any(_LEGACY_GROUP_NUMBER_RE.match(n['text']) for r in state['rooms'].values()
                   for n in r['outbox']):
                # 升级前尚未发出的群号也要去掉“填入指令”链接，不能补发旧格式。
                with self.edit():
                    for room in state['rooms'].values():
                        pending = []
                        for notice in room['outbox']:
                            pending.append(notice)
                            match = _LEGACY_GROUP_NUMBER_RE.match(notice['text'])
                            if match:
                                notice['text'] = match['heading'] + '\n' + notice['text'][match.end():]
                                pending.append({'id': uuid4().hex, 'text': match['number'], 'users': [],
                                                'names': {}, 'retry_at': notice['retry_at'],
                                                'format': 'text', 'after': notice['id']})
                        room['outbox'] = pending


    @staticmethod
    def key(scope):
        return json.dumps(list(scope), ensure_ascii=False, separators=(',', ':'))

    def lock(self, scope):
        return self.locks.setdefault(self.key(scope), asyncio.Lock())

    @contextmanager
    def edit(self):
        before = copy.deepcopy(self.state)
        try:
            yield
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, filename = tempfile.mkstemp(prefix='.waiting-', dir=self.path.parent)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    json.dump(self.state, stream, ensure_ascii=False)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(filename, self.path)
            finally:
                if os.path.exists(filename):
                    os.unlink(filename)
        except BaseException:
            # edit 中没有 await；只还原实际变化的群，保留其他群正在发送时持有的引用。
            rooms = self.state['rooms']
            old_rooms = before['rooms']
            for key in set(rooms) | set(old_rooms):
                if key not in old_rooms:
                    rooms.pop(key, None)
                elif key not in rooms:
                    rooms[key] = old_rooms[key]
                elif rooms[key] != old_rooms[key]:
                    rooms[key].clear()
                    rooms[key].update(old_rooms[key])
            raise

    def room(self, scope):
        return self.state['rooms'][self.key(scope)]

    def current_nickname(self, scope, uid):
        """只读取当前群在队成员的原昵称，不使用面板上的角色名。"""
        room = self.state['rooms'].get(self.key(scope))
        if room:
            for car in room['cars']:
                if uid in car['members'] and car['deadline'] > self.clock():
                    return car['members'][uid]['name']
        return ''

    @staticmethod
    def notify(room, text, users, *, message_format='markdown', after=None, expires_at=None):
        notice = {'id': uuid4().hex, 'text': text,
                  'users': list(users), 'retry_at': 0,
                  'format': message_format,
                  'names': {uid: (member['name'] or f'车友{uid[-4:]}')
                            for uid, member in users.items()} if isinstance(users, dict) else {}}
        if after is not None:
            notice['after'] = after
        if expires_at is not None:
            notice['expires_at'] = expires_at
        room['outbox'].append(notice)
        return notice['id']

    def expire(self, room, now):
        expired = [car for car in room['cars'] if now >= car['deadline']]
        if not expired:
            return
        with self.edit():
            for car in expired:
                room['cars'].remove(car)
                if car['ready'] and car['members']:
                    late = room.setdefault('late_cars', {})
                    for uid in car['members']:
                        self.forget_late_departure(room, uid)
                    late[car['id']] = dict(id=car['id'],number=car['number'],
                                           members=copy.deepcopy(car['members']),eligible=list(car['members']))
                expires_at = car['deadline'] + AUTO_DISBAND_NOTICE_TTL
                if now < expires_at:
                    why = '满员后长时间未发车' if car['ready'] else '未凑满3人'
                    self.notify(room, f'{car["number"]}号车{why}，已自动解散喵。', car['members'],
                                expires_at=expires_at)

    @staticmethod
    def forget_late_departure(room, uid):
        late = room.get('late_cars', {})
        for cid, car in list(late.items()):
            if uid in car['eligible']:
                car['eligible'].remove(uid)
            if not car['eligible']:
                del late[cid]

    @staticmethod
    def departure(room, target, uid):
        current = ([car for car in room['cars'] if _matches_car(car, target)]
                   if target else [car for car in room['cars'] if uid in car['members']])
        if current:
            return WaitingQueues.select(room,target,uid), False
        old = [car for car in room.get('late_cars',{}).values() if uid in car['eligible']
               and (not target or _matches_car(car, target))]
        if len(old)==1:
            return old[0], True
        return WaitingQueues.select(room,target,uid), False

    @staticmethod
    def update_timer(car, now):
        # ready 是“曾经满3人”，不能在离队后清零。
        if not car['ready'] and len(car['members']) >= 3:
            car['ready'] = True
            car['deadline'] = now + READY_TIMEOUT
            return True
        return False

    @staticmethod
    def select(room, target, uid, *, joining=False):
        if target:
            found = [q for q in room['cars'] if _matches_car(q, target)]
        else:
            found = [q for q in room['cars'] if uid in q['members']]
            if not found and joining and room['cars']:
                found = [next((q for q in room['cars'] if len(q['members']) < 3), room['cars'][0])]
        if len(found) != 1:
            if target:
                if not found:
                    raise ValueError('找不到这辆车，编号可能有误或车次已经结束。请用 /友谊等车 查看当前车次。')
                raise ValueError('车次号有重复，请用 /友谊等车 查看日期和车次。')
            raise ValueError('你还没有加入队伍喵。可以用 /进队等车 加入或创建车次。')
        return found[0]

    def can_reply(self, room):
        return bool(room.get('reply_id') and self.clock() - room['reply_at'] < 290 and room['reply_seq'] < 4)

    async def emit(self, scope, room, text, buttons=None, *, plain=False, call_all=False, passive_only=False):
        reply = {}
        passive = self.can_reply(room)
        if not passive and (passive_only or not self.proactive):
            raise PassiveReplyUnavailable('当前没有可用的被动回复额度，请开通群主动消息权限')
        with self.edit():
            if passive:
                room['reply_seq'] += 1
                reply = {'msg_id': room['reply_id'], 'msg_seq': room['reply_seq']}
        # 不在模块内重试单次接口请求；已持久化提醒失败后留在 outbox。
        options = {'plain': True} if plain else {}
        if call_all:
            options['call_all'] = True
        try:
            result = await self.send(scope, text, buttons, reply, **options)
            return require_receipt(result)
        except Exception as error:
            # botpy 的 ServerError 可能只保留接口返回的文字。
            message = str(getattr(error, 'platform_message', '') or error)
            if not passive and (str(getattr(error, 'code', '')) == '40034105'
                                or re.search(r'主动消息失败\s*[,，]\s*无权限', message)):
                raise ProactivePermissionDenied('QQ 官方拒绝群主动消息') from error
            raise

    async def flush(self, scope, room, force=False, *, reserve_reply=False):
        for notice in list(room['outbox']):
            now = self.clock()
            expires_at = notice.get('expires_at')
            # 旧存档的 retry_at 只表示下次重试时间，无法确定解散提醒的年龄。
            legacy_auto_disband = expires_at is None and _LEGACY_AUTO_DISBAND_RE.fullmatch(notice['text']) is not None
            if legacy_auto_disband or (expires_at is not None and now >= expires_at):
                with self.edit():
                    room['outbox'].remove(notice)
                continue
            if any(n['id'] == notice.get('after') for n in room['outbox']):
                continue
            if not force and notice['retry_at'] > now:
                continue
            if reserve_reply and self.can_reply(room) and room['reply_seq'] == 3:
                break
            plain = notice.get('format') in ('text', 'roster')
            # 原生标签由 QQ 显示本群名称；不能再拼接缓存昵称或“填入指令”标签。
            labels = ' '.join(mention(uid) for uid in dict.fromkeys(notice['users']))
            text = (labels + '\n' if labels else '') + notice['text']
            try:
                await self.emit(scope, room, text, plain=plain,
                                passive_only=notice.get('awaiting_passive_reply', False))
            except PassiveReplyUnavailable:
                continue
            except ProactivePermissionDenied:
                with self.edit():
                    notice['awaiting_passive_reply'] = True
                if self.log:
                    self.log.warning('QQ 官方等车通知 %s 主动发送无权限，等待本群下次被动回复', notice['id'])
            except Exception:
                with self.edit():
                    for live in room['outbox']:
                        if live['id'] == notice['id']:
                            live['retry_at'] = self.clock() + REFRESH
                if self.log:
                    self.log.exception('QQ 官方等车通知发送失败，保留待发提醒')
            else:
                with self.edit():
                    room['outbox'] = [n for n in room['outbox'] if n['id'] != notice['id']]

    async def resolve_roster(self, scope, openids):
        if openids and self.roster:
            try:
                return await asyncio.wait_for(self.roster(scope, openids), timeout=ROLE_LOOKUP_TIMEOUT)
            except Exception as exc:
                if self.log:
                    self.log.warning('QQ 官方等车队伍资料查询失败，使用原群昵称：%s', type(exc).__name__)
        return '', {}

    async def queue_departure(self, scope, room, args, uid):
        if len(args) not in (1, 2) or not re.fullmatch(r'[1-9][0-9]{4,11}', args[-1]):
            raise ValueError('用法喵：/发送群号 群号')
        car, late = self.departure(room, args[0] if len(args) == 2 else None, uid)
        members = car['members']
        if uid not in members:
            raise ValueError('只有本车成员可以发送群号喵。')
        if not late and len(members) < 3:
            raise ValueError(f'{car["number"]}号车当前只有 {len(members)} 人，满 3 人后才能发送群号喵。')

        team, role_names = await self.resolve_roster(scope, set(members))
        label = ' '.join(team.splitlines()).strip() or '参赛成员'
        names = [format_roster_name(member_name(user, member, role_names)) for user, member in members.items()]
        roster = f'{label}:{" ".join(names)}'
        others = {user: member for user, member in members.items() if user != uid}
        with self.edit():
            if late:
                del room['late_cars'][car['id']]
            else:
                room['cars'].remove(car)
            notice_id = self.notify(room, f'{car["number"]}号车发车啦！\n快来集合喵～', others)
            group_number_id = self.notify(room, args[-1], [], message_format='text', after=notice_id)
            self.notify(room, roster, [], message_format='roster', after=group_number_id)

    async def panel(self, scope, room, car=None, *, invitation='', status=''):
        openids = {uid for car in room['cars'] for uid in car['members']}
        _, role_names = await self.resolve_roster(scope, openids)
        now = self.clock()
        call_all = bool(invitation)
        sections = ['<qqbot-at-everyone />\n' + invitation] if call_all else []
        sections.append('**友谊等车**')
        if status:
            sections.append(status)
        for car in room['cars']:
            remaining = max(0, int(car['deadline'] - now))
            cleanup = f'{remaining // 60}分{remaining % 60:02}秒'
            label = f'{car["number"]}号车' if car['day'] == day_key(now) else f'{car["day"][5:]}·{car["number"]}号车'
            title = f'**{label} · {len(car["members"])}人** ' + input_text('/进队等车 ' + car['id'], '进队等车')
            members = []
            for uid, member in car['members'].items():
                name = member_name(uid, member, role_names)
                waited = max(0, int(now - member['joined_at']))
                members.append(f'{avatar(scope[1], uid)} {input_text("@" + name + " ", name)} '
                               f'{waited // 60}:{waited % 60:02}')
            sections.append(title + f'\n> 自动清理：{cleanup} ｜ 广播间隔：4分钟\n\n'
                            + '　'.join(members or ['暂无成员，点击车次旁的「进队等车」加入。']))
        if not room['cars']:
            sections.append('当前没有队伍喵。发送 /进队等车 可创建车次。')
        show_call_all = not call_all and now >= room.get('call_all_until', 0) and not self.call_all_closed(now)
        return await self.emit(scope, room, '\n\n'.join(sections), keyboard(show_call_all=show_call_all),
                               call_all=call_all)

    async def execute(self, scope, action, raw, uid, name, msg_id, *, requested_at=None):
        if action == '呼叫全体' and requested_at is None:
            requested_at = self.clock()
        async with self.lock(scope):
            key = self.key(scope)
            if key not in self.state['rooms']:
                with self.edit():
                    self.state['rooms'][key] = {'scope': list(scope), 'cars': [], 'next_number': 1,
                                               'number_day': day_key(self.clock()), 'next_refresh': self.clock() + REFRESH,
                                               'bindings': {}, 'seen': [], 'outbox': []}
            room = self.room(scope)
            if msg_id and msg_id in room['seen']:
                return
            with self.edit():
                if msg_id:
                    room.update(reply_id=msg_id, reply_at=self.clock(), reply_seq=0)
                    room['seen'] = (room['seen'] + [msg_id])[-200:]
                if day_key(self.clock()) != room['number_day']:
                    room['number_day'], room['next_number'] = day_key(self.clock()), 1
                if name:
                    for car in room['cars']:
                        if uid in car['members']:
                            car['members'][uid]['name'] = name
            self.expire(room, self.clock())
            await self.flush(scope, room, force=True, reserve_reply=True)
            try:
                args = [arg.value for arg in parse_command_args(raw)]
                if action == '等车帮助':
                    await self.emit(scope, room, HELP)
                    return
                if action == '呼叫全体':
                    if args:
                        raise ValueError('用法喵：/呼叫全体')
                    now = self.clock()
                    closed = self.call_all_closed(now) or self.call_all_closed(requested_at)
                    if closed:
                        raise CallAllClosed(closed)
                    remaining = math.ceil(room.get('call_all_until', 0) - now)
                    if remaining > 0:
                        raise ValueError(f'呼叫全体冷却中，还需{remaining // 60}分{remaining % 60:02}秒喵。')
                    try:
                        requester = name or self.current_nickname(scope, uid)
                        invitation = call_all_invitation(requester, requested_at, markdown=True)
                        await self.panel(scope, room, invitation=invitation)
                    except CallAllClosed:
                        raise
                    except Exception as error:
                        if self.log:
                            self.log.exception('QQ 官方等车呼叫全体发送失败，未进入冷却且不自动重试')
                        await self.emit(scope, room, call_all_failure(error))
                        return
                    # The room lock and persisted event IDs prevent concurrent or
                    # redelivered calls; cooldown starts only after a message receipt.
                    until = self.clock() + CALL_ALL_COOLDOWN
                    try:
                        with self.edit():
                            room['call_all_until'] = until
                    except Exception:
                        # Delivery was confirmed: retain cooldown in this process,
                        # even when the atomic disk write rolls state back.
                        room['call_all_until'] = until
                        if self.log:
                            self.log.exception('QQ 官方等车呼叫全体已发送，冷却保存失败，当前进程保留冷却')
                    return
                if action == '等车ID':
                    query = single_name(raw)
                    if not query:
                        raise ValueError('用法喵：/等车ID 参赛ID')
                    binding = await self.bind(scope, uid, query)
                    if binding.get('pending'):
                        await self.emit(scope, room, binding['message'])
                        return
                    with self.edit():
                        room['bindings'][uid] = binding
                    await self.emit(scope, room, f'账号已关联「{safe(query)}」啦喵。')
                    return
                if action == '人齐了发车':
                    await self.queue_departure(scope, room, args, uid)
                    await self.flush(scope, room)
                    if self.can_reply(room) or not msg_id:
                        await self.panel(scope, room)
                    return
                status = ''
                with self.edit():
                    if action in ('等车', '蹲车', '再开一车', '我也要等车'):
                        joining = action == '我也要等车'
                        if joining and len(args) > 1:
                            raise ValueError('用法喵：/进队等车 [车号]，一次只能选一辆车。')
                        if not joining and args:
                            raise ValueError('用 /友谊等车 查看，或 /再开一车 新增队伍喵。')
                        if action == '再开一车' or not room['cars']:
                            own = any(uid in q['members'] for q in room['cars'])
                            now = self.clock()
                            car = dict(id=f'C{room["next_number"]}_' + uuid4().hex[:8].upper(), number=room['next_number'],
                                       day=day_key(now), owner=uid, members={} if own else {uid: dict(name=name, joined_at=now)},
                                       ready=False, deadline=now + GATHER_TIMEOUT)
                            if not own:
                                self.forget_late_departure(room, uid)
                            if not room['cars']:
                                room['next_refresh'] = now + REFRESH
                            room['next_number'] += 1
                            room['cars'].append(car)
                            if own:
                                status = f'已创建{car["number"]}号空车。你仍在原来的车次，其他群友可以加入新车。'
                            else:
                                status = f'已创建并加入{car["number"]}号车。'
                        elif joining:
                            car = self.select(room, args[0] if args else None, uid, joining=True)
                            if uid in car['members']:
                                status = f'你已在{car["number"]}号车。'
                            elif any(uid in other['members'] for other in room['cars']):
                                raise ValueError('你已经在另一队喵。请先用 /离队 退出，再加入这辆车。')
                            else:
                                self.forget_late_departure(room, uid)
                                previous_members = dict(car['members'])
                                now = self.clock()
                                car['members'][uid] = dict(name=name, joined_at=now)
                                status = f'已加入{car["number"]}号车，当前 {len(car["members"])} 人。'
                                if self.update_timer(car, now):
                                    self.notify(room, f'{car["number"]}号车人齐啦，快去接友谊喵！', car['members'])
                                elif previous_members:
                                    self.notify(room, f'有新成员加入了{car["number"]}号车喵。', previous_members)
                    elif action in ('跑路了再见', '解散队伍'):
                        if len(args) > 1:
                            raise ValueError('只需指定一个车号喵。')
                        car = self.select(room, args[0] if args else None, uid)
                        if action == '跑路了再见':
                            if uid not in car['members']:
                                raise ValueError('你没有加入指定车次。直接发送 /离队 可退出你当前所在的车次。')
                            car['members'].pop(uid)
                            status = f'已退出{car["number"]}号车。'
                            if car['members']:
                                self.notify(room, f'有成员离开了{car["number"]}号车喵。', car['members'])
                            else:
                                room['cars'].remove(car)
                                status += '该车已无人，已解散。'
                        else:
                            if uid not in car['members'] and not (not car['members'] and car.get('owner') == uid):
                                raise ValueError('只有本车成员可以解散队伍喵。')
                            room['cars'].remove(car)
                            self.notify(room, f'{car["number"]}号车已解散喵。', car['members'])
                    else:
                        raise ValueError('请用 /等车帮助 查看指令喵。')
                room = self.room(scope)
                await self.flush(scope, room, reserve_reply=True)
                await self.panel(scope, room, status=status)
            except ValueError as exc:
                await self.emit(scope, self.room(scope), str(exc))

    async def tick(self):
        async def tick_room(scope):
            async with self.lock(scope):
                room = self.room(scope)
                before = len(room['cars'])
                self.expire(room, self.clock())
                await self.flush(scope, room)
                due = room['next_refresh'] <= self.clock()
                if room['cars'] and (due or len(room['cars']) != before):
                    if due:
                        with self.edit():
                            room['next_refresh'] = self.clock() + REFRESH
                    try:
                        await self.panel(scope, room)
                    except Exception:
                        if self.log:
                            self.log.exception('QQ 官方等车面板刷新失败')
        results = await asyncio.gather(*(tick_room(tuple(room['scope']))
                                        for room in list(self.state['rooms'].values())), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException) and self.log:
                self.log.error('QQ 官方等车定时状态处理失败: %s', type(result).__name__)
