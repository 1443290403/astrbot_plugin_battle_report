"""消息边界回归：模拟 AstrBot 组件和 OneBot 返回值，直接调用真实插件 handler。

不启动 QQ 登录；装饰器桩只记录命令注册参数，数据库集成在 test_database_stats 验证。
"""
import asyncio
import csv
from functools import partial
import importlib
import json
import logging
import re
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock

import pytest


@pytest.fixture
def plugin_module(monkeypatch):
    def module(name, **values):
        obj = types.ModuleType(name)
        obj.__dict__.update(values)
        monkeypatch.setitem(sys.modules, name, obj)
        return obj

    command_handlers = []

    class CommandFilter:
        def __init__(self, name, alias=()):
            self.command_name, self.alias = name, alias

        def get_complete_command_names(self):
            return [self.command_name, *self.alias]

    class CommandGroupFilter(CommandFilter):
        pass

    def command(name, alias=None):
        def decorate(fn):
            fn.command_name = name
            fn.aliases = alias or set()
            command_handlers.append(SimpleNamespace(
                handler_module_path=fn.__module__, handler_name=fn.__name__, handler=fn,
                event_type='message', event_filters=[CommandFilter(name, fn.aliases)]))
            return fn
        return decorate

    def llm_tool(name):
        def decorate(fn):
            fn.llm_tool_name = name
            return fn
        return decorate

    class CustomFilter:
        def __init__(self, raise_error=True):
            self.raise_error = raise_error

    def custom_filter(filter_type, raise_error=True, **kwargs):
        # AstrBot 4.27.3 在注册时调用工厂，不能让桩跳过这个导入边界。
        instance = filter_type(raise_error)
        assert isinstance(instance, CustomFilter)
        def decorate(fn):
            fn.custom_filter = instance
            fn.filter_options = kwargs
            command_handlers.append(SimpleNamespace(
                handler_module_path=fn.__module__, handler_name=fn.__name__, handler=fn,
                event_type='message', event_filters=[instance]))
            return fn
        return decorate

    class Component:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.__dict__.update(kwargs)

        @classmethod
        def fromFileSystem(cls, path):
            return cls(file=path)

    class Star:
        def __init__(self, context):
            self.context = context

    module('astrbot')
    module('astrbot.api', AstrBotConfig=dict, logger=logging.getLogger('test_plugin'))
    module('astrbot.api.event', AstrMessageEvent=object, filter=SimpleNamespace(
        command=command, llm_tool=llm_tool, custom_filter=custom_filter,
        on_astrbot_loaded=lambda: lambda fn: fn, on_platform_loaded=lambda: lambda fn: fn,
        after_message_sent=lambda: lambda fn: fn))
    module('astrbot.api.event.filter', CustomFilter=CustomFilter)
    module('astrbot.api.message_components', **{
        name: type(name, (Component,), {}) for name in ['At', 'File', 'Image', 'Node', 'Nodes', 'Plain', 'Reply']})
    module('astrbot.api.star', Star=Star, StarTools=object, register=lambda *a: lambda cls: cls)
    module('astrbot.core.star.filter.command', CommandFilter=CommandFilter)
    module('astrbot.core.star.filter.command_group', CommandGroupFilter=CommandGroupFilter)
    module('astrbot.core.star.star_handler', EventType=SimpleNamespace(AdapterMessageEvent='message'),
           star_handlers_registry=SimpleNamespace(
               handlers=command_handlers,
               get_handlers_by_event_type=Mock(side_effect=lambda *a, **kw: command_handlers),
               get_handlers_by_module_name=lambda name: [h for h in command_handlers
                   if getattr(h, 'handler_module_path', None) == name]))
    package = module('_review_plugin')
    package.__path__ = [str(Path(__file__).resolve().parents[1])]
    loaded = importlib.import_module('_review_plugin.main')
    try:
        yield loaded
    finally:
        for name in list(sys.modules):
            if name.startswith('_review_plugin.'):
                # importlib 加入的子模块直接移除，避免 monkeypatch.undo
                # 又恢复旧模块，导致下一次 fixture 使用旧注册表/过滤器类型。
                sys.modules.pop(name, None)


def event(text='', group='100', admin=False, messages=None):
    extras = {}
    return SimpleNamespace(
        get_group_id=lambda: group,
        get_message_str=lambda: text,
        get_sender_id=lambda: '10001',
        get_sender_name=lambda: '提交者',
        is_admin=lambda: admin,
        get_group=AsyncMock(return_value=SimpleNamespace(group_owner='20002', group_admins=['10001'])),
        get_messages=lambda: messages or [],
        plain_result=lambda text: text,
        chain_result=lambda chain: chain,
        bot=SimpleNamespace(call_action=AsyncMock()),
        send=AsyncMock(),
        stop_event=Mock(),
        clear_result=Mock(),
        get_extra=lambda key, default=None: extras.get(key, default),
        set_extra=lambda key, value: extras.__setitem__(key, value),
        should_call_llm=Mock(),
        is_at_or_wake_command=True,
    )


def plugin(mod, tmp_path):
    obj = object.__new__(mod.BattleReportPlugin)
    obj.context = SimpleNamespace(platform_manager=SimpleNamespace(platform_insts=[]), get_platform_inst=lambda _: None)
    obj.config = {'min_duels': 1}
    obj.data_dir = tmp_path
    obj.db_ready = True
    obj._auto_record_groups = set()
    obj._draft_locks = mod.defaultdict(asyncio.Lock)
    obj._recent_drafts = mod.defaultdict(mod._RecentDrafts)
    obj.db = SimpleNamespace(
        get_group_ban=AsyncMock(return_value=False),
        get_official_group_qq=AsyncMock(return_value=None),
        get_official_role_names=AsyncMock(return_value={}),
        get_group_home=AsyncMock(return_value='KC'),
        get_group_chat_type=AsyncMock(return_value='战报群'),
        get_group_chat_type_setting=AsyncMock(return_value='战报群'),
        is_team_admin=AsyncMock(return_value=False),
        insert_report=AsyncMock(return_value=123),
    )
    return obj


async def collect(generator):
    return [value async for value in generator]


def test_superpre_commands_enforce_admin_and_group_scope(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    url = 'https://cdnyuzu-01.moecube.com/ygopro-super-pre/archive/ygopro-super-pre-29.40.ypk'
    admin = event('/更新先行包 ' + url, group='', admin=True)
    admin.get_platform_name = lambda: 'aiocqhttp'
    admin.get_self_id = lambda: '20002'

    async def update(official_url, *, on_start):
        assert official_url == url
        await on_start()
        admin.send.assert_awaited_once_with('正在从萌卡下载先行包，完成后会回复。')
        return '缓存成功'

    obj._superpre = SimpleNamespace(update=AsyncMock(side_effect=update))

    async def run():
        assert '只有超级管理员' in (await collect(obj.update_superpre(admin)))[0]
        admin.send.assert_not_awaited()
        obj._superpre.update.assert_not_awaited()
        obj.config['super_admin'] = '10001'
        set_platform_commands(obj, admin, [], '全部屏蔽')
        assert '未开放 /更新先行包' in (await collect(obj.update_superpre(admin)))[0]
        admin.send.assert_not_awaited()
        obj._superpre.update.assert_not_awaited()
        set_platform_commands(obj, admin, ['更新先行包'])
        assert await collect(obj.update_superpre(admin)) == ['缓存成功']
        obj._superpre.update.assert_awaited_once()

        async def send_to_group(group, onebot_call, *, on_start):
            assert group == '100'
            await on_start()
            member.send.assert_awaited_once_with('正在处理先行包下载请求，完成后会回复。')
            await onebot_call('upload_group_file', group_id=100, file='/staged/patch.ypk')
            return '上传成功'

        obj._superpre.send_to_group = AsyncMock(side_effect=send_to_group)
        assert 'QQ 群内' in (await collect(obj.download_superpre(admin)))[0]
        obj._superpre.send_to_group.assert_not_awaited()
        member = event('/下载先行包')
        member.get_sender_id = lambda: '90001'
        member.get_platform_name = admin.get_platform_name
        member.get_self_id = admin.get_self_id
        set_platform_commands(obj, member, ['更新先行包'])
        assert '未开放 /下载先行包' in (await collect(obj.download_superpre(member)))[0]
        obj._superpre.send_to_group.assert_not_awaited()
        member.send.assert_not_awaited()
        set_platform_commands(obj, member, ['下载先行包'])
        assert await collect(obj.download_superpre(member)) == ['上传成功']
        member.bot.call_action.assert_awaited_once_with(
            'upload_group_file', self_id='20002', group_id=100, file='/staged/patch.ypk',
        )

    asyncio.run(run())


@pytest.mark.parametrize('old_default', [True, False])
def test_migrates_only_unmodified_onebot_default_selection_once(plugin_module, tmp_path, old_default):
    class Config(dict):
        save_config = Mock()

    obj = plugin(plugin_module, tmp_path)
    onebot = {
        'mode': '仅开放勾选指令',
        'allowed_commands': list(plugin_module.platform_policy.LEGACY_ONEBOT_DEFAULTS) if old_default else ['战绩'],
    }
    connection = {'platform_ids': ['snow'], 'mode': '仅开放勾选指令', 'allowed_commands': ['战绩']}
    obj.config = Config(
        platform_command_defaults={'aiocqhttp': onebot},
        platform_command_profiles=[connection],
    )
    ev = event()
    ev.get_platform_name = lambda: 'aiocqhttp'

    obj._migrate_superpre_defaults()

    for command in ('更新先行包', '下载先行包'):
        assert obj._command_allowed(ev, command) is old_default
    assert connection['allowed_commands'] == ['战绩']
    allowed = list(plugin_module.platform_policy.LEGACY_ONEBOT_DEFAULTS)
    onebot['allowed_commands'] = allowed
    obj._migrate_superpre_defaults()
    assert onebot['allowed_commands'] == allowed
    assert obj.config.save_config.call_count == int(old_default)


AUTO_RECORD_DRAFT = (
    '战队: KC VS DYG\n时间: 2026.11.28\n规则: 2/3【KOF】\n地点: 100\n'
    '------第一轮------\n红莲(替)  0:0  红莲\n示例 玩家  0:0  鸽子\n'
    '------第二轮------'
)


def score_event(mod, text='20', card='KC-红莲', message_id='score-1', group='100'):
    ev = event(text, group=group, messages=[mod.Plain(text=text)])
    ev.get_platform_name = lambda: 'aiocqhttp'
    ev.get_platform_id = lambda: 'snow'
    ev.get_self_id = lambda: '20001'
    ev.is_at_or_wake_command = False
    ev.message_obj = SimpleNamespace(message_id=message_id, raw_message={
        'post_type': 'message', 'message_type': 'group',
        'message': [{'type': 'text', 'data': {'text': text}}],
        'sender': {'card': card, 'nickname': 'KC-红莲'},
    })
    ev.bot.call_action.return_value = {'messages': [dict(
        time=1, message_id='draft', user_id=30000, raw_message=AUTO_RECORD_DRAFT)]}
    return ev


@pytest.fixture
def score_plugin(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_qq_players_for_teams = AsyncMock(return_value=set())
    obj.db.set_group_auto_record = AsyncMock()
    obj._install_platform_permissions()
    return obj


@pytest.mark.parametrize(('card', 'score', 'expected'), [
    ('KC-红莲', '02', '红莲(替)  0:2  红莲'),
    ('KC 红莲', '12', '红莲(替)  1:2  红莲'),
    ('kc红莲', '21', '红莲(替)  2:1  红莲'),
    ('红莲@DYG', '20', '红莲(替)  0:2  红莲'),
    ('示例 玩家@KC', '2：0', '示例 玩家  2:0  鸽子'),
    ('红莲@KC', '20', '红莲(替)  2:0  红莲'),
    ('红莲@KC', '21指教', '红莲(替)  2:1  红莲'),
    ('红莲@DYG', '21太阳神', '红莲(替)  1:2  红莲'),
    ('KC-红莲', '02 指教', '红莲(替)  0:2  红莲'),
    ('KC-红莲', '12，太阳神', '红莲(替)  1:2  红莲'),
    ('KC-红莲', '2 ： 0太阳神', '红莲(替)  2:0  红莲'),
])
def test_automatic_score_matches_card_before_qq(plugin_module, score_plugin, card, score, expected):
    obj = score_plugin
    obj._auto_record_groups.add('100')
    ev = score_event(plugin_module, score, card)
    obj.db.get_qq_players_for_teams.return_value = {('DYG', '鸽子')}

    assert obj.auto_record_score.custom_filter.filter(ev, {})
    asyncio.run(obj.auto_record_score(ev))

    obj.db.get_qq_players_for_teams.assert_not_awaited()
    ev.stop_event.assert_called_once()
    ev.send.assert_awaited_once()
    draft = ev.send.await_args.args[0]
    assert expected in draft
    assert '太阳神' not in draft and '指教' not in draft
    obj.db.insert_report.assert_not_awaited()


@pytest.mark.parametrize(('players', 'should_record'), [
    ({('DYG', '红莲'), ('KC', '没上场的ID')}, True),
    ({('DYG', '示例 玩家'), ('OTHER', '红莲')}, False),
    ({('KC', '示例 玩家'), ('DYG', '红莲')}, False),
    ({('KC', '红莲'), ('DYG', '红莲')}, False),
])
def test_automatic_score_fallback_uses_qq_and_both_team_sides(plugin_module, score_plugin, players, should_record):
    obj = score_plugin
    obj._auto_record_groups.add('100')
    ev = score_event(plugin_module, card='别的队红莲')
    obj.db.get_qq_players_for_teams.return_value = players
    asyncio.run(obj.auto_record_score(ev))
    obj.db.get_qq_players_for_teams.assert_awaited_once_with('10001', ('KC', 'DYG'))
    if should_record:
        assert '红莲(替)  0:2  红莲' in ev.send.await_args.args[0]
    else:
        ev.send.assert_not_awaited()
        ev.stop_event.assert_not_called()


@pytest.mark.parametrize(('card', 'score', 'expected'), [
    ('示例 玩家', '20', '示例 玩家  2:0  鸽子'),
    ('示例　玩家', '12', '示例 玩家  1:2  鸽子'),
    ('鸽子', '21', '示例 玩家  1:2  鸽子'),
    ('红莲', '20', None),
    ('示例', '20', None),
    ('', '20', None),
])
def test_automatic_score_matches_unbound_card(plugin_module, score_plugin, card, score, expected):
    score_plugin._auto_record_groups.add('100')
    ev = score_event(plugin_module, score, card)

    asyncio.run(score_plugin.auto_record_score(ev))

    score_plugin.db.get_qq_players_for_teams.assert_awaited_once_with('10001', ('KC', 'DYG'))
    score_plugin.db.insert_report.assert_not_awaited()
    if expected:
        ev.send.assert_awaited_once()
        assert expected in ev.send.await_args.args[0]
    else:
        ev.send.assert_not_awaited()
        ev.stop_event.assert_not_called()


@pytest.mark.parametrize(('first_opponent', 'second_row', 'expected'), [
    ('红莲', '示例 玩家  0:0  红莲', None),
    ('对手', '红莲(替)  0:0  鸽子', '红莲(替)  2:0  鸽子'),
])
def test_automatic_score_checks_both_sides_across_rounds(
    plugin_module, score_plugin, first_opponent, second_row, expected,
):
    score_plugin._auto_record_groups.add('100')
    ev = score_event(plugin_module, card='红莲')
    ev.bot.call_action.return_value['messages'][0]['raw_message'] = AUTO_RECORD_DRAFT.replace(
        '红莲(替)  0:0  红莲', f'红莲(替)  0:2  {first_opponent}',
    ) + f'\n{second_row}'

    asyncio.run(score_plugin.auto_record_score(ev))

    if expected:
        ev.send.assert_awaited_once()
        assert expected in ev.send.await_args.args[0]
    else:
        ev.send.assert_not_awaited()


@pytest.mark.parametrize(('bound_player', 'expected'), [
    ('示例 玩家', '示例 玩家  2:0  鸽子'),
    ('没上场的ID', None),
])
def test_automatic_score_uses_qq_binding_before_unbound_card(plugin_module, score_plugin, bound_player, expected):
    score_plugin._auto_record_groups.add('100')
    score_plugin.db.get_qq_players_for_teams.return_value = {('KC', bound_player)}
    ev = score_event(plugin_module, card='鸽子')

    asyncio.run(score_plugin.auto_record_score(ev))

    if expected:
        ev.send.assert_awaited_once()
        assert expected in ev.send.await_args.args[0]
    else:
        ev.send.assert_not_awaited()


@pytest.mark.parametrize('case', [
    'off', 'mixed', 'slash', 'zero', 'multiline', 'reply', 'sticker', 'other', 'private', 'self',
    'long_number', 'fullwidth_number', 'time', 'decimal', 'date', 'extra_score', 'multiline_note', 'zero_note',
])
def test_score_filter_does_not_wake_for_other_messages(plugin_module, score_plugin, case):
    obj = score_plugin
    if case != 'off':
        obj._auto_record_groups.add('100')
    text = {
        'mixed': '我打了20', 'slash': '/20', 'zero': '00', 'multiline': '2\n0',
        'long_number': '2026年', 'fullwidth_number': '21３', 'time': '21:30集合', 'decimal': '21.5',
        'date': '21/12', 'extra_score': '21 02', 'multiline_note': '21\n太阳神', 'zero_note': '00太阳神',
    }.get(case, '20')
    ev = score_event(plugin_module, text)
    if case in {'reply', 'sticker'}:
        ev.message_obj.raw_message['message'].insert(0, {'type': case, 'data': {}})
    if case == 'other':
        ev.get_platform_name = lambda: 'qq_official'
    if case == 'private':
        ev.get_group_id = lambda: ''
    if case == 'self':
        ev.get_sender_id = ev.get_self_id

    assert not obj.auto_record_score.custom_filter.filter(ev, {})
    asyncio.run(obj.auto_record_score(ev))
    ev.bot.call_action.assert_not_awaited()
    ev.send.assert_not_awaited()


def test_group_member_can_change_automatic_record_only_after_save(plugin_module, score_plugin):
    obj = score_plugin
    obj.config['submit_requires_admin'] = True
    obj.db.get_group_home.return_value = None

    async def run():
        on = score_event(plugin_module, '/auto on')
        off = score_event(plugin_module, '/自动记录 off')
        on.get_group.return_value = off.get_group.return_value = None
        assert '已开启' in (await collect(obj.set_auto_record(on)))[0]
        assert obj._auto_record_groups == {'100'}
        obj.db.set_group_auto_record.assert_awaited_once_with('100', True)
        assert not obj.auto_record_score.custom_filter.filter(score_event(plugin_module, group='101'), {})
        obj.db.set_group_auto_record.side_effect = OSError('database offline')
        assert '保存自动记分设置失败' in (await collect(obj.set_auto_record(off)))[0]
        assert obj._auto_record_groups == {'100'}
        obj.db.set_group_auto_record.side_effect = None
        assert '已关闭' in (await collect(obj.set_auto_record(off)))[0]
        assert obj._auto_record_groups == set()
        assert obj.db.set_group_auto_record.await_args.args == ('100', False)
        obj.db.get_group_home.assert_not_awaited()
        obj.db.is_team_admin.assert_not_awaited()
        on.get_group.assert_not_awaited()
        off.get_group.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(('blocked', 'notice'), [
    ('private', '这个要在群里用'), ('banned', '禁用插件功能'),
    ('db', '连不上数据库'), ('platform', None), ('official', None),
])
def test_automatic_record_switch_checks_group_and_platform(plugin_module, score_plugin, blocked, notice):
    obj = score_plugin
    ev = score_event(plugin_module, '/自动记录 on', group='' if blocked == 'private' else '100')
    if blocked == 'banned':
        obj.db.get_group_ban.return_value = True
    if blocked == 'db':
        obj.db_ready = False
    if blocked == 'platform':
        obj.config['platform_command_defaults'] = {'aiocqhttp': {'mode': '全部屏蔽'}}
    if blocked == 'official':
        ev.get_platform_name = lambda: 'qq_official'

    responses = asyncio.run(collect(obj.set_auto_record(ev)))

    if notice:
        assert notice in responses[0]
    else:
        assert responses == []
    obj.db.set_group_auto_record.assert_not_awaited()
    assert not obj._auto_record_groups


@pytest.mark.parametrize('command', ['/auto on', '/自动记录 on', '/AuTo ON', '/AUTOFILL on', 'auto on'])
def test_automatic_record_command_wakes_for_exact_slash_aliases(plugin_module, score_plugin, command):
    obj = score_plugin
    ev = score_event(plugin_module, command)
    obj.config['platform_command_defaults'] = {'aiocqhttp': {'allowed_commands': ['记录']}}
    from astrbot.core.star.star_handler import star_handlers_registry
    handler = next(h for h in star_handlers_registry.handlers if h.handler_name == 'set_auto_record')
    allowed = all(handler_filter.filter(ev, {'wake_prefix': ['!']}) for handler_filter in handler.event_filters)
    assert allowed is (command in {'/auto on', '/自动记录 on', '/AuTo ON'})
    if allowed:
        assert '已开启' in asyncio.run(collect(obj.set_auto_record(ev)))[0]


def test_auto_alias_with_consumed_wake_prefix_and_mixed_case_action(plugin_module, score_plugin):
    ev = score_event(plugin_module, '!AUTO oFf')
    ev.is_at_or_wake_command = True
    ev.get_message_str = lambda: 'AUTO oFf'
    assert plugin_module._message_command(ev, ['!']) == '自动记录'
    assert score_plugin.set_auto_record.custom_filter.filter(ev, {})
    assert '已关闭' in asyncio.run(collect(score_plugin.set_auto_record(ev)))[0]
    score_plugin.db.set_group_auto_record.assert_awaited_once_with('100', False)


@pytest.mark.parametrize('blocked', ['ban', 'platform'])
def test_automatic_record_respects_group_and_platform_permission(plugin_module, score_plugin, blocked):
    obj = score_plugin
    obj._auto_record_groups.add('100')
    if blocked == 'ban':
        obj.db.get_group_ban.return_value = True
    else:
        obj.config['platform_command_profiles'] = [{'platform_ids': ['snow'], 'mode': '全部屏蔽'}]
    ev = score_event(plugin_module)
    asyncio.run(obj.auto_record_score(ev))
    ev.bot.call_action.assert_not_awaited()
    ev.send.assert_not_awaited()


def test_automatic_and_manual_scores_share_a_draft_when_history_lags(plugin_module, score_plugin):
    obj = score_plugin
    obj._auto_record_groups.add('100')
    automatic = score_event(plugin_module)
    manual = score_event(plugin_module, '/记录 "示例 玩家" 21', message_id='manual')
    other_side = score_event(plugin_module, '21', 'DYG红莲', message_id='score-2')
    other_side.bot = automatic.bot
    manual.bot = automatic.bot
    obj.db.get_qq_players_for_teams.return_value = {('KC', '示例 玩家')}

    async def run():
        sending, release = asyncio.Event(), asyncio.Event()

        async def send(_):
            sending.set()
            await release.wait()

        automatic.send.side_effect = send
        first = asyncio.create_task(obj.auto_record_score(automatic))
        await asyncio.wait_for(sending.wait(), timeout=2)
        second = asyncio.create_task(collect(obj.record_cmd(manual)))
        await asyncio.sleep(0)
        assert automatic.bot.call_action.await_count == 1
        release.set()
        await asyncio.gather(first, second)
        assert '红莲(替)  2:0  红莲' in manual.send.await_args.args[0]
        assert '示例 玩家  2:1  鸽子' in manual.send.await_args.args[0]
        # History has caught up to the first bot update only.
        automatic.bot.call_action.return_value['messages'].append(dict(
            time=2, message_id='reply-1', user_id=20001, raw_message=automatic.send.await_args.args[0]))
        assert '示例 玩家  2:1  鸽子' in await obj._read_latest_report(other_side)
        await obj.auto_record_score(other_side)
        other_side.send.assert_not_awaited()
        obj.db.get_qq_players_for_teams.assert_not_awaited()

        # A newer report sent by a participant replaces the pending bot updates.
        automatic.bot.call_action.return_value['messages'].append(dict(
            time=3, message_id='new-draft', user_id=30000, raw_message=AUTO_RECORD_DRAFT))
        await obj.auto_record_score(automatic)
        automatic.send.assert_awaited_once()  # retry of the same QQ message
        await obj.auto_record_score(other_side)
        assert '红莲(替)  1:2  红莲' in other_side.send.await_args.args[0]
        assert '示例 玩家  0:0  鸽子' in other_side.send.await_args.args[0]

    asyncio.run(run())


@pytest.fixture
def callback_setup(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_official_identity = AsyncMock(return_value=None)
    obj._get_onebot_call_all().clock = lambda: 0
    obj._get_waiting_queues().clock = lambda: 0
    source = SimpleNamespace(appid='app-A', meta=lambda: SimpleNamespace(name='qq_official', id='official-A'),
        client=SimpleNamespace(intents=0, _connection=None, api=SimpleNamespace(
            on_interaction_result=AsyncMock(return_value={}), post_group_message=AsyncMock())))
    async def call(action, **kwargs):
        return {'user_id': 90001} if action == 'get_login_info' else {'message_id': 77}
    bot = SimpleNamespace(call_action=AsyncMock(side_effect=call))
    target = SimpleNamespace(meta=lambda: SimpleNamespace(name='aiocqhttp', id='snow-A'), get_client=lambda: bot)
    platforms = {'official-A': source, 'snow-A': target}
    obj.context = SimpleNamespace(get_platform_inst=platforms.get,
        platform_manager=SimpleNamespace(platform_insts=list(platforms.values())))
    row = dict(official_platform_id='official-A', official_group_openid='group-openid',
        onebot_platform_id='snow-A', onebot_self_id='90001', onebot_group_id='100001', enabled=True)
    obj.config['official_queue_call_all_routes'] = [row]
    obj._sync_queue_callbacks()
    def payload(id='interaction-1'):
        return dict(id=id, event_id='INTERACTION_CREATE:outer-id', application_id='app-A', type=11,
            scene='group', chat_type=1, group_openid='group-openid', group_member_openid='member-openid',
            data={'type': 11, 'resolved': {'button_id': 'call_all',
                  'button_data': plugin_module.callback_identity.__globals__['CALL_ALL_CALLBACK']}})
    return obj, source, bot, row, payload


@pytest.mark.parametrize('stamp', [1797912306, '1797912306000', '2026-12-22T04:05:06Z'])
def test_callback_uses_clicker_card_and_qq_timestamp_before_ack_and_lookup(callback_setup, stamp):
    obj, source, bot, _, payload = callback_setup
    obj.db.get_official_identity.return_value = dict(qq_id='54321', name='角色ID')
    service = obj._get_onebot_call_all()
    now = [1797912308]
    service.clock = lambda: now[0]
    async def call(action, **kwargs):
        if action == 'get_login_info':
            return {'user_id': 90001}
        if action == 'get_group_member_info':
            now[0] += 1
            return dict(status='ok', retcode=0, data=dict(
                user_id=54321, group_id=100001, card='KC-红莲', nickname='QQ昵称'))
        return {'message_id': 77}
    bot.call_action.side_effect = call

    async def run():
        click = payload()
        click['timestamp'] = stamp
        click['data']['resolved']['user_id'] = '88888'
        await source.client.on_interaction_create(click)
        obj.db.get_official_identity.assert_awaited_once_with('app-A', 'member-openid')
        bot.call_action.assert_any_await('get_group_member_info', self_id=90001, group_id=100001,
                                         user_id=54321, no_cache=True)
        message = bot.call_action.await_args.kwargs['message']
        assert [part['type'] for part in message] == ['at', 'text']
        text = message[1]['data']['text']
        assert text.splitlines()[-1] == 'KC-红莲 2026-12-22 12:05:06'
        assert not any(value in text for value in ('角色ID', 'QQ昵称', '54321', 'member-openid'))
        assert service.remaining(('snow-A','90001','100001')) == 1800
        await source.client.on_interaction_create(click)
        await source.client.on_interaction_create(payload('cooldown'))
        assert obj.db.get_official_identity.await_count == 1
        assert [c.args[0] for c in bot.call_action.await_args_list] == [
            'get_login_info','get_group_member_info','send_group_msg','get_login_info','send_group_msg']
        assert '冷却中' in bot.call_action.await_args.kwargs['message'][0]['data']['text']
    asyncio.run(run())


@pytest.mark.parametrize('api_type', ['legacy', 'service', 'official_member'])
def test_callback_official_plus_fallback_for_unbound_clicker(callback_setup, api_type):
    obj, source, bot, _, payload = callback_setup
    direct = api_type == 'official_member'
    api = SimpleNamespace(resolve_qq=AsyncMock(return_value=None if direct else '12345'),
                          get_group_member=AsyncMock(return_value={'ok': True, 'data': {'member_nickname': '名片'}}))
    if api_type == 'legacy':
        obj.context.get_registered_star = Mock(return_value=SimpleNamespace(
            activated=True, star_cls=SimpleNamespace(public_api=api)))
    else:
        obj.context.service = SimpleNamespace(require=AsyncMock(return_value=api))
    async def call(action, **kwargs):
        if action == 'get_login_info':
            return {'user_id': 90001}
        if action == 'get_group_member_info':
            return {'user_id': 12345, 'card': ' ', 'nickname': 'QQ昵称'}
        return {'message_id': 77}
    bot.call_action.side_effect = call
    asyncio.run(source.client.on_interaction_create(payload()))
    api.resolve_qq.assert_awaited_once_with('app-A', 'member-openid')
    text = bot.call_action.await_args.kwargs['message'][1]['data']['text']
    if direct:
        api.get_group_member.assert_awaited_once_with('app-A', 'group-openid', 'member-openid')
        assert text.splitlines()[-1] == '名片 1970-01-01 08:00:00'
    else:
        api.get_group_member.assert_not_awaited()
        assert text.splitlines()[-1] == 'QQ昵称 1970-01-01 08:00:00'


@pytest.mark.parametrize('failure', ['timeout', 'wrong_user', 'wrong_group', 'denied'])
def test_callback_falls_back_to_same_room_nickname_and_time_before_ack(callback_setup, failure):
    obj, source, bot, _, payload = callback_setup
    obj.db.get_official_identity.return_value = dict(qq_id='54321', name='角色')
    service = obj._get_onebot_call_all()
    async def ack(**kwargs):
        service.clock = lambda: 20
        return {}
    source.client.api.on_interaction_result.side_effect = ack
    async def call(action, **kwargs):
        if action == 'get_login_info':
            return {'user_id': 90001}
        if action == 'get_group_member_info':
            if failure == 'timeout':
                raise TimeoutError()
            return dict(user_id=99999 if failure == 'wrong_user' else 54321,
                        group_id=12345 if failure == 'wrong_group' else 100001,
                        retcode=1 if failure == 'denied' else 0, card='别人的群名片')
        return {'message_id': 77}
    bot.call_action.side_effect = call
    async def run():
        queues = obj._get_waiting_queues()
        queues.send = AsyncMock(return_value={'id':'panel'})
        for group, nick in [('group-openid', '本群名片'), ('other', '其他群名片')]:
            await queues.execute(('official-A','app-A',group),'等车','','member-openid',nick,'m')
        await source.client.on_interaction_create(dict(payload(), timestamp='bad'))
        text = bot.call_action.await_args.kwargs['message'][1]['data']['text']
        assert text.splitlines()[-1] == '本群名片 1970-01-01 08:00:00'
        assert '其他群名片' not in text and '别人的群名片' not in text
    asyncio.run(run())


@pytest.mark.parametrize('change', ['closed', 'ban', 'mapping'])
def test_callback_rechecks_destination_and_hours_after_nickname_lookup(callback_setup, change):
    obj, source, bot, route, payload = callback_setup
    obj.db.get_official_identity.return_value = {'qq_id':'54321'}
    service = obj._get_onebot_call_all()
    service.clock = lambda: 16 * 3600 - 1
    async def call(action, **kwargs):
        if action == 'get_login_info':
            return {'user_id':90001}
        if action == 'get_group_member_info':
            if change == 'closed':
                service.clock = lambda: 16 * 3600
            elif change == 'ban':
                obj.db.get_group_ban.return_value = True
            else:
                route['onebot_group_id'] = '88888'
            return {'card': '群名片'}
        return {'message_id': 77}
    bot.call_action.side_effect = call
    asyncio.run(source.client.on_interaction_create(payload()))
    sent = [c.kwargs['message'] for c in bot.call_action.await_args_list if c.args[0] == 'send_group_msg']
    if change == 'closed':
        assert len(sent) == 1 and sent[0][0]['type'] == 'text'
        assert '开放时段' in sent[0][0]['data']['text']
    else:
        assert not sent
    assert service.remaining(('snow-A', '90001', '100001')) == 0


def test_callback_button_sends_via_onebot_without_user_message_and_shares_command_cooldown(callback_setup):
    obj, source, bot, _, payload = callback_setup
    async def run():
        await source.client.on_interaction_create(payload())
        source.client.api.on_interaction_result.assert_awaited_once_with(interaction_id='interaction-1', code=0)
        source.client.api.post_group_message.assert_not_awaited()
        assert [c.args[0] for c in bot.call_action.await_args_list] == ['get_login_info', 'send_group_msg']
        message = bot.call_action.await_args.kwargs['message']
        assert message[0] == {'type': 'at', 'data': {'qq': 'all'}}
        assert message[1]['data']['text'].splitlines()[-1] == '未获取到群昵称 1970-01-01 08:00:00'
        assert 'member-openid' not in message[1]['data']['text']
        assert bot.call_action.await_args.kwargs['group_id'] == 100001
        await source.client.on_interaction_create(payload('interaction-2'))
        assert source.client.api.on_interaction_result.await_args.kwargs['code'] == 0
        assert bot.call_action.await_count == 4
        assert '冷却中' in bot.call_action.await_args.kwargs['message'][0]['data']['text']
        ev = event('/呼叫全体', group='100001')
        ev.get_platform_name = lambda: 'aiocqhttp'
        ev.get_platform_id = lambda: 'snow-A'
        ev.get_self_id = lambda: '90001'
        ev.message_obj = SimpleNamespace(message_id='manual-new')
        ev.bot = bot
        await obj.official_queue_cmd(ev)
        assert '冷却中' in ev.send.await_args.args[0]
        assert bot.call_action.await_count == 4
        obj._onebot_call_all = None
        obj._get_onebot_call_all().clock = lambda: 0
        await source.client.on_interaction_create(payload('after-restart'))
        assert source.client.api.on_interaction_result.await_args.kwargs['code'] == 0
        assert bot.call_action.await_count == 6
    asyncio.run(run())


@pytest.mark.parametrize('reply', ['', ' \r\n', None, '{}', '{"code":0}', {'code':'0'}])
def test_callback_sdk_successful_empty_ack_continues_to_onebot_and_shared_cooldown(callback_setup, reply):
    obj, source, bot, _, payload = callback_setup
    source.client.api.on_interaction_result.return_value = reply
    async def run():
        await source.client.on_interaction_create(payload())
        assert [c.args[0] for c in bot.call_action.await_args_list] == ['get_login_info','send_group_msg']
        assert bot.call_action.await_args.kwargs['message'][0] == {'type':'at','data':{'qq':'all'}}
        assert obj._get_onebot_call_all().remaining(('snow-A','90001','100001')) > 0
        await source.client.on_interaction_create(payload('second-click'))
        assert bot.call_action.await_count == 4
        assert source.client.api.on_interaction_result.await_args.kwargs['code'] == 0
        assert bot.call_action.await_args.kwargs['message'][0]['type'] == 'text'
    asyncio.run(run())


def test_callback_retries_need_new_interaction_and_failures_never_start_cooldown(callback_setup):
    obj, source, bot, _, payload = callback_setup
    attempts = [0]
    async def call(action, **kwargs):
        if action == 'get_login_info':
            return {'user_id': 90001}
        if kwargs['message'][0]['type'] == 'at':
            attempts[0] += 1
            if attempts[0] == 1:
                raise TimeoutError()
        return {'message_id': 77}
    bot.call_action.side_effect = call
    async def run():
        await source.client.on_interaction_create(payload())
        assert obj._get_onebot_call_all().remaining(('snow-A','90001','100001')) == 0
        assert '未进入冷却' in bot.call_action.await_args.kwargs['message'][0]['data']['text']
        await source.client.on_interaction_create(payload())
        assert attempts[0] == 1
        source.client.api.on_interaction_result.assert_awaited_once()
        await source.client.on_interaction_create(payload('new-click'))
        assert attempts[0] == 2
        assert obj._get_onebot_call_all().remaining(('snow-A','90001','100001')) > 0
    asyncio.run(run())


@pytest.mark.parametrize('condition', ['missing', 'duplicate', 'disabled_route', 'wrong_source', 'wrong_appid',
    'private', 'invalid_member', 'official_denied', 'onebot_denied', 'disabled', 'db', 'banned_source',
    'banned_target', 'wrong_account', 'ack_timeout', 'ack_error', 'wrong_target_adapter'])
def test_callback_invalid_mapping_permissions_or_transport_cannot_send_all(callback_setup, condition):
    obj, source, bot, row, payload = callback_setup
    data = payload()
    if condition == 'missing': obj.config['official_queue_call_all_routes'] = []
    elif condition == 'duplicate': obj.config['official_queue_call_all_routes'].append(dict(row))
    elif condition == 'disabled_route': row['enabled'] = False
    elif condition == 'wrong_source': row['official_platform_id'] = 'other-connection'
    elif condition == 'wrong_appid': data['application_id'] = 'other-app'
    elif condition == 'private': data.update(scene='c2c', chat_type=2)
    elif condition == 'invalid_member': data.pop('group_member_openid')
    elif condition == 'official_denied': obj.config['platform_command_defaults'] = {'qq_official': {'mode':'全部屏蔽'}}
    elif condition == 'onebot_denied': obj.config['platform_command_defaults'] = {'aiocqhttp': {'mode':'全部屏蔽'}}
    elif condition == 'disabled': obj.config['official_queue_enabled'] = False
    elif condition == 'db': obj.db_ready = False
    elif condition.startswith('banned_'):
        obj.db.get_group_ban.side_effect = lambda gid: gid == ('group-openid' if condition == 'banned_source' else '100001')
    elif condition == 'wrong_account': bot.call_action.side_effect = lambda *a,**k: {'user_id':11111}
    elif condition == 'ack_timeout': source.client.api.on_interaction_result.side_effect = TimeoutError()
    elif condition == 'ack_error': source.client.api.on_interaction_result.return_value = {'code':630003}
    elif condition == 'wrong_target_adapter': row['onebot_platform_id'] = 'official-A'
    asyncio.run(source.client.on_interaction_create(data))
    assert not any(c.args[0] == 'send_group_msg' for c in bot.call_action.await_args_list)
    service = getattr(obj, '_onebot_call_all', None)
    assert not service or service.remaining(('snow-A','90001','100001')) == 0


def test_parallel_callback_clicks_only_send_one_all_mention(callback_setup):
    obj, source, bot, _, payload = callback_setup
    async def run():
        await asyncio.gather(*(source.client.on_interaction_create(payload('click-'+str(i))) for i in range(5)))
        sent = [c.kwargs['message'] for c in bot.call_action.await_args_list if c.args[0] == 'send_group_msg']
        assert sum(m[0]['type'] == 'at' for m in sent) == 1
        assert sum(m[0]['type'] == 'text' and '冷却中' in m[0]['data']['text'] for m in sent) == 4
        assert obj._get_onebot_call_all().remaining(('snow-A','90001','100001')) > 0
    asyncio.run(run())


def test_callback_cooldown_hides_button_in_subsequent_official_panels(callback_setup, plugin_module):
    obj, source, _, row, payload = callback_setup
    source.client.api.post_group_message.return_value = {'id': 'panel-id'}
    queue = importlib.import_module(plugin_module.WaitingQueues.__module__)
    async def run():
        await source.client.on_interaction_create(payload())
        original = queue.keyboard()
        await obj._send_waiting_message(('official-A','app-A','group-openid'), 'panel', original, {})
        buttons = source.client.api.post_group_message.await_args.kwargs['keyboard']['content']['rows']
        assert [len(r['buttons']) for r in buttons] == [3,3]
        assert not any(b['id']=='call_all' for r in buttons for b in r['buttons'])
        assert any(b['id']=='call_all' for r in original['content']['rows'] for b in r['buttons'])
        room = obj._get_onebot_call_all().state['rooms'][obj._onebot_call_all.key(('snow-A','90001','100001'))]
        room['until'] = 0
        await obj._send_waiting_message(('official-A','app-A','group-openid'), 'panel', original, {})
        rows = source.client.api.post_group_message.await_args.kwargs['keyboard']['content']['rows']
        assert rows[-1]['buttons'][0]['id'] == 'call_all'
    asyncio.run(run())


@pytest.mark.parametrize('boundary', ['opening_during_ack', 'closing_during_login'])
def test_callback_respects_open_hours_on_both_sides_of_target_verification(callback_setup, boundary):
    obj, source, bot, _, payload = callback_setup
    opening = boundary == 'opening_during_ack'
    now = [-1 if opening else 16 * 3600 - 1]
    service = obj._get_onebot_call_all()
    service.clock = lambda: now[0]

    async def ack(**kwargs):
        if opening:
            now[0] = 0
        return {}

    async def call(action, **kwargs):
        if action == 'get_login_info':
            if not opening:
                now[0] = 16 * 3600
            return {'user_id': 90001}
        assert kwargs['message'][0]['type'] == 'text'
        assert '北京时间 08:00–24:00' in kwargs['message'][0]['data']['text']
        return {'message_id': 77}

    source.client.api.on_interaction_result.side_effect = ack
    bot.call_action.side_effect = call
    asyncio.run(source.client.on_interaction_create(payload()))
    source.client.api.on_interaction_result.assert_awaited_once_with(interaction_id='interaction-1', code=0)
    assert [c.args[0] for c in bot.call_action.await_args_list] == ['get_login_info', 'send_group_msg']
    assert service.remaining(('snow-A', '90001', '100001')) == 0


@pytest.mark.parametrize('change', ['route', 'target_permission', 'source_permission', 'ban', 'disabled'])
def test_callback_rechecks_authorization_after_login_before_sending(callback_setup, change):
    obj, source, bot, row, payload = callback_setup
    async def call(action, **kwargs):
        assert action == 'get_login_info'
        if change == 'route': row['onebot_group_id'] = '999999'
        elif change == 'target_permission': obj.config['platform_command_defaults'] = {'aiocqhttp': {'mode':'全部屏蔽'}}
        elif change == 'source_permission': obj.config['platform_command_defaults'] = {'qq_official': {'mode':'全部屏蔽'}}
        elif change == 'ban': obj.db.get_group_ban.return_value = True
        elif change == 'disabled': obj.config['official_queue_enabled'] = False
        return {'user_id':90001}
    bot.call_action.side_effect = call
    asyncio.run(source.client.on_interaction_create(payload()))
    bot.call_action.assert_awaited_once()
    assert obj._get_onebot_call_all().remaining(('snow-A','90001','100001')) == 0


def test_callback_cooldown_reply_has_exact_remaining_time_and_does_not_extend_cooldown(callback_setup):
    obj, source, bot, _, payload = callback_setup
    service = obj._get_onebot_call_all()
    now = [1000]
    service.clock = lambda: now[0]
    scope = ('snow-A','90001','100001')
    async def run():
        await source.client.on_interaction_create(payload())
        room = service.state['rooms'][service.key(scope)]
        assert room['until'] == 2800
        now[0] = 1688
        await source.client.on_interaction_create(payload('cooldown-click'))
        source.client.api.on_interaction_result.assert_awaited_with(interaction_id='cooldown-click',code=0)
        bot.call_action.assert_awaited_with('send_group_msg', self_id=90001, group_id=100001,
            message=[{'type':'text','data':{'text':'呼叫全体冷却中，还需18分32秒喵。'}}])
        assert room['until'] == 2800
        assert sum(c.args[0]=='send_group_msg' and c.kwargs['message'][0]['type']=='at'
                   for c in bot.call_action.await_args_list) == 1
        count = bot.call_action.await_count
        await source.client.on_interaction_create(payload('cooldown-click'))
        assert bot.call_action.await_count == count
    asyncio.run(run())


@pytest.mark.parametrize('condition', ['banned', 'wrong_account', 'revoked', 'mapping_changed', 'reply_timeout'])
def test_callback_cooldown_reply_keeps_target_checks_and_never_retries_all(callback_setup, condition):
    obj, source, bot, row, payload = callback_setup
    service = obj._get_onebot_call_all()
    scope = ('snow-A','90001','100001')
    async def run():
        await source.client.on_interaction_create(payload())
        until = service.state['rooms'][service.key(scope)]['until']
        bot.call_action.reset_mock()
        async def call(action,**kwargs):
            if action == 'get_login_info':
                if condition == 'revoked': obj.config['platform_command_defaults'] = {'aiocqhttp':{'mode':'全部屏蔽'}}
                if condition == 'mapping_changed': row['onebot_group_id'] = '999999'
                return {'user_id':11111 if condition=='wrong_account' else 90001}
            if condition == 'reply_timeout': raise TimeoutError()
            raise AssertionError('invalid cooldown target must not send a message')
        bot.call_action.side_effect = call
        if condition == 'banned': obj.db.get_group_ban.return_value = True
        await source.client.on_interaction_create(payload('cooldown-click'))
        assert service.state['rooms'][service.key(scope)]['until'] == until
        if condition != 'reply_timeout':
            assert not any(c.args[0]=='send_group_msg' for c in bot.call_action.await_args_list)
        else:
            assert bot.call_action.await_args.kwargs['message'][0]['type']=='text'
            count = bot.call_action.await_count
            await source.client.on_interaction_create(payload('cooldown-click'))
            assert bot.call_action.await_count == count
    asyncio.run(run())


def test_callback_cooldown_expiring_during_login_only_reports_expiry(callback_setup):
    obj, source, bot, _, payload = callback_setup
    service = obj._get_onebot_call_all()
    now = [1000]
    service.clock = lambda: now[0]
    async def run():
        await source.client.on_interaction_create(payload())
        now[0] = 2799
        async def call(action,**kwargs):
            if action == 'get_login_info':
                now[0] = 2801
                return {'user_id':90001}
            assert kwargs['message'][0]['type']=='text'
            assert '冷却已结束' in kwargs['message'][0]['data']['text']
            return {'message_id':88}
        bot.call_action.side_effect = call
        await source.client.on_interaction_create(payload('last-second'))
        assert sum(c.args[0]=='send_group_msg' and c.kwargs['message'][0]['type']=='at'
                   for c in bot.call_action.await_args_list) == 1
        assert service.state['rooms'][service.key(('snow-A','90001','100001'))]['until']==2800
    asyncio.run(run())


def test_callback_cooldown_expiring_while_acknowledging_does_not_call_all(callback_setup):
    obj, source, bot, _, payload = callback_setup
    service = obj._get_onebot_call_all()
    now = [1000]
    service.clock = lambda: now[0]
    async def run():
        await source.client.on_interaction_create(payload())
        now[0] = 2799
        async def ack(**kwargs):
            now[0] = 2801
            return {}
        source.client.api.on_interaction_result.side_effect = ack
        await source.client.on_interaction_create(payload('expires-during-ack'))
        assert '冷却已结束' in bot.call_action.await_args.kwargs['message'][0]['data']['text']
        assert sum(c.args[0]=='send_group_msg' and c.kwargs['message'][0]['type']=='at'
                   for c in bot.call_action.await_args_list) == 1
        assert service.state['rooms'][service.key(('snow-A','90001','100001'))]['until']==2800
    asyncio.run(run())


def ranking_with_llm(mod, tmp_path, text='/排行 七月'):
    obj = plugin(mod, tmp_path)
    obj.config['ranking_image'] = False
    obj.config['ai_persona_id'] = 'plugin-persona'
    obj.db.get_group_home.return_value = 'a队'
    obj.db.get_player_ranking = AsyncMock(return_value=[{
        'player': '云玩家', 'wins': 8, 'losses': 2, 'draws': 1, 'total': 11,
        'points': 6.4, 'raid_points': 4, 'total_points': 10.4,
        'friendship': 3, 'wushuang': 1, 'hold': 3, 'first_round': 0, 'raid_success': 1,
        'qq_id': 'PRIVATE_QQ', 'internal_id': 'PRIVATE_ROW',
    }])
    obj.db.get_settlement = AsyncMock(return_value={})
    obj.db.get_home_team_record = AsyncMock(return_value={
        'wins': 8, 'losses': 2, 'total': 11, 'win_rate': 80, 'total_points': 10.4})
    obj.db.get_home_team_vs_opponents = AsyncMock(return_value=[{
        'opponent': 'b队', 'wins': 3, 'losses': 1, 'total': 4, 'win_rate': 75,
        'raid_points': 1, 'internal_id': 'PRIVATE_ROW'}])
    obj.context = SimpleNamespace(
        get_current_chat_provider_id=AsyncMock(return_value='chat-selected'),
        llm_generate=AsyncMock(return_value=SimpleNamespace(completion_text='云玩家表现稳健，继续积累对局喵。')),
        conversation_manager=SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value='conversation-a'),
            get_conversation=AsyncMock(return_value=SimpleNamespace(
                persona_id='persona-a', history='PRIVATE_HISTORY'))),
        persona_manager=SimpleNamespace(
            get_persona_v3_by_id=Mock(return_value={'prompt': '你是插件统一的解说员。'}),
            resolve_selected_persona=AsyncMock()),
        get_config=Mock(return_value={'provider_settings': {'default_personality': 'persona-default'}}),
    )
    ev = event(text)
    ev.unified_msg_origin = 'onebot-a:GroupMessage:100'
    ev.get_platform_name = lambda: 'aiocqhttp'
    return obj, ev


@pytest.mark.parametrize('text,scope,query', [
    ('/排行 七月', '本队个人榜', 'player'), ('/战报排行 七月', '本队个人榜', 'player'),
    ('/排行 全部 七月', '全战队个人榜', 'player'), ('/排行 所有 七月', '全战队个人榜', 'player'),
    ('/排行 队伍 七月', '队伍对战记录', 'team'), ('/排行 战队 七月', '队伍对战记录', 'team'),
    ('/排行 队 七月', '队伍对战记录', 'team')])
def test_ranking_sends_primary_result_before_commentary_using_same_scope_and_month(plugin_module, tmp_path, text, scope, query):
    obj, ev = ranking_with_llm(plugin_module, tmp_path, text)
    async def scenario():
        handler = obj.ranking(ev)
        first = await anext(handler)
        assert '排行点评' not in first
        assert '云玩家' in first if query == 'player' else 'b队' in first
        obj.context.llm_generate.assert_not_awaited()
        second = await anext(handler)
        assert second == '云玩家表现稳健，继续积累对局喵。'
        with pytest.raises(StopAsyncIteration):
            await anext(handler)
    asyncio.run(scenario())
    call = obj.context.llm_generate.await_args.kwargs
    data = json.loads(call['prompt'].split('\n', 1)[1])
    assert data['范围'] == scope and data['战队'] == 'a队'
    assert (data['统计开始日期'], data['统计结束日期']) == ('2026-07-01', '2026-07-31')
    assert call['chat_provider_id'] == 'chat-selected' and call['contexts'] == []
    assert 'tools' not in call and 'PRIVATE_' not in str(call)
    assert call['system_prompt'] == '你是插件统一的解说员。'
    assert call['prompt'].split('\n', 1)[0] == '请自由点评以下排行，100字以内，用一段话表达，不加标题、不分段：'
    obj.context.get_current_chat_provider_id.assert_awaited_once_with(umo=ev.unified_msg_origin)
    obj.context.persona_manager.get_persona_v3_by_id.assert_called_once_with('plugin-persona')
    obj.context.get_config.assert_not_called()
    obj.context.persona_manager.resolve_selected_persona.assert_not_awaited()
    obj.context.conversation_manager.get_curr_conversation_id.assert_not_awaited()
    if scope == '本队个人榜':
        assert data['榜单'] == plugin_module.stats.build_ranking_cells(obj.db.get_player_ranking.return_value)
        assert data['战队战绩面板'] == [list(item) for item in
            plugin_module.stats.build_team_panel(obj.db.get_home_team_record.return_value)]
        obj.db.get_player_ranking.assert_awaited_once_with('a队', '2026-07-01', '2026-07-31', 1, None, team='a队')
    elif scope == '全战队个人榜':
        assert data['战队战绩面板'] is None
        obj.db.get_settlement.assert_not_awaited()
        obj.db.get_player_ranking.assert_awaited_once_with('a队', '2026-07-01', '2026-07-31', 1, 10, team=None)
    else:
        assert data['榜单'] == plugin_module.stats.format_home_team_vs('a队', obj.db.get_home_team_vs_opponents.return_value)
        obj.db.get_player_ranking.assert_not_awaited()
        obj.db.get_home_team_vs_opponents.assert_awaited_once_with('a队', '2026-07-01', '2026-07-31')


@pytest.mark.parametrize('image_works', [True, False])
def test_image_ranking_and_text_fallback_each_append_one_commentary(plugin_module, tmp_path, monkeypatch, image_works):
    obj, ev = ranking_with_llm(plugin_module, tmp_path)
    obj.config['ranking_image'] = True
    render = Mock(return_value=tmp_path / 'rank.png', side_effect=None if image_works else OSError('render failed'))
    monkeypatch.setattr(plugin_module.chart, 'make_ranking_image', render)
    results = asyncio.run(collect(obj.ranking(ev)))
    assert render.call_args.kwargs['show_crest'] is False
    assert len(results) == 2 and results[1] == '云玩家表现稳健，继续积累对局喵。'
    assert isinstance(results[0], list) == image_works
    if image_works:
        assert isinstance(results[0][1], plugin_module.Image)
    else:
        assert '云玩家' in results[0]
    obj.context.llm_generate.assert_awaited_once()
    obj.db.get_player_ranking.assert_awaited_once()


@pytest.mark.parametrize('command', ['/排行 七月', '/排行 全部 七月', '/战报排行 七月'])
def test_image_ranking_keeps_astrbot_response_pipeline_and_commentary(plugin_module, tmp_path, monkeypatch, command):
    obj, ev = ranking_with_llm(plugin_module, tmp_path, command)
    obj.config['ranking_image'] = True
    monkeypatch.setattr(plugin_module.chart, 'make_ranking_image', Mock(return_value=tmp_path / 'rank.png'))

    async def run():
        handler = obj.ranking(ev)
        image = await anext(handler)
        assert isinstance(image[1], plugin_module.Image)
        # 图和点评均交给原响应阶段，不能提前停止事件或越过发送装饰器。
        ev.stop_event.assert_not_called()
        ev.send.assert_not_awaited()
        obj.context.llm_generate.assert_not_awaited()
        commentary = await anext(handler)
        assert commentary == '云玩家表现稳健，继续积累对局喵。'
        ev.stop_event.assert_not_called()
        ev.send.assert_not_awaited()
        with pytest.raises(StopAsyncIteration):
            await anext(handler)

    asyncio.run(run())
    obj.context.llm_generate.assert_awaited_once()


def test_image_ranking_keeps_independent_turns_separate(plugin_module, tmp_path, monkeypatch):
    obj, first = ranking_with_llm(plugin_module, tmp_path)
    obj.config['ranking_image'] = True
    monkeypatch.setattr(plugin_module.chart, 'make_ranking_image', Mock(return_value=tmp_path / 'rank.png'))
    second = event('/排行 七月')
    second.unified_msg_origin = first.unified_msg_origin

    async def run():
        result = await asyncio.gather(collect(obj.ranking(first)), collect(obj.ranking(second)))
        assert all(len(chain) == 2 and isinstance(chain[0][1], plugin_module.Image) for chain in result)

    asyncio.run(run())
    for ev in (first, second):
        ev.stop_event.assert_not_called()
        ev.send.assert_not_awaited()
    assert obj.context.llm_generate.await_count == 2


def test_commentary_covers_all_visible_rows_for_image_and_text(plugin_module, tmp_path, monkeypatch):
    obj, ev = ranking_with_llm(plugin_module, tmp_path, '/排行 全部')
    base = obj.db.get_player_ranking.return_value[0]
    rows = [dict(base, player=f'示例选手{i}') for i in range(50)]
    obj.db.get_player_ranking.return_value = rows
    obj.config.update(ranking_image=True, ranking_limit=50, ranking_image_max_rows=2)
    monkeypatch.setattr(plugin_module.chart, 'make_ranking_image', Mock(return_value=tmp_path / 'rank.png'))
    asyncio.run(collect(obj.ranking(ev)))
    data = json.loads(obj.context.llm_generate.await_args.kwargs['prompt'].split('\n', 1)[1])
    assert data['本次榜单条目数'] == 2
    assert len(data['榜单']) == 3 and '示例选手2' not in str(data)
    obj.config['ranking_image'] = False
    obj.context.llm_generate.reset_mock()
    results = asyncio.run(collect(obj.ranking(ev)))
    data = json.loads(obj.context.llm_generate.await_args.kwargs['prompt'].split('\n', 1)[1])
    assert '示例选手49' in results[0]
    assert data['本次榜单条目数'] == 50
    assert len(data['榜单']) == 51 and '示例选手49' in str(data)


def test_commentary_uses_displayed_ties_points_and_settlement_bonus(plugin_module, tmp_path):
    obj, ev = ranking_with_llm(plugin_module, tmp_path)
    first = obj.db.get_player_ranking.return_value[0]
    obj.db.get_player_ranking.return_value.append(dict(first, player='萌新'))
    obj.db.get_settlement.return_value = {'云玩家': 30, '萌新': 30}
    results = asyncio.run(collect(obj.ranking(ev)))
    data = json.loads(obj.context.llm_generate.await_args.kwargs['prompt'].split('\n', 1)[1])
    cells = data['榜单']
    assert cells[0][-1] == '奖金' and cells[1][0] == cells[2][0] == 1
    assert cells[1][2:4] == ['10.4', '6.4'] and cells[1][-1] == '30'
    assert '奖金' in results[0]


@pytest.mark.parametrize('reason', ['disabled', 'empty_players', 'empty_opponents', 'query_error', 'unbound', 'banned'])
def test_unavailable_or_disabled_rankings_do_not_call_llm(plugin_module, tmp_path, reason):
    obj, ev = ranking_with_llm(plugin_module, tmp_path)
    if reason == 'disabled':
        obj.config['ranking_ai_comment'] = False
    elif reason == 'empty_players':
        obj.db.get_player_ranking.return_value = []
    elif reason == 'empty_opponents':
        ev.get_message_str = lambda: '/排行 队伍'
        obj.db.get_home_team_vs_opponents.return_value = []
    elif reason == 'query_error':
        obj.db.get_player_ranking.side_effect = OSError('db unavailable')
    elif reason == 'unbound':
        obj.db.get_group_home.return_value = None
    else:
        obj.db.get_group_ban.return_value = True
    results = asyncio.run(collect(obj.ranking(ev)))
    assert len(results) == 1
    obj.context.get_current_chat_provider_id.assert_not_awaited()
    obj.context.llm_generate.assert_not_awaited()


@pytest.mark.parametrize('failure', ['provider', 'timeout', 'generate', 'blank', 'none'])
def test_llm_errors_do_not_turn_successful_ranking_into_query_failure(plugin_module, tmp_path, failure):
    obj, ev = ranking_with_llm(plugin_module, tmp_path)
    if failure == 'provider':
        obj.context.get_current_chat_provider_id.side_effect = ValueError('Provider not found')
    elif failure == 'timeout':
        obj.context.llm_generate.side_effect = TimeoutError()
    elif failure == 'generate':
        obj.context.llm_generate.side_effect = RuntimeError('generation failed')
    else:
        obj.context.llm_generate.return_value.completion_text = '  ' if failure == 'blank' else None
    results = asyncio.run(collect(obj.ranking(ev)))
    assert len(results) == 2 and '云玩家' in results[0]
    assert '点评' in results[1] and all('查询出错' not in part for part in results)
    obj.db.get_player_ranking.assert_awaited_once()
    assert obj.context.llm_generate.await_count <= 1


def test_plugin_persona_does_not_read_global_or_session_overrides(plugin_module, tmp_path):
    obj, ev = ranking_with_llm(plugin_module, tmp_path)
    obj.context.conversation_manager.get_curr_conversation_id.return_value = None
    obj.context.persona_manager.get_persona_v3_by_id.return_value = {'prompt': '你是默认解说员。'}
    asyncio.run(collect(obj.ranking(ev)))
    obj.context.conversation_manager.get_conversation.assert_not_awaited()
    obj.context.persona_manager.resolve_selected_persona.assert_not_awaited()
    obj.context.get_config.assert_not_called()
    obj.context.conversation_manager.get_curr_conversation_id.assert_not_awaited()
    assert '你是默认解说员。' in obj.context.llm_generate.await_args.kwargs['system_prompt']


def test_empty_persona_prompt_silently_skips_commentary(plugin_module, tmp_path):
    obj, ev = ranking_with_llm(plugin_module, tmp_path)
    obj.context.persona_manager.get_persona_v3_by_id.return_value = {'prompt': ''}
    results = asyncio.run(collect(obj.ranking(ev)))
    assert len(results) == 1 and '云玩家' in results[0]
    obj.context.llm_generate.assert_not_awaited()
    obj.context.get_current_chat_provider_id.assert_not_awaited()


def test_cancelled_commentary_does_not_retry_or_repeat_ranking(plugin_module, tmp_path):
    obj, ev = ranking_with_llm(plugin_module, tmp_path)
    started = asyncio.Event()
    async def pending(**kwargs):
        started.set()
        await asyncio.Future()
    obj.context.llm_generate.side_effect = pending
    async def scenario():
        handler = obj.ranking(ev)
        assert '云玩家' in await anext(handler)
        task = asyncio.create_task(anext(handler))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        obj.context.llm_generate.assert_awaited_once()
        obj.db.get_player_ranking.assert_awaited_once()
    asyncio.run(scenario())


def test_commentary_deadline_cancels_slow_model_after_ranking_is_already_available(plugin_module, tmp_path, monkeypatch):
    obj, ev = ranking_with_llm(plugin_module, tmp_path)
    cancelled = asyncio.Event()
    async def pending(**kwargs):
        try:
            await asyncio.Future()
        finally:
            cancelled.set()
    obj.context.llm_generate.side_effect = pending
    real_wait_for = asyncio.wait_for
    async def quick_deadline(awaitable, timeout):
        assert timeout == 30
        return await real_wait_for(awaitable, 0.01)
    monkeypatch.setattr(plugin_module.asyncio, 'wait_for', quick_deadline)
    results = asyncio.run(collect(obj.ranking(ev)))
    assert '云玩家' in results[0] and '点评这次没赶上' in results[1]
    assert cancelled.is_set()


def test_commentary_without_persona_api_silently_skips(plugin_module, tmp_path):
    obj, ev = ranking_with_llm(plugin_module, tmp_path)
    del obj.context.persona_manager
    results = asyncio.run(collect(obj.ranking(ev)))
    assert len(results) == 1 and '云玩家' in results[0]
    obj.context.llm_generate.assert_not_awaited()
    obj.context.get_current_chat_provider_id.assert_not_awaited()


@pytest.mark.parametrize('configured', ['plugin-persona', '  plugin-persona  ', 'default'])
def test_commentary_uses_plugin_persona_and_current_chat_model(plugin_module, tmp_path, configured):
    obj, ev = ranking_with_llm(plugin_module, tmp_path)
    obj.config['ai_persona_id'] = configured
    obj.context.get_config.side_effect = AssertionError('must use configured persona')
    results = asyncio.run(collect(obj.ranking(ev)))
    assert results[1] == '云玩家表现稳健，继续积累对局喵。'
    assert obj.context.llm_generate.await_args.kwargs['chat_provider_id'] == 'chat-selected'
    obj.context.get_current_chat_provider_id.assert_awaited_once_with(umo=ev.unified_msg_origin)
    obj.context.persona_manager.get_persona_v3_by_id.assert_called_once_with(configured.strip())
    assert obj.context.llm_generate.await_args.kwargs['system_prompt'] == '你是插件统一的解说员。'


@pytest.mark.parametrize('configured', ['', '  ', None])
def test_empty_plugin_persona_only_displays_ranking_without_any_ai_prompt(plugin_module, tmp_path, configured):
    obj, ev = ranking_with_llm(plugin_module, tmp_path)
    obj.config['ai_persona_id'] = configured
    results = asyncio.run(collect(obj.ranking(ev)))
    assert len(results) == 1 and '云玩家' in results[0]
    obj.context.get_current_chat_provider_id.assert_not_awaited()
    obj.context.llm_generate.assert_not_awaited()
    obj.context.get_config.assert_not_called()
    obj.context.persona_manager.get_persona_v3_by_id.assert_not_called()


def test_invalid_plugin_persona_preserves_ranking_without_switching_personas(plugin_module, tmp_path):
    obj, ev = ranking_with_llm(plugin_module, tmp_path)
    obj.config['ai_persona_id'] = 'removed-persona'
    obj.context.persona_manager.get_persona_v3_by_id.return_value = None
    results = asyncio.run(collect(obj.ranking(ev)))
    assert len(results) == 1 and '云玩家' in results[0]
    obj.context.get_config.assert_not_called()
    obj.context.llm_generate.assert_not_awaited()


@pytest.mark.parametrize('configured', ['', 'plugin-persona'])
def test_plugin_persona_is_shared_across_groups(plugin_module, tmp_path, configured):
    obj, first = ranking_with_llm(plugin_module, tmp_path)
    obj.config['ai_persona_id'] = configured
    second = event('/排行 七月', group='200')
    second.unified_msg_origin = 'onebot-b:GroupMessage:200'
    second.get_platform_name = lambda: 'aiocqhttp'
    obj.context.conversation_manager.get_curr_conversation_id.side_effect = AssertionError('no per-group persona')
    obj.context.persona_manager.resolve_selected_persona.side_effect = AssertionError('no per-group persona')
    first_result = asyncio.run(collect(obj.ranking(first)))
    second_result = asyncio.run(collect(obj.ranking(second)))
    calls = obj.context.llm_generate.await_args_list
    if not configured:
        assert len(first_result) == len(second_result) == 1
        assert not calls
        obj.context.get_current_chat_provider_id.assert_not_awaited()
        return
    assert len(calls) == 2
    assert calls[0].kwargs['system_prompt'] == calls[1].kwargs['system_prompt'] == '你是插件统一的解说员。'
    assert [c.kwargs['umo'] for c in obj.context.get_current_chat_provider_id.await_args_list] == [
        first.unified_msg_origin, second.unified_msg_origin]


def test_disabled_persona_silently_skips_commentary(plugin_module, tmp_path):
    obj, ev = ranking_with_llm(plugin_module, tmp_path)
    obj.config['ai_persona_id'] = '[%None]'
    results = asyncio.run(collect(obj.ranking(ev)))
    assert len(results) == 1 and '云玩家' in results[0]
    obj.context.llm_generate.assert_not_awaited()
    obj.context.persona_manager.get_persona_v3_by_id.assert_not_called()


@pytest.mark.parametrize('text,expected', [
    ('第一句。\n\n第二句。\r\n第三句。', '第一句。 第二句。 第三句。'),
    ('💬 排行点评\n\n云玩家发挥稳健。', '云玩家发挥稳健。'),
    ('排行点评：\n云玩家发挥稳健。', '云玩家发挥稳健。'),
    ('云玩家发挥稳健。', '云玩家发挥稳健。')])
def test_commentary_has_no_title_or_paragraph_breaks(plugin_module, tmp_path, text, expected):
    obj, ev = ranking_with_llm(plugin_module, tmp_path)
    obj.context.llm_generate.return_value.completion_text = text
    results = asyncio.run(collect(obj.ranking(ev)))
    assert results[1] == expected
    assert '\n' not in results[1] and '\r' not in results[1]


@pytest.mark.parametrize('text', ['稳' * 1000, '稳' * 90 + '。' + '继续积累对局。' * 50])
def test_long_commentary_stays_short_and_single_paragraph(plugin_module, tmp_path, text):
    obj, ev = ranking_with_llm(plugin_module, tmp_path)
    obj.context.llm_generate.return_value.completion_text = text
    results = asyncio.run(collect(obj.ranking(ev)))
    assert 0 < len(results[1]) <= 160
    assert results[1].endswith(('。', '…'))
    assert '\n' not in results[1]


def test_missing_persona_needs_no_llm_context_and_sends_no_hint(plugin_module, tmp_path, monkeypatch):
    obj, ev = ranking_with_llm(plugin_module, tmp_path)
    obj.config.pop('ai_persona_id')
    del obj.context
    log = Mock()
    monkeypatch.setattr(plugin_module, 'logger', log)
    results = asyncio.run(collect(obj.ranking(ev)))
    assert len(results) == 1 and '云玩家' in results[0]
    log.exception.assert_not_called()


def review_event(raw, text='', sender='10001', group=''):
    ev = event(text, group=group, admin=True)
    ev.get_sender_id = lambda: sender
    ev.get_platform_name = lambda: 'aiocqhttp'
    ev.get_platform_id = lambda: 'onebot-a'
    ev.get_self_id = lambda: '12345'
    ev.message_obj = SimpleNamespace(raw_message=raw)
    ev.stop_event = Mock()
    ev.send = AsyncMock()
    return ev


def new_qq_request(kind='friend'):
    return {'post_type':'request', 'request_type':kind, 'self_id':12345,
            'user_id':20002, 'flag':'opaque-original', 'comment':'你好',
            **({'sub_type':'invite','group_id':30003,'invited_id':12345} if kind=='group' else {})}


@pytest.mark.parametrize('kind', ['friend', 'group'])
def test_qq_request_handler_notifies_super_admin_without_database(plugin_module, tmp_path, kind):
    obj = plugin(plugin_module, tmp_path)
    obj.config['super_admin'] = '10001'
    obj.db_ready, obj.db = False, None
    ev = review_event(new_qq_request(kind), group='30003' if kind=='group' else '')
    ev.bot.call_action.return_value = {'message_id':90001}
    assert plugin_module.RequestReviewFilter().filter(ev, {})
    assert asyncio.run(obj.review_request(ev)) is None
    sent = [c for c in ev.bot.call_action.await_args_list if c.args[0]=='send_private_msg']
    assert len(sent) == 1 and sent[0].kwargs['user_id'] == 10001
    ev.stop_event.assert_called_once()
    reply = review_event({'post_type':'message','message_type':'private'}, text='同意')
    reply.bot = ev.bot
    reply.get_messages = lambda: [plugin_module.Reply(id='90001')]
    asyncio.run(obj.review_request(reply))
    assert '已同意' in reply.send.await_args.args[0]
    reply.stop_event.assert_called_once()
    approvals = [c for c in ev.bot.call_action.await_args_list if c.args[0].startswith('set_')]
    assert len(approvals) == 1
    assert approvals[0].kwargs['flag'] == 'opaque-original' and approvals[0].kwargs['self_id'] == 12345
    results = [c for c in ev.bot.call_action.await_args_list
               if c.args[0] == 'send_private_msg' and c.kwargs['user_id'] == 20002]
    assert len(results) == int(kind == 'group')
    if results:
        assert results[0].kwargs['message'] == [
            {'type': 'text', 'data': {'text': '你的入群邀请已被同意喵。\n群号：30003'}}]


@pytest.mark.parametrize('component_id', [None, 'changed-id'])
@pytest.mark.parametrize('approve', [True, False])
def test_review_uses_raw_quote_if_framework_drops_or_changes_reply(plugin_module, tmp_path, component_id, approve):
    obj = plugin(plugin_module, tmp_path)
    obj.config['super_admin'] = '10001'
    request = review_event(new_qq_request('group'))
    request.bot.call_action.return_value = {'message_id': 90001}
    asyncio.run(obj.review_request(request))
    reply = review_event({'post_type': 'message', 'message_type': 'private',
                          'message': [{'type': 'reply', 'data': {'id': '90001'}}]},
                         text='同意' if approve else '拒绝')
    reply.bot = request.bot
    if component_id is not None:
        reply.get_messages = lambda: [plugin_module.Reply(id=component_id)]
    asyncio.run(obj.review_request(reply))
    assert ('已同意' if approve else '已拒绝') in reply.send.await_args.args[0]
    approvals = [c for c in request.bot.call_action.await_args_list if c.args[0].startswith('set_')]
    assert len(approvals) == 1 and approvals[0].kwargs['approve'] == approve


def test_unresolved_raw_quote_cannot_approve_the_only_pending_request(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.config['super_admin'] = '10001'
    request = review_event(new_qq_request('group'))
    request.bot.call_action.return_value = {'message_id': 90001}
    asyncio.run(obj.review_request(request))
    reply = review_event({'post_type': 'message', 'message_type': 'private',
                          'message': [{'type': 'reply', 'data': {'id': 'unknown'}}]}, text='同意')
    reply.bot = request.bot
    asyncio.run(obj.review_request(reply))
    assert '无法识别引用' in reply.send.await_args.args[0]
    assert not any(c.args[0].startswith('set_') for c in request.bot.call_action.await_args_list)


@pytest.mark.parametrize('decision', ['同意', '拒绝'])
def test_numbered_review_shows_platform_error_and_uses_astrbot_logger(plugin_module, tmp_path, monkeypatch, decision):
    logger = Mock()
    monkeypatch.setattr(plugin_module, 'logger', logger)
    obj = plugin(plugin_module, tmp_path)
    obj.config['super_admin'] = '10001'
    request = review_event(new_qq_request('group'))
    asyncio.run(obj.review_request(request))
    token = next(iter(obj._review_inbox.records))
    reply = review_event({'post_type': 'message', 'message_type': 'private'}, text=f'{decision} {token}')
    reply.bot.call_action.return_value = {'status': 'failed', 'retcode': 1200,
                                          'wording': 'group request not found'}
    asyncio.run(obj.review_request(reply))
    assert 'group request not found' in reply.send.await_args.args[0]
    logger.exception.assert_called_once_with('QQ 申请处理失败')
    assert obj._review_inbox.records[token]['status'] == 'pending'


@pytest.mark.parametrize('approve', [True, False])
def test_snowluma_11411_old_request_failure_then_native_reinvite_uses_card_sequence(plugin_module, tmp_path, qq_invite_card, approve):
    obj = plugin(plugin_module, tmp_path)
    obj.config['super_admin'] = '10001'
    obj.db_ready, obj.db = False, None
    bot = SimpleNamespace(call_action=AsyncMock())
    async def action(name, **params):
        if name == 'get_version_info':
            return {'app_name': 'SnowLuma', 'app_version': '1.14.11-node'}
        if name == 'send_private_msg':
            return {'message_id': 90000 + len([c for c in bot.call_action.await_args_list if c.args[0] == name])}
        if name == 'set_group_add_request':
            if params['flag'] == 'invite:30003:u_example':
                return {'status': 'failed', 'retcode': 100,
                        'wording': 'OIDB error 120161001 on 0x10c8_1: handle async message fail'}
            assert params == {'self_id': 12345, 'flag': 'slreq:1:765:30003:2:0',
                              'sub_type': 'invite', 'approve': approve}
        return {}
    bot.call_action.side_effect = action
    request = review_event(new_qq_request('group') | {'flag': 'invite:30003:u_example', 'time': 90})
    request.bot = bot
    asyncio.run(obj.review_request(request))
    old = next(iter(obj._review_inbox.records))
    failed = review_event({'post_type': 'message', 'message_type': 'private'}, f'同意 {old}')
    failed.bot = bot
    asyncio.run(obj.review_request(failed))
    assert '120161001' in failed.send.await_args.args[0]
    card = review_event(qq_invite_card())
    card.bot = bot
    assert plugin_module.RequestReviewFilter().filter(card, {})
    asyncio.run(obj.review_request(card))
    card.stop_event.assert_called_once()
    token = next(t for t, r in obj._review_inbox.records.items() if r.get('source') == 'snowluma_invite_card')
    assert obj._review_inbox.records[old]['status'] == 'superseded'
    notices = [c for c in bot.call_action.await_args_list if c.args[0] == 'send_private_msg']
    assert len(notices) == 2 and token in notices[-1].kwargs['message'][0]['data']['text']
    assert all(c.kwargs['user_id'] == 10001 for c in notices)
    assert len([c for c in bot.call_action.await_args_list if c.args[0].startswith('set_')]) == 1
    # 重新加载记录后，用新通知的引用审批；仍只回传卡片中的准确序号。
    obj._review_inbox = None
    reply = review_event({'post_type': 'message', 'message_type': 'private'}, '同意' if approve else '拒绝')
    reply.bot = bot
    reply.get_messages = lambda: [plugin_module.Reply(id='90002')]
    asyncio.run(obj.review_request(reply))
    assert ('已同意' if approve else '已拒绝') in reply.send.await_args.args[0]
    assert obj._review_inbox.records[token]['status'] == ('approved' if approve else 'rejected')


@pytest.mark.parametrize('backend', ['NapCat', '', None])
def test_native_card_is_not_converted_to_a_snowluma_handle_on_other_backends(plugin_module, tmp_path, qq_invite_card, backend):
    obj = plugin(plugin_module, tmp_path)
    obj.config['super_admin'] = '10001'
    card = review_event(qq_invite_card())
    card.bot.call_action.return_value = {'app_name': backend}
    asyncio.run(obj.review_request(card))
    assert obj._review_inbox.records == {}
    card.stop_event.assert_not_called()
    card.send.assert_not_awaited()
    assert [c.args[0] for c in card.bot.call_action.await_args_list] == ['get_version_info']


@pytest.mark.parametrize('approve', [True, False])
def test_already_agreed_invite_is_not_reported_as_failure_or_rejection(plugin_module, tmp_path, monkeypatch, approve):
    logger = Mock()
    monkeypatch.setattr(plugin_module, 'logger', logger)
    obj = plugin(plugin_module, tmp_path)
    obj.config['super_admin'] = '10001'
    request = review_event(new_qq_request('group'))
    asyncio.run(obj.review_request(request))
    token = next(iter(obj._review_inbox.records))
    reply = review_event({'post_type': 'message', 'message_type': 'private'},
                         f'{"同意" if approve else "拒绝"} {token}')
    async def action(name, **params):
        if name == 'set_group_add_request':
            return {'status': 'failed', 'retcode': 100,
                    'wording': 'OIDB error 120162004 on 0x10c8_1: already agree msg by self'}
        return {'message_id': 90002}
    reply.bot.call_action.side_effect = action
    asyncio.run(obj.review_request(reply))
    assert '已被同意' in reply.send.await_args.args[0]
    assert ('无法再拒绝' in reply.send.await_args.args[0]) == (not approve)
    assert obj._review_inbox.records[token]['status'] == 'approved'
    logger.exception.assert_not_called()
    sent = [c for c in reply.bot.call_action.await_args_list if c.args[0] == 'send_private_msg']
    assert len(sent) == 1 and sent[0].kwargs['user_id'] == 20002
    assert '已被同意' in str(sent[0].kwargs['message']) and '拒绝' not in str(sent[0].kwargs['message'])


@pytest.mark.parametrize('approve', [True, False])
def test_inviter_notification_failure_returns_real_approval_result_to_admin(plugin_module, tmp_path, monkeypatch, approve):
    logger = Mock()
    monkeypatch.setattr(plugin_module, 'logger', logger)
    obj = plugin(plugin_module, tmp_path)
    obj.config['super_admin'] = '10001'
    request = review_event(new_qq_request('group'))
    asyncio.run(obj.review_request(request))
    token = next(iter(obj._review_inbox.records))
    reply = review_event({'post_type': 'message', 'message_type': 'private'},
                         f'{"同意" if approve else "拒绝"} {token}')
    async def action(name, **params):
        if name == 'send_private_msg':
            assert params['user_id'] == 20002
            return {'status': 'failed', 'retcode': 100, 'wording': 'message unavailable'}
        return {}
    reply.bot.call_action.side_effect = action
    asyncio.run(obj.review_request(reply))
    text = reply.send.await_args.args[0]
    assert ('已同意' if approve else '已拒绝') in text and '邀请人通知未确认' in text
    assert obj._review_inbox.records[token]['status'] == ('approved' if approve else 'rejected')
    logger.exception.assert_called_once_with('发送入群邀请结果通知失败')


@pytest.mark.parametrize('sender,group,message_type', [
    ('20002','','private'), ('10001','100','group'), ('10001','100','private'),
])
def test_only_super_admin_private_messages_can_review(plugin_module,tmp_path,sender,group,message_type):
    obj = plugin(plugin_module,tmp_path)
    obj.config['super_admin'] = '10001'
    ev = review_event({'post_type':'message','message_type':message_type}, '同意', sender, group)
    obj._get_review_inbox = Mock(side_effect=AssertionError('must not open inbox'))
    assert asyncio.run(obj.review_request(ev)) is None
    obj._get_review_inbox.assert_not_called()
    ev.bot.call_action.assert_not_awaited()
    ev.stop_event.assert_not_called()


def test_unconfigured_admin_and_unrelated_events_do_not_trigger_actions(plugin_module,tmp_path):
    obj = plugin(plugin_module,tmp_path)
    ev = review_event(new_qq_request())
    assert asyncio.run(obj.review_request(ev)) is None
    ev.bot.call_action.assert_not_awaited()
    ordinary = review_event({'post_type':'message','message_type':'private'}, '我同意这个看法')
    assert not plugin_module.RequestReviewFilter().filter(ordinary,{})
    for raw in [new_qq_request('group') | {'sub_type':'add'},
                new_qq_request('group') | {'invited_id':54321},
                new_qq_request() | {'post_type':'notice'}]:
        ignored = review_event(raw)
        assert not plugin_module.RequestReviewFilter().filter(ignored,{})
        assert asyncio.run(obj.review_request(ignored)) is None
        ignored.bot.call_action.assert_not_awaited()


def test_private_request_list_works_after_restart_without_database(plugin_module,tmp_path):
    obj = plugin(plugin_module,tmp_path)
    obj.config['super_admin'] = '10001'
    obj.db_ready = False
    request = review_event(new_qq_request())
    asyncio.run(obj.review_request(request))
    obj._review_inbox = None
    ev = review_event({'post_type':'message','message_type':'private'}, '/申请列表')
    asyncio.run(obj.request_list(ev))
    response = ev.send.await_args.args[0]
    assert '20002' in response and '同意 编号' in response
    ev.get_sender_id = lambda: '20002'
    assert asyncio.run(obj.request_list(ev)) is None


@pytest.mark.parametrize('approve', [True, False])
def test_super_admin_refreshes_saved_invite_then_reviews_new_notice_without_database(plugin_module, tmp_path, qq_invite_card, approve):
    obj = plugin(plugin_module, tmp_path)
    obj.config['super_admin'] = '10001'
    obj.db_ready, obj.db = False, None
    bot = SimpleNamespace(call_action=AsyncMock())
    async def action(name, **params):
        if name == 'get_version_info':
            return {'app_name': 'SnowLuma', 'app_version': '1.14.11-node'}
        if name == 'get_friend_msg_history':
            return {'messages': [{k: v for k, v in qq_invite_card().items()
                                  if k not in ('post_type', 'self_id')}]}
        if name == 'send_private_msg':
            return {'message_id': 90000 + len([c for c in bot.call_action.await_args_list if c.args[0] == name])}
        return {}
    bot.call_action.side_effect = action
    request = review_event(new_qq_request('group') | {'flag': 'slreq:1:1790000000000010:30003:1:0'})
    request.bot = bot
    asyncio.run(obj.review_request(request))
    old = next(iter(obj._review_inbox.records))
    obj._review_inbox = None
    refresh = review_event({'post_type': 'message', 'message_type': 'private'}, f'/刷新申请 {old}')
    refresh.bot = bot
    asyncio.run(obj.request_refresh(refresh))
    refresh.stop_event.assert_called_once()
    assert '已刷新 1 条' in refresh.send.await_args.args[0]
    assert obj.request_refresh.command_name == '刷新申请'
    assert not any(c.args[0].startswith('set_') for c in bot.call_action.await_args_list)
    obj._review_inbox = None
    reply = review_event({'post_type': 'message', 'message_type': 'private',
                          'message': [{'type': 'reply', 'data': {'id': '90002'}}]}, '同意' if approve else '拒绝')
    reply.bot = bot
    asyncio.run(obj.review_request(reply))
    assert ('已同意' if approve else '已拒绝') in reply.send.await_args.args[0]
    calls = [c for c in bot.call_action.await_args_list if c.args[0] == 'set_group_add_request']
    assert len(calls) == 1 and calls[0].kwargs == {
        'self_id': 12345, 'flag': 'slreq:1:765:30003:2:0', 'sub_type': 'invite', 'approve': approve}


@pytest.mark.parametrize('sender,group,backend', [
    ('20002', '', 'aiocqhttp'), ('10001', '30003', 'aiocqhttp'), ('10001', '', 'other')])
def test_refresh_rejects_non_super_admin_group_and_other_platform(plugin_module, tmp_path, sender, group, backend):
    obj = plugin(plugin_module, tmp_path)
    obj.config['super_admin'] = '10001'
    obj._get_review_inbox = Mock(side_effect=AssertionError('must not open inbox'))
    ev = review_event({'post_type': 'message', 'message_type': 'private'}, '/刷新申请', sender, group)
    ev.get_platform_name = lambda: backend
    asyncio.run(obj.request_refresh(ev))
    obj._get_review_inbox.assert_not_called()
    ev.bot.call_action.assert_not_awaited()


@pytest.mark.parametrize('argument', ['bad', 'ABCDEF01 extra', 'ABCDEF01\n同意'])
def test_refresh_invalid_arguments_do_not_read_history(plugin_module, tmp_path, argument):
    obj = plugin(plugin_module, tmp_path)
    obj.config['super_admin'] = '10001'
    obj._get_review_inbox = Mock(side_effect=AssertionError('must not open inbox'))
    ev = review_event({'post_type': 'message', 'message_type': 'private'}, '/刷新申请 ' + argument)
    asyncio.run(obj.request_refresh(ev))
    assert '用法' in ev.send.await_args.args[0]
    obj._get_review_inbox.assert_not_called()


def test_round_command_fills_only_available_survivors(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    draft = """战队: a队 VS b队
时间: 2026.10.20
规则: 2/3【KOF】
地点: 100
------第一轮------
云玩家  2:0  复读机
萌新  0:2  鸽子
遗老  0:2  柠檬
路人甲  2:0  路人乙
------第二轮------
云玩家  0:0  柠檬"""
    obj._read_latest_report = AsyncMock(return_value=draft)
    ev = event('/第二轮')
    response = asyncio.run(collect(obj.round_cmd(ev)))
    assert response == [] and ev.send.await_count == 1
    assert ev.send.await_args.args[0].splitlines() == draft.splitlines() + ['路人甲  0:0  鸽子']
    obj._read_latest_report.assert_awaited_once()
    obj.db.insert_report.assert_not_awaited()


@pytest.mark.parametrize('command', ['/第二轮', '第二轮', '/第2轮', '第2轮'])
def test_round_custom_filter_wakeup_does_not_require_at_or_prefix_flag(plugin_module, tmp_path, command):
    obj = plugin(plugin_module, tmp_path)
    obj._read_latest_report = AsyncMock(return_value=(
        '战队: a队 VS b队\n时间: 2026.11.09\n规则: 2/3【KOF】\n地点: 100\n'
        '------第一轮------\n云玩家  2:0  复读机\n萌新  0:2  鸽子\n------第二轮------'))
    ev = event(command)
    # AstrBot custom filter 唤醒只设置 is_wake，不设置 @/前缀专用标志。
    ev.is_at_or_wake_command = False
    ev.is_wake = True
    assert plugin_module.RoundCommandFilter().filter(ev, {'wake_prefix': []})
    assert asyncio.run(collect(obj.round_cmd(ev))) == []
    ev.send.assert_awaited_once()
    assert ev.send.await_args.args[0].splitlines()[-1] == '云玩家  0:0  鸽子'
    assert not ev.is_at_or_wake_command
    obj.db.insert_report.assert_not_awaited()


@pytest.mark.parametrize('allowed', [True, False])
@pytest.mark.parametrize('command', ['/第二轮', '/第2轮'])
def test_runtime_router_keeps_partial_bound_dynamic_round_when_allowed(
        plugin_module, tmp_path, allowed, command):
    obj = plugin(plugin_module, tmp_path)
    obj.config['platform_command_profiles'] = [{'platform_ids':['native-test'],
        'mode':'仅开放勾选指令','allowed_commands':['第N轮'] if allowed else []}]
    obj._read_latest_report = AsyncMock(return_value=(
        '战队: a队 VS b队\n时间: 2026.11.09\n规则: 2/3【KOF】\n地点: 100\n'
        '------第一轮------\n云玩家  2:0  复读机\n萌新  0:2  鸽子\n------第二轮------'))
    obj._install_platform_permissions()
    registry = sys.modules['astrbot.core.star.star_handler'].star_handlers_registry
    target = next(h for h in registry.handlers if h.handler_name == 'round_cmd')
    # StarManager binds raw functions using functools.partial; initialize renames this handler.
    target.handler = partial(type(obj).round_cmd, obj)
    target.handler_name = '/第N轮'
    gate = next(h for h in registry.handlers if h.handler_name == 'official_queue_cmd')
    gate.handler = partial(type(obj).official_queue_cmd, obj)
    ev = event(command)
    ev.get_platform_name = lambda:'aiocqhttp'
    ev.get_platform_id = lambda:'native-test'
    ev.is_at_or_wake_command = False
    assert plugin_module.RoundCommandFilter().filter(ev,{})
    ev.set_extra('activated_handlers',[gate,target])
    asyncio.run(gate.handler(ev))
    assert (target in ev.get_extra('activated_handlers')) is allowed
    ev.should_call_llm.assert_called_once_with(True)
    ev.stop_event.assert_not_called()
    if allowed:
        assert asyncio.run(collect(target.handler(ev))) == []
        ev.send.assert_awaited_once()
        assert ev.send.await_args.args[0].splitlines()[-1] == '云玩家  0:0  鸽子'
    else:
        ev.send.assert_not_awaited()
        obj._read_latest_report.assert_not_awaited()


@pytest.mark.parametrize('handler_name', ['lineup_cmd', 'record_cmd', 'round_cmd'])
def test_report_output_sends_exact_double_spaces_without_decorating_pipeline(plugin_module, tmp_path, handler_name):
    obj = plugin(plugin_module, tmp_path)
    obj.config['pairing_seed'] = 'test'
    obj.db.replace_teams = AsyncMock()
    draft = ('战队: a队 VS b队\n时间: 2026.10.25\n规则: 2/3【KOF】\n地点: 100\n'
             '------第一轮------\n示例  玩家(替) 2:0 萌新  遗老(规则)\n'
             '云玩家 0:0 遗老\n------第二轮------')
    obj._read_latest_report = AsyncMock(return_value=draft)
    command = {'lineup_cmd': '/排表\na队: "示例  玩家"\nb队: "萌新  遗老"',
               'record_cmd': '/记录 云玩家 20',
               'round_cmd': '/第二轮 云玩家 0:0 遗老'}[handler_name]
    ev = event(command)
    sent = []
    async def send(text):
        assert ev.stop_event.called
        sent.append(text)
    ev.send.side_effect = send
    # 普通回复经过整理会把连续空格合并；战报应完全不进入该回复流。
    decorated = [re.sub(r' {2,}', ' ', result)
                 for result in asyncio.run(collect(getattr(obj, handler_name)(ev)))]
    assert decorated == [] and len(sent) == 1
    rows = [line for line in sent[0].splitlines() if '0:0' in line or '2:0' in line]
    assert rows
    assert all(re.fullmatch(r'.+  \d+:\d+  .+', line) for line in rows)
    assert '示例  玩家' in sent[0] and '萌新  遗老' in sent[0]
    if handler_name != 'lineup_cmd':
        assert sent[0].startswith('战队: a队 VS b队\n时间: 2026.10.25\n')
        assert '示例  玩家(替)  ' in sent[0]
    ev.stop_event.assert_called_once()
    obj.db.insert_report.assert_not_awaited()


@pytest.mark.parametrize('handler_name,command', [
    ('lineup_cmd', '/排表\na队: 云玩家\nb队: 萌新'),
    ('record_cmd', '/记录 云玩家 20'), ('round_cmd', '/第二轮')])
def test_forbidden_group_cannot_directly_send_a_report(plugin_module, tmp_path, handler_name, command):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_group_ban.return_value = True
    obj._read_latest_report = AsyncMock()
    obj.db.replace_teams = AsyncMock()
    ev = event(command)
    result = asyncio.run(collect(getattr(obj, handler_name)(ev)))
    assert len(result) == 1 and '禁用' in result[0]
    ev.send.assert_not_awaited()
    obj._read_latest_report.assert_not_awaited()
    obj.db.replace_teams.assert_not_awaited()


def test_partial_round_warning_is_delivered_after_exact_report(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj._read_latest_report = AsyncMock(return_value=(
        '战队: a队 VS b队\n时间: 2026.10.25\n规则: 2/3【KOF】\n地点: 100\n'
        '------第一轮------\n云玩家 2:0 萌新\n------第二轮------'))
    ev = event('/第二轮 云玩家 0:0 萌新\ninvalid')
    result = asyncio.run(collect(obj.round_cmd(ev)))
    assert result == [] and ev.send.await_count == 2
    report, warning = [call.args[0] for call in ev.send.await_args_list]
    assert '云玩家  2:0  萌新' in report and '云玩家  0:0  萌新' in report
    assert '有几行对局没看懂' in warning


def test_partial_record_warning_is_delivered_after_exact_report(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj._read_latest_report = AsyncMock(return_value=(
        '战队: a队 VS b队\n时间: 2026.10.25\n规则: 2/3【KOF】\n地点: 100\n'
        '------第一轮------\n云玩家 0:0 萌新\n------第二轮------'))
    ev = event('/记录 云玩家 20\ninvalid')
    result = asyncio.run(collect(obj.record_cmd(ev)))
    assert result == [] and ev.send.await_count == 2
    report, warning = [call.args[0] for call in ev.send.await_args_list]
    assert '云玩家  2:0  萌新' in report and '有几条没记上' in warning


def test_failed_direct_report_send_is_not_retried_through_normal_reply(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    ev = event('/排表')
    ev.send.side_effect = TimeoutError('result unknown')
    with pytest.raises(TimeoutError):
        asyncio.run(obj._send_report_text(ev, '------第一轮------\n云玩家 0:0 萌新'))
    ev.send.assert_awaited_once_with('------第一轮------\n云玩家  0:0  萌新')
    ev.stop_event.assert_called_once()


def report(group='100', team='DYG', colon=':'):
    return f'战队{colon} KC VS {team}\n时间: 2026.08.01\n规则: 人头赛\n地点: {group}\n------第一轮------\n甲 2:0 乙'


@pytest.fixture
def auto_report_setup(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj._install_platform_permissions()

    def make_event(text, group='100', platform='aiocqhttp'):
        ev = event(text, group=group, messages=[plugin_module.Plain(text=text)])
        ev.get_self_id = lambda: '20001'
        ev.get_platform_name = lambda: platform
        ev.get_platform_id = lambda: 'qq-connection'
        ev.is_at_or_wake_command = False
        ev.message_obj = SimpleNamespace(raw_message={
            'post_type': 'message', 'message_type': 'group',
            'message': [{'type': 'text', 'data': {'text': text}}],
        })
        return ev

    return obj, make_event


@pytest.mark.parametrize(('text', 'kind'), [
    (report(group='123456', colon='：'), 'friendly'),
    ('KC踢馆DYG\n规则：OCG.2026.7.1.MATCH\n2026.8.30 21:00\n踢馆开始！\n甲 2:0 乙(馆主)', 'raid'),
])
def test_plain_single_report_uses_normal_submission_and_receipt(auto_report_setup, text, kind):
    obj, make_event = auto_report_setup
    ev = make_event(text)
    responses = asyncio.run(collect(obj.auto_submit_report(ev)))

    assert obj.auto_submit_report.custom_filter.filter(ev, {})
    assert '战报记好啦' in responses[0] and 'ID 123' in responses[0]
    obj.db.insert_report.assert_awaited_once()
    saved, winner, home, original = obj.db.insert_report.await_args.args
    assert (saved.kind, saved.group_id, saved.submitted_by, winner, home, original) == (
        kind, '100', '10001', 'KC', 'KC', text,
    )
    ev.should_call_llm.assert_called_once_with(True)
    ev.bot.call_action.assert_not_awaited()


@pytest.mark.parametrize('automatic', [True, False])
def test_report_with_missing_score_colon_is_rejected_before_write(auto_report_setup, automatic):
    obj, make_event = auto_report_setup
    obj.db.get_group_home.return_value = 'ATS'
    obj.config['min_duels'] = 3
    malformed = (
        '战队: FH VS ATS\n时间: 2026.12.04\n规则: 2/3【KOF】\n地点: 478966794\n'
        '------第一轮------\n玄龙门主  2:0  时雨\n小香穗  02  爱丽丝\n水墨  0:2  阿七\n'
        '------第二轮------\n玄龙门主  1:2  阿七'
    )
    handler = obj.auto_submit_report if automatic else obj.submit_report
    prefix = '' if automatic else '/发送\n'

    response, = asyncio.run(collect(handler(make_event(prefix + malformed))))
    assert '第 7 行：比分缺少冒号，请将 02 改为 0:2' in response
    assert '格式示例' not in response
    assert response.endswith('📄 战报原文：\n' + malformed)
    obj.db.insert_report.assert_not_awaited()

    corrected = malformed.replace('  02  ', '  0:2  ')
    response, = asyncio.run(collect(handler(make_event(prefix + corrected))))
    assert 'ID 123' in response
    assert len(obj.db.insert_report.await_args.args[0].duels) == 4


def test_single_report_timing_correlates_database_and_framework_reply(auto_report_setup, caplog):
    obj, make_event = auto_report_setup
    obj.config['debug_mode'] = True
    text = report()
    ev = make_event(text)
    ev.message_obj.message_id = 'fixture-message'
    original_send = ev.send
    original_send.return_value = 'adapter result'
    caplog.set_level(logging.INFO, logger='test_plugin')

    async def run():
        responses = obj.auto_submit_report(ev)
        response = await anext(responses)
        assert 'ID 123' in response
        assert await ev.send(response) == 'adapter result'
        await obj._report_reply_finished(ev)
        await obj._report_reply_finished(ev)
        assert await collect(responses) == []
        assert ev.send is original_send
        original_send.assert_awaited_once_with(response)

    asyncio.run(run())
    entries = [entry for entry in caplog.messages if entry.startswith('[战报耗时]')]
    assert [re.search(r'stage=(\S+)', line)[1] for line in entries] == [
        '插件开始', '入库完成', '移交框架回复', '开始平台发送', '平台发送返回', '框架回复结束',
    ]
    assert len({re.search(r'trace=(\S+)', line)[1] for line in entries}) == 1
    assert 'message_id=fixture-message' in entries[0]
    assert 'db_write_ms=' in entries[1] and 'report_id=123' in entries[1]
    assert 'pre_send_ms=' in entries[3]
    assert 'platform_send_ms=' in entries[4] and 'loop_lag_ms=' in entries[4]
    assert 'reply_ms=' in entries[-1]
    assert all(text not in entry for entry in entries)


def test_report_timing_restores_send_when_reply_is_closed_after_error(auto_report_setup, caplog):
    obj, make_event = auto_report_setup
    obj.config['debug_mode'] = True
    ev = make_event(report())
    original_send = ev.send
    original_send.side_effect = OSError('fixture error details')
    caplog.set_level(logging.INFO, logger='test_plugin')

    async def run():
        responses = obj.auto_submit_report(ev)
        response = await anext(responses)
        try:
            with pytest.raises(OSError, match='fixture error details'):
                await ev.send(response)
        finally:
            await responses.aclose()
        assert ev.send is original_send
        assert ev.get_extra('battle_report.reply_timing') is None
        original_send.assert_awaited_once_with(response)

    asyncio.run(run())
    entry = next(line for line in caplog.messages if 'stage=平台发送异常' in line)
    assert 'platform_send_ms=' in entry and 'error_type=OSError' in entry
    assert 'fixture error details' not in entry


@pytest.mark.parametrize('debug_config', [{}, {'debug_mode': False}])
def test_debug_mode_off_leaves_submission_and_framework_send_uninstrumented(
    plugin_module, auto_report_setup, caplog, debug_config,
):
    obj, make_event = auto_report_setup
    obj.config.update(debug_config)
    ev = make_event(report())
    original_send = ev.send
    caplog.set_level(logging.INFO, logger='test_plugin')

    async def insert_report(*_):
        assert plugin_module.report_write_timings.get() is None
        return 123

    obj.db.insert_report.side_effect = insert_report

    async def run():
        responses = obj.auto_submit_report(ev)
        response = await anext(responses)
        assert 'ID 123' in response
        assert ev.send is original_send
        assert ev.get_extra('battle_report.reply_timing') is None
        await ev.send(response)
        await obj._report_reply_finished(ev)
        assert await collect(responses) == []
        original_send.assert_awaited_once_with(response)

    asyncio.run(run())
    obj.db.insert_report.assert_awaited_once()
    assert not any(entry.startswith('[战报耗时]') for entry in caplog.messages)


def test_lineup_timing_records_history_and_direct_send(plugin_module, tmp_path, caplog):
    obj = plugin(plugin_module, tmp_path)
    obj.config['debug_mode'] = True
    obj._auto_record_groups.add('100')
    obj.db.replace_teams = AsyncMock()
    obj._read_latest_report = AsyncMock()
    ev = event('/排表\nKC: 云玩家\nDYG: 萌新')
    caplog.set_level(logging.INFO, logger='test_plugin')

    assert asyncio.run(collect(obj.lineup_cmd(ev))) == []
    entries = [entry for entry in caplog.messages if entry.startswith('[战报耗时]')]
    assert [re.search(r'stage=(\S+)', line)[1] for line in entries] == ['插件开始', '开始直发', '直发返回']
    assert 'group_history_ms=' in entries[1] and 'db_write_ms=' in entries[1]
    assert 'direct_send_ms=' in entries[2]
    assert '战报原文已按纯文本直接发送' in caplog.messages
    ev.send.assert_awaited_once()


@pytest.mark.parametrize('case', ['ordinary', 'heading_only', 'raid_chat', 'multiple', 'forward',
                                  'raw_forward', 'reply', 'attachment', 'manual', 'private', 'self'])
def test_auto_submit_ignores_other_messages_before_db(plugin_module, auto_report_setup, case):
    obj, make_event = auto_report_setup
    text = {
        'ordinary': '来打友谊', 'heading_only': '战队: KC VS DYG', 'raid_chat': '今天KC踢馆DYG\n有人参加吗',
        'multiple': report() + '\n\n' + report(team='BAR'), 'manual': '/发送\n' + report(),
    }.get(case, report())
    ev = make_event(text, group='' if case == 'private' else '100')
    if case == 'self':
        ev.get_sender_id = ev.get_self_id
    if case in {'forward', 'reply', 'attachment'}:
        component = {'forward': plugin_module.Nodes, 'reply': plugin_module.Reply, 'attachment': plugin_module.Image}[case]
        ev.get_messages = lambda: [plugin_module.Plain(text=text), component()]
    if case == 'raw_forward':
        # 即使适配器只保留了纯文本消息段，原始段仍能识别合并转发。
        ev.message_obj.raw_message['message'].append({'type': 'forward', 'data': {'id': 'hidden-forward'}})

    assert not obj.auto_submit_report.custom_filter.filter(ev, {})
    assert asyncio.run(collect(obj.auto_submit_report(ev))) == []
    obj.db.get_group_ban.assert_not_awaited()
    obj.db.insert_report.assert_not_awaited()
    ev.bot.call_action.assert_not_awaited()
    ev.should_call_llm.assert_not_called()


@pytest.mark.parametrize(('case', 'expected'), [
    ('friendly_group', None), ('main_group', None), ('no_type', None), ('banned', None),
    ('platform_denied', None), ('official_default', None),
    ('no_team', '绑定本群战队'), ('admin_only', '能提交战报'), ('wrong_team', '未包含本群战队'),
    ('incomplete', '没分出胜负'), ('invalid_date', '时间格式或日期无效'), ('too_short', '对局不足'),
])
def test_automatic_report_cannot_bypass_existing_submission_checks(auto_report_setup, case, expected):
    obj, make_event = auto_report_setup
    text = report()
    if case == 'incomplete':
        text = text.replace('2:0', '0:0')
    if case == 'invalid_date':
        text = text.replace('2026.08.01', '2026.13.01')
    ev = make_event(text, platform='qq_official' if case == 'official_default' else 'aiocqhttp')
    if case in {'friendly_group', 'main_group', 'no_type'}:
        obj.db.get_group_chat_type_setting.return_value = {'friendly_group': '友谊群', 'main_group': '主群'}.get(case)
    if case in {'no_team', 'wrong_team'}:
        obj.db.get_group_home.return_value = 'BAR' if case == 'wrong_team' else None
    if case == 'banned':
        obj.db.get_group_ban.return_value = True
    if case == 'platform_denied':
        obj.config['platform_command_defaults'] = {'aiocqhttp': {'mode': '全部屏蔽'}}
    if case == 'admin_only':
        obj.config['submit_requires_admin'] = True
        ev.get_group.return_value = None
    if case == 'too_short':
        obj.config['min_duels'] = 3

    responses = asyncio.run(collect(obj.auto_submit_report(ev)))
    if expected:
        assert len(responses) == 1
        assert expected in responses[0] and '失败原因：' in responses[0]
        assert responses[0].endswith('📄 战报原文：\n' + text)
    else:
        assert responses == []
    obj.db.insert_report.assert_not_awaited()
    ev.bot.call_action.assert_not_awaited()


@pytest.mark.parametrize('existing_id', [27, None])
def test_automatic_duplicate_receipt_contains_attempted_report(auto_report_setup, plugin_module, existing_id):
    obj, make_event = auto_report_setup
    text = report().replace('甲 2:0 乙', '甲  2:0  乙')
    ev = make_event(text)
    obj.db.insert_report.side_effect = plugin_module.DuplicateReportError(existing_id)
    response = asyncio.run(collect(obj.auto_submit_report(ev)))[0]
    assert '失败原因：重复提交' in response and '已经有了' in response
    assert ('ID 27' in response) is (existing_id is not None)
    assert response.endswith('📄 战报原文：\n' + text)
    obj.db.insert_report.assert_awaited_once()


@pytest.mark.parametrize('platform', ['qq_official', 'qq_official_webhook'])
def test_official_single_report_uses_selected_send_permission(auto_report_setup, platform):
    obj, make_event = auto_report_setup
    obj.config['platform_command_profiles'] = [{'platform_ids': ['qq-connection'], 'allowed_commands': ['发送']}]
    ev = make_event(report(), platform=platform)
    ev.message_obj.raw_message['message_type'] = 103
    assert asyncio.run(collect(obj.auto_submit_report(ev))) == []
    obj.db.insert_report.assert_not_awaited()
    ev.message_obj.raw_message['message_type'] = 0
    assert 'ID 123' in asyncio.run(collect(obj.auto_submit_report(ev)))[0]


def test_manual_send_still_submits_multiple_reports_from_forward(auto_report_setup, plugin_module):
    obj, make_event = auto_report_setup
    ev = make_event('/发送')
    ev.get_messages = lambda: [plugin_module.Reply(id='100')]
    ev.bot.call_action.side_effect = [
        {'message': [{'type': 'forward', 'data': {'id': 'merged'}}]},
        {'messages': [{'content': [{'type': 'text', 'data': {'text': text}}]}
                      for text in (report(), report(team='BAR'))]},
    ]
    assert len(asyncio.run(collect(obj.submit_report(ev)))) == 1
    assert [c.args[0].team_b for c in obj.db.insert_report.await_args_list] == ['DYG', 'BAR']


def test_batch_submission_reports_number_reason_and_exact_failed_text_in_order(auto_report_setup, plugin_module):
    obj, make_event = auto_report_setup
    duplicate = report().replace('甲 2:0 乙', '甲  2:0  乙')
    malformed = report(team='BAR').replace('2026.08.01', '2026.13.01')
    db_failure = report(team='ABC')
    success = report(team='XYZ')
    originals = (duplicate, malformed, db_failure, success)
    ev = make_event('/发送\n' + '\n'.join(originals))
    obj.db.insert_report.side_effect = [plugin_module.DuplicateReportError(27), OSError('internal detail'), 88]

    saved, forwarded = asyncio.run(collect(obj.submit_report(ev)))
    assert 'ID 88' in saved and 'XYZ' in saved
    nodes = forwarded[0].args[0]
    failures = [node.content[0].args[0] for node in nodes]
    assert len(failures) == 3
    for number, (receipt, reason, original) in enumerate(zip(failures, ('重复提交', '格式错误', '入库失败'), originals), 1):
        assert f'第 {number} 份战报提交失败' in receipt and f'失败原因：{reason}' in receipt
        assert '格式示例' not in receipt
        assert receipt.endswith('📄 战报原文：\n' + original)
    assert 'ID 27' in failures[0] and 'internal detail' not in failures[2]
    assert obj.db.insert_report.await_count == 3


@pytest.mark.parametrize(('case', 'reason'), [
    ('private', '禁止私聊提交'), ('disabled', '群功能已禁用'), ('offline', '数据库不可用'),
    ('settings_error', '群设置查询失败'), ('wrong_group', '只有战报群可以提交'),
    ('missing_setup', '群设置未完成'), ('not_admin', '提交权限不足'), ('permission_error', '权限查询失败'),
])
def test_manual_submission_rejection_echoes_paste_before_any_quote_lookup(auto_report_setup, plugin_module, case, reason):
    obj, make_event = auto_report_setup
    text = report().replace('甲 2:0 乙', '甲  2:0  乙')
    ev = make_event('/发送\n' + text, group='' if case == 'private' else '100')
    ev.get_messages = lambda: [plugin_module.Reply(id='42')]
    if case == 'disabled':
        obj.db.get_group_ban.return_value = True
    elif case == 'offline':
        obj.db_ready = False
    elif case == 'settings_error':
        obj.db.get_group_home.side_effect = OSError('internal settings error')
    elif case == 'wrong_group':
        obj.db.get_group_chat_type_setting.return_value = '友谊群'
    elif case == 'missing_setup':
        obj.db.get_group_home.return_value = None
    elif case in ('not_admin', 'permission_error'):
        obj.config['submit_requires_admin'] = True
        obj._is_manager = AsyncMock(return_value=False,
                                   side_effect=OSError('internal permission error') if case == 'permission_error' else None)

    response, = asyncio.run(collect(obj.submit_report(ev)))
    assert f'失败原因：{reason}' in response
    assert response.endswith('📄 战报原文：\n' + text)
    assert 'internal' not in response
    ev.bot.call_action.assert_not_awaited()
    obj.db.insert_report.assert_not_awaited()


def test_reference_duplicate_echoes_retrieved_report_and_unreadable_reference_explains_failure(auto_report_setup, plugin_module):
    obj, make_event = auto_report_setup
    text = report().replace('甲 2:0 乙', '甲  2:0  乙')
    ev = make_event('/发送')
    ev.get_messages = lambda: [plugin_module.Reply(id='42')]
    ev.bot.call_action.return_value = {'message': [{'type': 'text', 'data': {'text': text}}]}
    obj.db.insert_report.side_effect = plugin_module.DuplicateReportError(27)

    response, = asyncio.run(collect(obj.submit_report(ev)))
    assert '失败原因：重复提交' in response and response.endswith('📄 战报原文：\n' + text)
    obj.db.insert_report.reset_mock()

    malformed = text.replace('2026.08.01', '2026.13.01')
    ev.bot.call_action.return_value = {'message': [{'type': 'text', 'data': {'text': malformed}}]}
    response, = asyncio.run(collect(obj.submit_report(ev)))
    assert '失败原因：格式错误' in response and '请用 /发送 粘贴完整战报重试' in response
    assert '格式示例' not in response and response.endswith('📄 战报原文：\n' + malformed)

    ev.bot.call_action.side_effect = OSError('reference unavailable')
    response, = asyncio.run(collect(obj.submit_report(ev)))
    assert '失败原因：引用中未能读取到战报' in response and '战报原文' not in response
    obj.db.insert_report.assert_not_awaited()

    ev.get_message_str = lambda: '/发送\n' + text
    response, = asyncio.run(collect(obj.submit_report(ev)))
    assert '失败原因：重复提交' in response and response.endswith('📄 战报原文：\n' + text)


@pytest.mark.parametrize('super_admin', [False, True])
def test_private_submissions_are_always_blocked(plugin_module, tmp_path, super_admin):
    obj = plugin(plugin_module, tmp_path)
    obj.config['allow_private_chat'] = True  # 旧安装保存的开关不能恢复私聊入口。
    if super_admin:
        obj.config['super_admin'] = '10001'
    ev = event('/发送\n' + report(), group='', admin=True)
    response = asyncio.run(collect(obj.submit_report(ev)))
    assert '禁止私聊' in response[0]
    obj.db.insert_report.assert_not_awaited()
    ev.bot.call_action.assert_not_awaited()


@pytest.mark.parametrize('chat_type', ['友谊群', '主群'])
def test_only_report_groups_can_submit(plugin_module, tmp_path, chat_type):
    obj = plugin(plugin_module, tmp_path)
    obj.config['super_admin'] = '10001'
    obj.db.get_group_chat_type.return_value = chat_type
    obj.db.get_group_chat_type_setting.return_value = chat_type
    ev = event('/发送\n' + report(), admin=True)
    response = asyncio.run(collect(obj.submit_report(ev)))
    assert '只有战报群' in response[0]
    obj.db.insert_report.assert_not_awaited()
    ev.bot.call_action.assert_not_awaited()


def test_report_group_accepts_submission(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    ev = event('/发送\n' + report())
    asyncio.run(collect(obj.submit_report(ev)))
    obj.db.insert_report.assert_awaited_once()
    assert obj.db.insert_report.await_args.args[0].group_id == '100'


def test_disabled_report_group_still_blocks_super_admin(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.config['super_admin'] = '10001'
    obj.db.get_group_ban.return_value = True
    asyncio.run(collect(obj.submit_report(event('/发送\n' + report()))))
    obj.db.insert_report.assert_not_awaited()


def test_admin_only_submit_accepts_group_admin(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.config['submit_requires_admin'] = True
    ev = event('/发送\n' + report())
    asyncio.run(collect(obj.submit_report(ev)))
    obj.db.insert_report.assert_awaited_once()


def test_admin_only_submit_accepts_team_admin_without_qq_role(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.config['submit_requires_admin'] = True
    obj.db.is_team_admin.return_value = True
    ev = event('/发送\n' + report())
    ev.get_group.return_value = SimpleNamespace(group_owner='20002', group_admins=[])
    asyncio.run(collect(obj.submit_report(ev)))
    obj.db.insert_report.assert_awaited_once()
    ev.get_group.assert_not_awaited()


def test_no_implicit_author_super_admin(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    ev = event()
    ev.get_sender_id = lambda: '1443290403'
    assert asyncio.run(obj._is_super_admin(ev)) is False
    obj.config['super_admin'] = '1443290403'
    assert asyncio.run(obj._is_super_admin(ev)) is True


def test_fullwidth_quoted_batch_and_latest_report(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    ev = event(messages=[plugin_module.Reply(id='-100')])
    texts = report(colon='：') + '\n' + report(team='BAR', colon=' ：')
    ev.bot.call_action.return_value = {'message': [{'type': 'text', 'data': {'text': texts}}]}
    chunks = asyncio.run(obj._extract_reply_reports(ev))
    assert len(chunks) == 2
    assert all(plugin_module._is_report_text(chunk) for chunk in chunks)
    assert ev.bot.call_action.await_args.kwargs['message_id'] == -100
    ev.bot.call_action.return_value = {'messages': [{'time': 1, 'raw_message': report(colon='：')}]}
    assert asyncio.run(obj._read_latest_report(ev)) == report(colon='：')


def test_forward_nodes_may_contain_multiple_reports(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    ev = event(messages=[plugin_module.Reply(id='-100')])
    ev.bot.call_action.side_effect = [
        {'message': [{'type': 'forward', 'data': {'id': 'res1'}}]},
        {'messages': [{'content': [{'type': 'text', 'data': {'text': report(colon='：') + '\n' + report(team='BAR')}}]}]},
    ]
    assert len(asyncio.run(obj._extract_reply_reports(ev))) == 2


@pytest.mark.parametrize('handler,alias', [('submit_report','战报'), ('ranking','战报排行'),
    ('record','战报战绩'), ('raid','战报踢馆'), ('trend','战报趋势'), ('export','战报导出'), ('help_cmd','战报帮助')])
def test_legacy_alias_after_astrbot_strips_wake_prefix(plugin_module, handler, alias):
    assert alias in getattr(plugin_module.BattleReportPlugin, handler).aliases


def test_strip_command_prefers_complete_alias(plugin_module):
    assert plugin_module._strip_command('/战报排行 七月', ('战报', '/战报', '/战报排行')) == '七月'


def test_catalogue_covers_registered_commands_and_generated_aliases(plugin_module):
    from astrbot.core.star.star_handler import star_handlers_registry

    policy = plugin_module.platform_policy
    expected = dict(round_cmd='第N轮', review_request='申请审批', set_auto_record='自动记录',
                    auto_record_score='自动记录', auto_submit_report='发送')
    aliases = {name: '自动记录' for name in ('自动记录', '/自动记录', 'auto', '/auto')}
    for handler in star_handlers_registry.handlers:
        command = getattr(handler.handler, 'command_name', None)
        if command is None:
            continue
        expected[handler.handler_name] = command
        for name in {command, *handler.handler.aliases}:
            assert policy.match_command(name) == command
            aliases[name.casefold()] = command
    assert policy.HANDLER_COMMANDS == expected
    assert {name.casefold(): key for name, key in policy.COMMAND_ALIASES.items()} == aliases


@pytest.mark.parametrize('prefix,handler', [
    ('我的', 'auth'), ('查', 'search_id'), ('绑定', 'bind_id'),
    ('解绑', 'unbind_id'), ('管理', 'admin_id'),
])
def test_id_commands_register_all_spellings_and_keep_original_arguments(plugin_module, prefix, handler):
    fn = getattr(plugin_module.BattleReportPlugin, handler)
    canonical = prefix + 'ID'
    payload = '"MiXeD  Name",AbC'
    for slash in ('', '/'):
        for suffix in ('id', 'Id', 'iD', 'ID'):
            name = slash + prefix + suffix
            assert name in {fn.command_name, *fn.aliases}
            text = name + '\t' + payload
            assert plugin_module._message_command(event(text)) == canonical
            assert plugin_module._strip_command(text, (canonical, '/' + canonical)) == payload


@pytest.mark.parametrize('payload', ['0月', '13月', 'abc', '-1'])
def test_invalid_settlement_input_never_writes(plugin_module, tmp_path, payload):
    obj = plugin(plugin_module, tmp_path)
    obj.db.clear_settlement = AsyncMock()
    obj.db.get_player_ranking = AsyncMock()
    obj.db.set_settlement = AsyncMock()
    obj._require_home = AsyncMock(return_value=(None, 'KC'))
    ev = event('/重置结算 ' + payload)
    response = asyncio.run(collect(obj.reset_settle(ev)))
    assert response and '❌' in response[0]
    obj.db.clear_settlement.assert_not_awaited()
    ev.get_message_str = lambda: '/结算 ' + payload
    response = asyncio.run(collect(obj.settle(ev)))
    assert response and '❌' in response[0]
    obj.db.get_player_ranking.assert_not_awaited()
    obj.db.set_settlement.assert_not_awaited()


def test_nonadmin_settlement_is_read_only(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj._require_home = AsyncMock(return_value=(None, 'KC'))
    obj._is_manager = AsyncMock(return_value=False)
    obj.db.get_settlement_entries = AsyncMock(return_value=[])
    obj.db.set_settlement = AsyncMock()
    ev = event('/结算 7月')
    response = asyncio.run(collect(obj.settle(ev)))
    assert '还没结算' in response[0]
    obj.db.set_settlement.assert_not_awaited()


def test_round_command_with_slash_and_without(plugin_module):
    matcher = plugin_module.RoundCommandFilter()
    assert matcher.filter(event('/第二轮'), {})
    assert matcher.filter(event('第二轮'), {})
    assert not matcher.filter(event('第二轮比赛很精彩'), {})


def test_export_requests_never_share_output_file(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_export_rows = AsyncMock(return_value=[{'match_id': 1}])
    obj.db.get_reports_for_export = AsyncMock(return_value=[{
        'match_id': 1, 'kind': 'friendly', 'home_team': 'KC', 'team_a': 'KC',
        'team_b': 'b队', 'winner': 'KC'}])
    ev = event('/导出 json 七月')

    async def run():
        return await asyncio.gather(collect(obj.export(ev)), collect(obj.export(ev)))

    results = asyncio.run(run())
    files = [response[0][1].file for response in results]
    assert files[0] != files[1]
    assert all(Path(path).read_text().startswith('[') for path in files)


def test_batch_submission_responses_respect_onebot_node_limit(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    chunks = list(obj._send_responses(event(), ['回执'] * 201))
    assert [len(chunk[0].args[0]) for chunk in chunks] == [100, 100, 1]


def test_admin_binding_uses_exact_id_without_roster_limit(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj._require_home = AsyncMock(return_value=(None, 'KC'))
    obj.db.get_player_binding = AsyncMock(return_value={'user_id': None})
    obj.db.find_or_create_user = AsyncMock(return_value=9)
    obj.db.bind_player_to_user = AsyncMock()
    ev = event('/管理ID 最后一个ID 角色')
    response = asyncio.run(collect(obj.admin_id(ev)))
    assert '✅' in response[0]
    obj.db.get_player_binding.assert_awaited_once_with('KC', '最后一个ID')
    obj.db.bind_player_to_user.assert_awaited_once_with('KC', '最后一个ID', 9)


@pytest.mark.parametrize('global_admin', [False, True])
def test_group_owner_cannot_change_settings_without_team_grant(plugin_module, tmp_path, global_admin):
    obj = plugin(plugin_module, tmp_path)
    obj.db.set_group_home = AsyncMock()
    obj.db.set_group_chat_type = AsyncMock()
    ev = event('/绑定战队 KC', admin=global_admin)
    ev.get_group.return_value = SimpleNamespace(group_owner='10001', group_admins=['10001'])
    response = asyncio.run(collect(obj.bind_home(ev)))
    assert '战队管理员' in response[0]
    obj.db.set_group_home.assert_not_awaited()
    response = asyncio.run(collect(obj.set_chat_type(ev, '战报群')))
    assert '战队管理员' in response[0]
    obj.db.set_group_chat_type.assert_not_awaited()


def test_team_admin_can_bind_unbound_group_and_set_type(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_group_home.return_value = None
    obj.db.is_team_admin.side_effect = lambda home, qq: home == 'KC' and qq == '10001'
    obj.db.set_group_home = AsyncMock()
    obj.db.backfill_group_home = AsyncMock()
    obj.db.set_group_chat_type = AsyncMock()
    ev = event('/绑定战队 kc')
    response = asyncio.run(collect(obj.bind_home(ev)))
    assert '✅' in response[0]
    obj.db.set_group_home.assert_awaited_once_with('100', 'KC')
    obj.db.get_group_home.return_value = 'KC'
    response = asyncio.run(collect(obj.set_chat_type(ev, '战报群')))
    assert '✅' in response[0]
    obj.db.set_group_chat_type.assert_awaited_once_with('100', '战报群')


def test_team_admin_cannot_configure_other_team(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_group_home.return_value = 'BAR'
    obj.db.is_team_admin.side_effect = lambda home, qq: home == 'KC'
    obj.db.set_group_home = AsyncMock()
    obj.db.set_group_chat_type = AsyncMock()
    ev = event('/绑定战队 BAR')
    asyncio.run(collect(obj.bind_home(ev)))
    asyncio.run(collect(obj.set_chat_type(ev, '战报群')))
    obj.db.set_group_home.assert_not_awaited()
    obj.db.set_group_chat_type.assert_not_awaited()


@pytest.mark.parametrize('owns_old', [False, True])
def test_rebinding_requires_permission_on_both_teams(plugin_module, tmp_path, owns_old):
    obj = plugin(plugin_module, tmp_path)
    obj.db.is_team_admin.side_effect = lambda home, qq: home == 'BAR' or owns_old
    obj.db.set_group_home = AsyncMock()
    obj.db.backfill_group_home = AsyncMock()
    response = asyncio.run(collect(obj.bind_home(event('/绑定战队 BAR'))))
    assert obj.db.set_group_home.await_count == int(owns_old)
    assert ('✅' in response[0]) == owns_old


def test_super_admin_can_configure_any_group_without_team_grant(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.config['super_admin'] = '10001'
    obj.db.get_group_ban.return_value = True
    obj.db.set_group_home = AsyncMock()
    obj.db.backfill_group_home = AsyncMock()
    obj.db.set_group_chat_type = AsyncMock()
    ev = event('/绑定战队 BAR')
    response = asyncio.run(collect(obj.bind_home(ev)))
    assert '✅' in response[0]
    obj.db.set_group_home.assert_awaited_once_with('100', 'BAR')
    obj.db.get_group_home.return_value = None
    response = asyncio.run(collect(obj.set_chat_type(ev, '主群')))
    assert '✅' in response[0]
    obj.db.set_group_chat_type.assert_awaited_once_with('100', '主群')
    obj.db.is_team_admin.assert_not_awaited()


@pytest.mark.parametrize('handler,text', [
    ('set_team_admins','/设置战队管理员 KC 12345'),
    ('remove_team_admin','/移除战队管理员 KC 12345'),
    ('view_team_admins','/查看战队管理员 KC'),
])
def test_only_super_admin_can_manage_team_grants(plugin_module, tmp_path, handler, text):
    obj = plugin(plugin_module, tmp_path)
    obj.db.is_team_admin.return_value = True
    obj.db.set_team_admins = AsyncMock()
    obj.db.remove_team_admin = AsyncMock()
    obj.db.get_team_admins = AsyncMock()
    response = asyncio.run(collect(getattr(obj, handler)(event(text, admin=True))))
    assert '超级管理员' in response[0]
    obj.db.set_team_admins.assert_not_awaited()
    obj.db.remove_team_admin.assert_not_awaited()
    obj.db.get_team_admins.assert_not_awaited()


def test_super_admin_grant_list_revoke_lifecycle(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.config['super_admin'] = '10001'
    obj.db.set_team_admins = AsyncMock()
    obj.db.remove_team_admin = AsyncMock(return_value=1)
    obj.db.get_team_admins = AsyncMock(return_value=['12345', '67890'])
    ev = event('/设置战队管理员 kc 12345,67890')
    assert '✅' in asyncio.run(collect(obj.set_team_admins(ev)))[0]
    obj.db.set_team_admins.assert_awaited_once_with('KC', ['12345', '67890'])
    ev.get_message_str = lambda: '/查看战队管理员 KC'
    assert '12345' in asyncio.run(collect(obj.view_team_admins(ev)))[0]
    ev.get_message_str = lambda: '/移除战队管理员 KC 12345'
    assert '✅' in asyncio.run(collect(obj.remove_team_admin(ev)))[0]
    obj.db.remove_team_admin.assert_awaited_once_with('KC', '12345')


@pytest.mark.parametrize('qq', ['abc', '-1', '0123', '１２３', '123456789012345678901'])
def test_invalid_admin_qq_cannot_write(plugin_module, tmp_path, qq):
    obj = plugin(plugin_module, tmp_path)
    obj.config['super_admin'] = '10001'
    obj.db.set_team_admins = AsyncMock()
    response = asyncio.run(collect(obj.set_team_admins(event('/设置战队管理员 KC '+qq))))
    assert '❌' in response[0]
    obj.db.set_team_admins.assert_not_awaited()


def test_team_admin_inherits_manager_only_for_current_team(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.db.is_team_admin.side_effect = lambda home, qq: home == 'KC'
    ev = event()
    ev.get_group.return_value = SimpleNamespace(group_owner='20002', group_admins=[])
    assert asyncio.run(obj._is_manager(ev))
    obj.db.get_group_home.return_value = 'BAR'
    assert not asyncio.run(obj._is_manager(ev))


@pytest.mark.parametrize('text', ['ice boundary', '"ice boundary"', '“ice boundary”'])
def test_binding_preserves_space_id(plugin_module, tmp_path, text):
    obj = plugin(plugin_module, tmp_path)
    obj._require_home = AsyncMock(return_value=(None, 'KC'))
    obj.db.get_player_binding = AsyncMock(return_value={'user_id': None})
    obj.db.get_user_by_qq = AsyncMock(return_value=None)
    obj.db.bind_player_to_self = AsyncMock(return_value=('ok', {'id': 9, 'name': 'ice boundary'}))
    response = asyncio.run(collect(obj.bind_id(event('/绑定ID '+text))))
    assert '✅' in response[0]
    obj.db.bind_player_to_self.assert_awaited_once_with('KC', 'ice boundary', '10001')


def test_binding_list_and_unbinding_quoted_id(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj._require_home = AsyncMock(return_value=(None, 'KC'))
    obj.db.get_user_by_qq = AsyncMock(return_value={'id': 9})
    obj.db.bind_player_to_self = AsyncMock(return_value=('ok', {'id': 9, 'name': '名字'}))
    asyncio.run(collect(obj.bind_id(event('/绑定id "IcE Boundary",红莲'))))
    assert [c.args[1] for c in obj.db.bind_player_to_self.await_args_list] == ['IcE Boundary', '红莲']
    obj.db.get_player_binding = AsyncMock(return_value={'user_id': 9, 'user_name': '名字'})
    obj.db.unbind_player = AsyncMock(return_value=1)
    asyncio.run(collect(obj.unbind_id(event('/解绑Id "IcE Boundary"'))))
    assert obj.db.unbind_player.await_args.args[:2] == ('KC', 'IcE Boundary')


def test_manage_and_search_ids_preserve_quotes_and_spaces(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj._require_home = AsyncMock(return_value=(None, 'KC'))
    obj.db.get_player_binding = AsyncMock(return_value={'user_id': None})
    obj.db.find_or_create_user = AsyncMock(return_value=9)
    obj.db.bind_player_to_user = AsyncMock()
    asyncio.run(collect(obj.admin_id(event('/管理iD "Ice Boundary",红莲 "Ice User"'))))
    obj.db.find_or_create_user.assert_awaited_once_with('KC', 'Ice User')
    assert [c.args[1] for c in obj.db.bind_player_to_user.await_args_list] == ['Ice Boundary', '红莲']
    obj.db.get_pool_status = AsyncMock(return_value=[])
    asyncio.run(collect(obj.search_id(event('查id "Ice Boundary"'))))
    obj.db.get_pool_status.assert_awaited_once_with('KC', 'Ice Boundary', 20)


@pytest.mark.parametrize('handler,command', [('record','战绩'), ('raid','踢馆'), ('trend','趋势')])
def test_player_queries_keep_full_id(plugin_module, tmp_path, handler, command):
    obj = plugin(plugin_module, tmp_path)
    obj._require_home = AsyncMock(return_value=(None, 'KC'))
    obj.db.resolve_role = AsyncMock(return_value=None)
    obj.db.get_player_record = AsyncMock(return_value={})
    obj.db.get_raid_stats_for_players = AsyncMock(return_value={})
    obj.db.get_player_trend = AsyncMock(return_value=[])
    obj.db.get_team_trend = AsyncMock(return_value=[])
    asyncio.run(collect(getattr(obj, handler)(event('/'+command+' "ice boundary" 七月'))))
    obj.db.resolve_role.assert_awaited_once_with('KC', 'ice boundary')


def record_image_fixture(mod, tmp_path, monkeypatch):
    obj = plugin(mod, tmp_path)
    obj.db.get_group_home.return_value = 'a队'
    agg = dict(wins=3, losses=1, draws=1, total=5, friendship=2,
               raid_points=4, raid_success=1, hold=2, first_round=1)
    obj.db.resolve_role = AsyncMock(return_value=None)
    obj.db.get_home_team_record = AsyncMock(return_value=agg)
    obj.db.get_player_record = AsyncMock(return_value=agg)
    async def aggregate(home, players, date_from, date_to):
        return {**agg, 'active_players': list(players)}
    obj.db.get_players_aggregate = AsyncMock(side_effect=aggregate)
    obj.db.get_user_by_qq = AsyncMock(return_value={'id': 9, 'name': '云玩家'})
    obj.db.get_user_players = AsyncMock(return_value=['示例 玩家'])
    for name in ('get_player_trend', 'get_players_trend', 'get_team_trend'):
        setattr(obj.db, name, AsyncMock(return_value=[('2026-07-02', 1, 1), ('2026-07-03', 2, 0)]))
    renderer = Mock(return_value=[tmp_path / 'record.png'])
    monkeypatch.setattr(mod.chart, 'make_record_images', renderer)
    obj.context = SimpleNamespace(llm_generate=AsyncMock())
    return obj, renderer, agg


@pytest.mark.parametrize('scope', ['team', 'player', 'role', 'self', 'multi_self'])
def test_record_images_embed_same_period_and_correct_subject_trend(plugin_module, tmp_path, monkeypatch, scope):
    obj, renderer, agg = record_image_fixture(plugin_module, tmp_path, monkeypatch)
    obj.config['show_chart_crest'] = True
    if scope == 'role':
        obj.db.resolve_role.return_value = {'user_name': '云玩家', 'players': ['示例 玩家', '萌新']}
    if scope == 'multi_self':
        obj.db.get_user_players.return_value = ['示例 玩家', '萌新']
    if scope in ('self', 'multi_self'):
        ev = event('/我的战绩 七月')
        response = asyncio.run(collect(obj.my_record(ev)))
    else:
        name = '' if scope == 'team' else ' "示例 玩家"'
        ev = event('/战绩'+name+' 七月')
        response = asyncio.run(collect(obj.record(ev)))
    args, kw = renderer.call_args
    assert kw['show_crest'] is True
    assert args[1:3] == ('a队', '2026-07-01 至 2026-07-31')
    assert args[3] == plugin_module.stats.build_record_metrics(agg, team=scope == 'team')
    assert args[4] == [dict(date='2026-07-03', period_start='2026-07-02',
                           wins=3, losses=1, total=4, win_rate=75.0)]
    assert args[5].parent == tmp_path / 'records'
    if scope == 'team':
        obj.db.get_team_trend.assert_awaited_once_with('a队', 'a队', '2026-07-01', '2026-07-31')
        obj.db.get_home_team_record.assert_awaited_once_with('a队', '2026-07-01', '2026-07-31')
    elif scope == 'player':
        assert args[0] == '示例 玩家'
        obj.db.get_player_record.assert_awaited_once_with('a队', '示例 玩家', '2026-07-01', '2026-07-31')
        obj.db.get_player_trend.assert_awaited_once_with('a队', '示例 玩家', '2026-07-01', '2026-07-31', side_team='a队')
    else:
        ids = ['示例 玩家', '萌新'] if scope in ('role', 'multi_self') else ['示例 玩家']
        assert args[0] == '云玩家' and kw['players'] == ids
        obj.db.get_players_aggregate.assert_awaited_once_with('a队', ids, '2026-07-01', '2026-07-31')
        obj.db.get_players_trend.assert_awaited_once_with('a队', ids, '2026-07-01', '2026-07-31')
        if scope in ('role', 'multi_self'):
            assert [d[0] for d in kw['details']] == ids
            assert [c.args[1] for c in obj.db.get_player_record.await_args_list] == ids
        else:
            obj.db.get_player_record.assert_not_awaited()
    assert len(response) == 1
    assert all(isinstance(chain[0], plugin_module.Image) for chain in response)
    ev.stop_event.assert_not_called()
    ev.send.assert_not_awaited()
    obj.context.llm_generate.assert_not_awaited()


@pytest.mark.parametrize('command,handler', [('/战报战绩 七月', 'record'), ('/我的战绩 七月', 'my_record')])
def test_record_render_failure_keeps_readable_stats_and_trend_text(plugin_module, tmp_path, monkeypatch, command, handler):
    obj, renderer, _ = record_image_fixture(plugin_module, tmp_path, monkeypatch)
    renderer.side_effect = OSError('image render failed')
    response = asyncio.run(collect(getattr(obj, handler)(event(command))))
    assert len(response) == 1 and isinstance(response[0], str)
    assert '胜率：75%' in response[0] and '总积分：6.25' in response[0]
    assert '2026-07-02 至 2026-07-03  75%' in response[0]
    assert '2026-07-02  50%' not in response[0]
    assert '查询出错' not in response[0]


def test_record_trend_failure_keeps_card_and_identifies_unavailable_trend(plugin_module, tmp_path, monkeypatch):
    obj, renderer, agg = record_image_fixture(plugin_module, tmp_path, monkeypatch)
    obj.db.get_team_trend.side_effect = RuntimeError('trend query failed')
    response = asyncio.run(collect(obj.record(event('/战绩 七月'))))
    assert isinstance(response[0][0], plugin_module.Image)
    assert renderer.call_args.kwargs['trend_note'] == '趋势暂时不可用'
    assert renderer.call_args.args[3] == plugin_module.stats.build_record_metrics(agg, team=True)


def test_record_draw_only_and_raid_only_have_no_fabricated_trend(plugin_module, tmp_path, monkeypatch):
    obj, renderer, _ = record_image_fixture(plugin_module, tmp_path, monkeypatch)
    obj.db.get_player_record.return_value = dict(wins=0, losses=0, draws=2, total=2, raid_points=5)
    obj.db.get_player_trend.return_value = [('2026-07-01', 0, 0)]
    asyncio.run(collect(obj.record(event('/战绩 云玩家 七月'))))
    assert renderer.call_args.args[4] == [] and renderer.call_args.kwargs['trend_note'] is None
    assert dict(renderer.call_args.args[3])['踢馆积分'] == '5'


@pytest.mark.parametrize('case', ['no_user', 'no_ids', 'banned', 'unbound', 'query_failed'])
def test_my_record_preconditions_and_query_errors_do_not_render(plugin_module, tmp_path, monkeypatch, case):
    obj, renderer, _ = record_image_fixture(plugin_module, tmp_path, monkeypatch)
    if case == 'no_user':
        obj.db.get_user_by_qq.return_value = None
    elif case == 'no_ids':
        obj.db.get_user_players.return_value = []
    elif case == 'banned':
        obj.db.get_group_ban.return_value = True
    elif case == 'unbound':
        obj.db.get_group_home.return_value = None
    else:
        obj.db.get_players_aggregate.side_effect = RuntimeError('stats query failed')
    response = asyncio.run(collect(obj.my_record(event('/我的战绩'))))
    assert response and isinstance(response[0], str)
    renderer.assert_not_called()
    obj.db.get_players_trend.assert_not_awaited()


def test_record_images_use_unique_paths_for_concurrent_requests(plugin_module, tmp_path, monkeypatch):
    obj, renderer, _ = record_image_fixture(plugin_module, tmp_path, monkeypatch)
    async def run():
        await asyncio.gather(collect(obj.record(event('/战绩 七月'))), collect(obj.record(event('/战绩 七月'))))
    asyncio.run(run())
    assert renderer.call_args_list[0].args[5] != renderer.call_args_list[1].args[5]


@pytest.mark.parametrize('handler', ['record', 'my_record'])
@pytest.mark.parametrize('visible', [[], ['示例 玩家'], ['示例 玩家', '萌新']])
@pytest.mark.parametrize('text_fallback', [False, True])
def test_user_record_only_displays_active_ids_without_changing_aggregate_or_trend(
        plugin_module, tmp_path, monkeypatch, handler, visible, text_fallback):
    obj, renderer, agg = record_image_fixture(plugin_module, tmp_path, monkeypatch)
    bound = ['示例 玩家', '萌新', '未出场示例']
    obj.db.get_user_players.return_value = bound
    obj.db.resolve_role.return_value = {'user_name': '云玩家', 'players': bound}
    obj.db.get_players_aggregate.side_effect = None
    obj.db.get_players_aggregate.return_value = {**agg, 'active_players': visible}
    if text_fallback:
        renderer.side_effect = OSError('render failed')
    command = '/我的战绩 七月' if handler == 'my_record' else '/战绩 云玩家 七月'
    response = asyncio.run(collect(getattr(obj, handler)(event(command))))
    assert renderer.call_args.kwargs['players'] == visible
    assert renderer.call_args.args[3] == plugin_module.stats.build_record_metrics(agg)
    expected = visible if len(visible) > 1 else []
    assert [row[0] for row in renderer.call_args.kwargs['details']] == expected
    assert [c.args[1] for c in obj.db.get_player_record.await_args_list] == expected
    if text_fallback:
        assert '未出场示例' not in response[0]
        assert ('参赛 ID：' in response[0]) == bool(visible)
        for name in bound:
            if name not in visible:
                assert name not in response[0]
    obj.db.get_players_aggregate.assert_awaited_once_with('a队', bound, '2026-07-01', '2026-07-31')
    obj.db.get_players_trend.assert_awaited_once_with('a队', bound, '2026-07-01', '2026-07-31')
    assert obj.db.get_user_players.return_value == bound


def test_unclosed_quote_does_not_partially_bind(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj._require_home = AsyncMock(return_value=(None, 'KC'))
    obj.db.bind_player_to_self = AsyncMock()
    response = asyncio.run(collect(obj.bind_id(event('/绑定ID 红莲 "ice boundary'))))
    assert '引号' in response[0]
    obj.db.bind_player_to_self.assert_not_awaited()


def test_team_admin_can_delete_reports_and_reset_settlement_without_qq_role(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.db.is_team_admin.return_value = True
    original = '战队: KC VS DYG\r\n云玩家  2:1  萌新  \n'
    obj.db.delete_group_report = AsyncMock(side_effect=[None, (123, original)])
    obj.db.clear_settlement = AsyncMock(return_value=1)
    ev = event('/战报删除 123')
    ev.get_group.return_value = SimpleNamespace(group_owner='20002', group_admins=[])
    response = asyncio.run(collect(obj.delete(ev, '123')))
    assert '✅' in response[0] and 'ID 123' in response[0] and response[0].endswith(original)
    assert [(call.args, call.kwargs) for call in obj.db.delete_group_report.await_args_list] == [
        (('100', 123), {'submitter': '10001'}), (('100', 123), {}),
    ]
    ev.get_message_str = lambda: '/重置结算 7月'
    response = asyncio.run(collect(obj.reset_settle(ev)))
    assert '重置好' in response[0]
    obj.db.clear_settlement.assert_awaited_once()
    assert obj.db.clear_settlement.await_args.args[0] == 'KC'


@pytest.mark.parametrize('owns_report', [True, False])
def test_non_admin_report_deletion_is_scoped_to_the_submitter(plugin_module, tmp_path, owns_report):
    obj = plugin(plugin_module, tmp_path)
    original = '战队: KC VS DYG\n云玩家  2:1  萌新'
    obj._is_manager = AsyncMock(return_value=False)
    obj.db.delete_group_report = AsyncMock(return_value=(321, original) if owns_report else None)
    ev = event('/战报删除 321')
    reply, = asyncio.run(collect(obj.delete(ev, '321')))
    obj.db.delete_group_report.assert_awaited_once_with('100', 321, submitter='10001')
    if owns_report:
        assert 'ID 321' in reply and reply.endswith(original)
        obj._is_manager.assert_not_awaited()
    else:
        assert '删除他人战报需要管理权限' in reply and '提交原文' not in reply
        obj._is_manager.assert_awaited_once_with(ev)


@pytest.mark.parametrize('original', ['战队: KC VS DYG\r\n云玩家  2:1  萌新  \n', None])
def test_undo_returns_exact_original_or_missing_archive_notice(plugin_module, tmp_path, original):
    obj = plugin(plugin_module, tmp_path)
    obj.db.delete_latest_group_report = AsyncMock(return_value=(123, original))
    ev = event('/战报撤销')
    reply, = asyncio.run(collect(obj.undo(ev)))
    assert 'ID 123' in reply
    assert reply.endswith(original or '这份战报的提交原文未存档。')
    obj.db.delete_latest_group_report.assert_awaited_once_with('100', '10001')
    obj.db.delete_latest_group_report.return_value = None
    reply, = asyncio.run(collect(obj.undo(ev)))
    assert '没有能撤销' in reply


def test_plain_batch_binding_remains_available_when_full_name_does_not_exist(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_player_binding = AsyncMock(return_value=None)
    assert asyncio.run(obj._parse_player_ids('KC', '红莲 蓝大')) == ['红莲', '蓝大']
    assert asyncio.run(obj._parse_player_ids('KC', '"ice boundary" 蓝大')) == ['ice boundary', '蓝大']


def test_export_quoted_space_id_uses_same_player_filter(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.db.resolve_role = AsyncMock(return_value=None)
    obj.db.get_export_rows = AsyncMock(return_value=[{'match_id': 1}])
    obj.db.get_reports_for_export = AsyncMock(return_value=[])
    asyncio.run(collect(obj.export(event('/导出 "ice boundary" 七月 json'))))
    obj.db.resolve_role.assert_awaited_once_with('KC', 'ice boundary')
    obj.db.get_export_rows.assert_awaited_once_with('KC', '2026-07-01', '2026-07-31')


def raid_export_data():
    reports, rows = [], []
    # 友谊胜、踢馆胜负、守馆胜负、无人守馆；所有记录均从本队 a队视角筛选。
    for mid, kind, team_a, team_b, winner, left, right, score_a, score_b in [
        (1, 'friendly', 'a队', 'b队', 'a队', '云玩家', '萌新', 2, 0),
        (2, 'raid', 'a队', 'b队', 'a队', '云玩家', '萌新', 2, 0),
        (3, 'raid', 'a队', 'b队', 'b队', '云玩家', '萌新', 0, 2),
        (4, 'raid', 'b队', 'a队', 'a队', '遗老', '云玩家', 0, 2),
        (5, 'raid', 'b队', 'a队', 'b队', '遗老', '云玩家', 2, 0),
        (6, 'raid', 'a队', 'b队', 'a队', None, None, None, None),
    ]:
        duel = dict(seq=0, round_no=(1 if kind == 'friendly' else 0) if left else None,
                    player_a=left, player_b=right, score_a=score_a, score_b=score_b,
                    a_sub=False, b_sub=False, ruled=False, owner=(kind == 'raid') if left else None)
        header = (f'战队: {team_a} VS {team_b}\n时间: 2026.07.01\n规则: 人头赛\n地点: 100'
                  if kind == 'friendly' else f'{team_a}踢馆{team_b}\n规则：OCG\n2026.07.01\n踢馆开始！')
        reports.append(dict(match_id=mid, kind=kind, home_team='a队', team_a=team_a,
                            team_b=team_b, winner=winner, match_time='2026-07-01',
                            rule='人头赛' if kind == 'friendly' else 'OCG', location='100',
                            raw_text=header, submitted_by='10001', submitted_name='提交者',
                            duels=[duel] if left else []))
        rows.append(dict(match_id=mid, group_id='100', kind=kind, team_a=team_a,
                         team_b=team_b, match_time='2026-07-01', rule='OCG', location='100',
                         result='A' if (score_a or 0) > (score_b or 0) else 'B', **duel))
    return reports, rows


@pytest.mark.parametrize('fmt', ['', 'csv', 'json'])
@pytest.mark.parametrize('suffix,expected', [('', [2, 3, 4, 5, 6]), (' 胜场', [2, 4, 6]), (' 负场', [3, 5])])
@pytest.mark.parametrize('player', ['', ' "示例 玩家"'])
def test_export_raid_type_and_outcome_in_all_formats(plugin_module, tmp_path, monkeypatch, fmt, suffix, expected, player):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_group_home.return_value = 'a队'
    reports, rows = raid_export_data()
    obj.db.resolve_role = AsyncMock(return_value={'players': ['云玩家'], 'user_name': '示例 玩家'})
    obj.db.get_export_rows = AsyncMock(return_value=rows)
    obj.db.get_reports_for_export = AsyncMock(return_value=reports)
    monkeypatch.setattr(plugin_module, 'month_range', lambda month: ('2026-07-01', '2026-07-31'))
    response = asyncio.run(collect(obj.export(event('/导出 踢馆' + suffix + player + (' '+fmt if fmt else '')))))
    if player:
        expected = [mid for mid in expected if mid != 6]  # 无人守馆没有个人对局。
        obj.db.resolve_role.assert_awaited_once_with('a队', '示例 玩家')
    else:
        obj.db.resolve_role.assert_not_awaited()
    obj.db.get_reports_for_export.assert_awaited_once_with('a队', '2026-07-01', '2026-07-31')
    if fmt:
        output = Path(response[0][1].file)
        if fmt == 'json':
            data = json.loads(output.read_text())
            assert [r['match_id'] for r in data] == expected
            assert all(r['kind'] == 'raid' for r in data)
        else:
            with output.open(encoding='utf-8-sig', newline='') as stream:
                data = list(csv.DictReader(stream))
            assert [int(r['战报ID']) for r in data] == expected
            assert all(r['战报类型'] == '踢馆' for r in data)
            assert all(r['防守方馆主'] == ('是' if r['玩家A'] else '') for r in data)
    else:
        nodes = response[0][0].args[0]
        texts = [node.content[0].args[0] for node in nodes]
        assert texts == [plugin_module.lineup.report_to_text(r) for r in reports if r['match_id'] in expected]
        assert '踢馆' in response[-1] and f'{len(expected)} 份' in response[-1]


@pytest.mark.parametrize('fmt', ['', 'json'])
def test_export_raid_with_only_friendly_data_returns_no_match(plugin_module, tmp_path, fmt):
    obj = plugin(plugin_module, tmp_path)
    reports, rows = raid_export_data()
    obj.db.get_export_rows = AsyncMock(return_value=rows[:1])
    obj.db.get_reports_for_export = AsyncMock(return_value=reports[:1])
    response = asyncio.run(collect(obj.export(event('/导出 踢馆 '+fmt))))
    assert len(response) == 1 and '没有符合' in response[0]
    assert not list(tmp_path.rglob('*.json'))


def test_export_without_type_only_includes_friendly(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    reports, _ = raid_export_data()
    obj.db.get_reports_for_export = AsyncMock(return_value=reports)
    response = asyncio.run(collect(obj.export(event('/导出'))))
    nodes = response[0][0].args[0]
    assert len(nodes) == 1
    assert nodes[0].content[0].args[0] == plugin_module.lineup.report_to_text(reports[0])
    assert '友谊' in response[-1]


@pytest.mark.parametrize('fmt', ['', 'csv', 'json'])
@pytest.mark.parametrize('outcome', ['', '全部', '胜场', '负场'])
def test_default_export_outcomes_never_include_raid(plugin_module, tmp_path, fmt, outcome):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_group_home.return_value = 'a队'
    reports, rows = raid_export_data()
    obj.db.get_reports_for_export = AsyncMock(return_value=reports)
    obj.db.get_export_rows = AsyncMock(return_value=rows)
    response = asyncio.run(collect(obj.export(event(f'/战报导出 {outcome} 七月 {fmt}'))))
    if outcome == '负场':
        assert len(response) == 1 and '没有符合' in response[0]
        assert not list(tmp_path.rglob('*.csv')) and not list(tmp_path.rglob('*.json'))
    elif fmt == 'json':
        data = json.loads(Path(response[0][1].file).read_text())
        assert [r['match_id'] for r in data] == [1]
        assert data[0]['kind'] == 'friendly'
    elif fmt == 'csv':
        with Path(response[0][1].file).open(encoding='utf-8-sig', newline='') as stream:
            data = list(csv.DictReader(stream))
        assert [r['战报ID'] for r in data] == ['1']
        assert data[0]['战报类型'] == '友谊'
    else:
        nodes = response[0][0].args[0]
        assert len(nodes) == 1
        assert nodes[0].content[0].args[0] == plugin_module.lineup.report_to_text(reports[0])


@pytest.mark.parametrize('fmt', ['', 'csv', 'json'])
def test_default_export_with_only_raid_returns_no_match(plugin_module, tmp_path, fmt):
    obj = plugin(plugin_module, tmp_path)
    reports, rows = raid_export_data()
    obj.db.get_reports_for_export = AsyncMock(return_value=reports[1:])
    obj.db.get_export_rows = AsyncMock(return_value=rows[1:])
    response = asyncio.run(collect(obj.export(event('/导出 '+fmt))))
    assert len(response) == 1 and '没有符合' in response[0]


def test_trend_follows_crest_setting_on_each_request(plugin_module, tmp_path, monkeypatch):
    obj, _, _ = record_image_fixture(plugin_module, tmp_path, monkeypatch)
    render = Mock(return_value=tmp_path / 'trend.png')
    monkeypatch.setattr(plugin_module.chart, 'make_trend_chart', render)
    for setting in (None, True, False):
        if setting is not None:
            obj.config['show_chart_crest'] = setting
        asyncio.run(collect(obj.trend(event('/趋势 云玩家 七月'))))
    assert [call.kwargs['show_crest'] for call in render.call_args_list] == [False, True, False]


@pytest.mark.parametrize('suffix', ['', ' 7'])
@pytest.mark.parametrize('name', ['踢馆', '已发送', '未发送'])
def test_trend_keeps_raid_word_as_player_name(plugin_module, tmp_path, suffix, name):
    obj = plugin(plugin_module, tmp_path)
    obj.db.resolve_role = AsyncMock(return_value=None)
    obj.db.get_player_trend = AsyncMock(return_value=[])
    obj.db.get_team_trend = AsyncMock(return_value=[])
    asyncio.run(collect(obj.trend(event('/趋势 '+name+suffix))))
    obj.db.resolve_role.assert_awaited_once_with('KC', name)


@pytest.mark.parametrize('fmt', ['', 'csv', 'json'])
@pytest.mark.parametrize('selector', ['', '已发送', '未发送'])
@pytest.mark.parametrize('kind', ['', '踢馆'])
def test_export_separates_sent_and_unsent_without_marking(plugin_module, tmp_path, fmt, selector, kind):
    obj = plugin(plugin_module, tmp_path)
    reports, rows = raid_export_data()
    reports.append({**reports[0], 'match_id': 7, 'match_time': '2026-07-02',
                    'raw_text': reports[0]['raw_text'].replace('2026.07.01', '2026.07.02')})
    rows.append({**rows[0], 'match_id': 7, 'match_time': '2026-07-02'})
    for r in reports + rows:
        r['export_sent'] = r['match_id'] in (2, 4, 7)
    obj.db.get_reports_for_export = AsyncMock(return_value=reports)
    obj.db.get_export_rows = AsyncMock(return_value=rows)
    obj.db.set_reports_export_sent_through = AsyncMock()
    response = asyncio.run(collect(obj.export(event(f'/导出 {kind} {selector} {fmt}'))))
    expected = [('未发送', [3, 5, 6]), ('已发送', [2, 4])] if kind else [('未发送', [1]), ('已发送', [7])]
    if selector:
        expected = [(label, ids) for label, ids in expected if label == selector]
    for i, (label, ids) in enumerate(expected):
        if fmt:
            assert label in response[i][0].args[0]
            path = Path(response[i][1].file)
            assert label in path.name
            if fmt == 'json':
                data = json.loads(path.read_text())
                assert [r['match_id'] for r in data] == ids
                assert all(bool(r['export_sent']) == (label == '已发送') for r in data)
            else:
                with path.open(encoding='utf-8-sig', newline='') as f:
                    data = list(csv.DictReader(f))
                assert [int(r['战报ID']) for r in data] == ids
                assert all(r['发送状态'] == label for r in data)
        else:
            nodes = response[i][0].args[0]
            assert [int(n.name.rsplit(' ', 1)[1]) for n in nodes] == ids
            assert all(f' · {label} · ' in n.name for n in nodes)
            assert [n.content[0].args[0] for n in nodes] == [
                plugin_module.lineup.report_to_text(r) for r in reports if r['match_id'] in ids]
    assert len(response) == len(expected) + (0 if fmt else 1)
    obj.db.set_reports_export_sent_through.assert_not_awaited()


def test_export_status_groups_each_obey_node_limit(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    reports, _ = raid_export_data()
    obj.db.get_reports_for_export = AsyncMock(return_value=[
        {**reports[0], 'match_id': i+1, 'export_sent': bool(i % 2)} for i in range(203)])
    response = asyncio.run(collect(obj.export(event('/导出'))))
    assert [len(part[0].args[0]) for part in response[:-1]] == [100, 2, 100, 1]
    for part in response[:-1]:
        assert len({n.name.split(' · ')[1] for n in part[0].args[0]}) == 1


@pytest.mark.parametrize('fmt', ['csv', 'json'])
def test_export_file_group_uses_same_status_snapshot_as_filter(plugin_module, tmp_path, fmt):
    obj = plugin(plugin_module, tmp_path)
    reports, rows = raid_export_data()
    reports[1]['export_sent'] = True  # 两次查询之间完成了标记。
    rows[1]['export_sent'] = False
    obj.db.get_reports_for_export = AsyncMock(return_value=reports)
    obj.db.get_export_rows = AsyncMock(return_value=rows)
    response = asyncio.run(collect(obj.export(event('/导出 已发送 踢馆 胜场 '+fmt))))
    assert len(response) == 1
    assert '已发送' in response[0][0].args[0]
    path = Path(response[0][1].file)
    if fmt == 'json':
        assert json.loads(path.read_text())[0]['export_sent'] is True
    else:
        with path.open(encoding='utf-8-sig', newline='') as stream:
            assert list(csv.DictReader(stream))[0]['发送状态'] == '已发送'


@pytest.mark.parametrize('sent', [True, False])
@pytest.mark.parametrize('prefix', ['', '/'])
def test_mark_export_uses_one_cutoff_id_and_team_scope(plugin_module, tmp_path, sent, prefix):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_group_home.return_value = 'a队'
    obj.db.set_reports_export_sent_through = AsyncMock(return_value=240)
    obj.db.get_reports_for_export = AsyncMock()
    command = '标记已发送' if sent else '标记未发送'
    handler = obj.mark_export_sent if sent else obj.mark_export_unsent
    ev = event(prefix+command+' 345')
    response = asyncio.run(collect(handler(ev)))
    assert '✅' in response[0] and 'a队' in response[0] and '345 及之前' in response[0]
    obj.db.set_reports_export_sent_through.assert_awaited_once_with('a队', 345, sent)
    obj.db.get_reports_for_export.assert_not_awaited()
    obj.db.insert_report.assert_not_awaited()
    ev.bot.call_action.assert_not_awaited()


@pytest.mark.parametrize('payload', ['', '0', '-1', 'abc', str(2**63), '1 2', '1,2', '1，2', '1 '*101])
@pytest.mark.parametrize('sent', [True, False])
def test_mark_invalid_or_multiple_cutoffs_never_writes(plugin_module, tmp_path, payload, sent):
    obj = plugin(plugin_module, tmp_path)
    obj.db.set_reports_export_sent_through = AsyncMock()
    command = '标记已发送' if sent else '标记未发送'
    handler = obj.mark_export_sent if sent else obj.mark_export_unsent
    response = asyncio.run(collect(handler(event('/'+command+' '+payload))))
    assert '用法' in response[0] and '截止战报ID' in response[0]
    obj.db.set_reports_export_sent_through.assert_not_awaited()


@pytest.mark.parametrize('sent', [True, False])
def test_mark_quote_without_cutoff_only_shows_usage(plugin_module, tmp_path, sent):
    obj = plugin(plugin_module, tmp_path)
    obj.db.set_reports_export_sent_through = AsyncMock()
    obj._extract_reply_reports = AsyncMock()
    command = '标记已发送' if sent else '标记未发送'
    handler = obj.mark_export_sent if sent else obj.mark_export_unsent
    ev = event('/'+command, messages=[plugin_module.Reply(id='42')])
    response = asyncio.run(collect(handler(ev)))
    assert '用法' in response[0]
    obj.db.set_reports_export_sent_through.assert_not_awaited()
    obj._extract_reply_reports.assert_not_awaited()
    ev.bot.call_action.assert_not_awaited()


@pytest.mark.parametrize('failure', [ValueError('截止战报不存在或不属于本战队喵。'), RuntimeError('DB failed')])
def test_mark_cutoff_failure_does_not_claim_success(plugin_module, tmp_path, failure):
    obj = plugin(plugin_module, tmp_path)
    obj.db.set_reports_export_sent_through = AsyncMock(side_effect=failure)
    response = asyncio.run(collect(obj.mark_export_sent(event('/标记已发送 123'))))
    assert '❌' in response[0] and '✅' not in response[0]
    obj.db.set_reports_export_sent_through.assert_awaited_once_with('KC', 123, True)


@pytest.mark.parametrize('sent', [True, False])
def test_mark_cutoff_repeated_with_zero_changed_rows_is_success(plugin_module, tmp_path, sent):
    obj = plugin(plugin_module, tmp_path)
    obj.db.set_reports_export_sent_through = AsyncMock(return_value=0)
    handler = obj.mark_export_sent if sent else obj.mark_export_unsent
    command = '标记已发送' if sent else '标记未发送'
    response = asyncio.run(collect(handler(event('/'+command+' 123'))))
    assert '✅' in response[0] and '123 及之前' in response[0]


@pytest.mark.parametrize('case', ['non_admin', 'private', 'banned', 'unbound'])
def test_mark_export_rejects_unauthorized_or_unconfigured_context(plugin_module, tmp_path, case):
    obj = plugin(plugin_module, tmp_path)
    ev = event('/标记已发送 1', group='' if case == 'private' else '100')
    obj.db.set_reports_export_sent_through = AsyncMock()
    if case == 'non_admin':
        obj._is_manager = AsyncMock(return_value=False)
    elif case == 'banned':
        obj.db.get_group_ban.return_value = True
    elif case == 'unbound':
        obj.db.get_group_home.return_value = None
    response = asyncio.run(collect(obj.mark_export_sent(ev)))
    assert response
    obj.db.set_reports_export_sent_through.assert_not_awaited()


@pytest.mark.parametrize('role', ['友谊群','战报群','主群'])
def test_help_shows_group_workflow_instead_of_command_catalog(plugin_module, tmp_path, role):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_group_chat_type_setting.return_value = role
    response = asyncio.run(collect(obj.help_cmd(event('/帮助'))))
    assert len(response) == 1
    assert role+'操作流程' in response[0]
    assert '①' in response[0] and '②' in response[0]
    assert '本群设置' not in response[0]


@pytest.mark.parametrize('home', [None, 'KC'])
def test_unconfigured_help_only_shows_match_workflow(plugin_module, tmp_path, home):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_group_home.return_value = home
    obj.db.get_group_chat_type_setting.return_value = None
    response = asyncio.run(collect(obj.help_cmd(event('/帮助'))))
    assert '友谊群操作流程' in response[0]
    assert len(response) == 1
    for unwanted in ['本群设置', '/绑定战队', '/群聊属性', '/设置战队管理员', '尚未明确设置', '默认友谊群', '战队：未绑定']:
        assert unwanted not in response[0]


@pytest.mark.parametrize('home,role', [(None,None), ('KC',None), (None,'主群')])
def test_require_home_returns_actionable_setup_for_incomplete_group(plugin_module,tmp_path,home,role):
    obj = plugin(plugin_module,tmp_path)
    obj.db.get_group_home.return_value = home
    obj.db.get_group_chat_type_setting.return_value = role
    obj.db.get_player_ranking = AsyncMock()
    response = asyncio.run(collect(obj.ranking(event('/排行'))))
    assert '本群设置' in response[0]
    assert '请联系超管或本队战队管理员' in response[0]
    assert '/设置战队管理员' not in response[0]
    obj.db.get_player_ranking.assert_not_awaited()


def test_export_also_requires_explicit_group_configuration(plugin_module,tmp_path):
    obj = plugin(plugin_module,tmp_path)
    obj.db.get_group_chat_type_setting.return_value = None
    obj.db.get_export_rows = AsyncMock()
    response = asyncio.run(collect(obj.export(event('/导出 json'))))
    assert '本群设置' in response[0]
    assert '/群聊属性 主群' in response[0]
    obj.db.get_export_rows.assert_not_awaited()


def test_missing_submission_setup_explains_report_group_steps(plugin_module,tmp_path):
    obj = plugin(plugin_module,tmp_path)
    obj.db.get_group_chat_type_setting.return_value = None
    response = asyncio.run(collect(obj.submit_report(event('/发送\n'+report()))))
    assert '本群设置' in response[0]
    assert '/群聊属性 战报群' in response[0]
    obj.db.insert_report.assert_not_awaited()


def test_setting_type_immediately_displays_selected_workflow(plugin_module,tmp_path):
    obj = plugin(plugin_module,tmp_path)
    obj.config['super_admin'] = '10001'
    obj.db.set_group_chat_type = AsyncMock()
    for role in ['友谊群','战报群','主群']:
        response = asyncio.run(collect(obj.set_chat_type(event('/群聊属性 '+role),role)))
        assert '✅' in response[0]
        assert role+'操作流程' in response[1]
        assert '本群设置' not in response[1]
    response = asyncio.run(collect(obj.set_chat_type(event('/群聊属性 友谊群'),'友谊群')))
    assert '友谊群操作流程' in response[1]
    assert obj.db.set_group_chat_type.await_args.args[1] == '友谊群'


def test_bind_team_displays_remaining_setup_and_default_match_workflow(plugin_module,tmp_path):
    obj = plugin(plugin_module,tmp_path)
    obj.config['super_admin'] = '10001'
    obj.db.get_group_home.return_value = None
    obj.db.get_group_chat_type_setting.return_value = None
    obj.db.set_group_home = AsyncMock()
    obj.db.backfill_group_home = AsyncMock()
    response = asyncio.run(collect(obj.bind_home(event('/绑定战队 KC'))))
    assert '✅' in response[0]
    assert '战队：KC' in response[1]
    assert '友谊群操作流程' in response[1]
    assert '/群聊属性' in response[1]


def test_help_preview_and_all_do_not_change_group_type(plugin_module,tmp_path):
    obj = plugin(plugin_module,tmp_path)
    obj.db.get_group_chat_type_setting.return_value = None
    obj.db.get_group_home.return_value = None
    obj.db.set_group_chat_type = AsyncMock()
    preview = asyncio.run(collect(obj.help_cmd(event('/帮助 主群'),'主群')))
    assert '主群操作流程预览' in preview[0]
    assert '本群：主群' not in preview[0]
    all_guides = asyncio.run(collect(obj.help_cmd(event('/帮助 全部'),'全部')))
    assert len(all_guides) == 3
    assert all('操作流程' in text for text in all_guides)
    obj.db.set_group_chat_type.assert_not_awaited()
    reference = asyncio.run(collect(obj.help_cmd(event('/帮助 命令'),'命令')))
    assert '▎排表' in reference[0] and '▎用户与参赛ID' in reference[0]


def test_help_still_works_when_database_is_unavailable(plugin_module,tmp_path):
    obj = plugin(plugin_module,tmp_path)
    obj.db_ready = False
    response = asyncio.run(collect(obj.help_cmd(event('/帮助'))))
    assert '暂时读不到本群设置' in response[0]
    assert '友谊群操作流程预览' in response[1]
    obj.db.get_group_home.assert_not_awaited()
    obj.db.get_group_chat_type_setting.assert_not_awaited()


def test_help_does_not_mistake_database_error_for_unbound_group(plugin_module,tmp_path):
    obj = plugin(plugin_module,tmp_path)
    obj.db.get_group_home.side_effect = RuntimeError('offline')
    response = asyncio.run(collect(obj.help_cmd(event('/帮助'))))
    assert '暂时读不到' in response[0]
    assert '战队：未绑定' not in '\n'.join(response)


def test_disabled_group_cannot_bypass_ban_through_help(plugin_module,tmp_path):
    obj = plugin(plugin_module,tmp_path)
    obj.db.get_group_ban.return_value = True
    response = asyncio.run(collect(obj.help_cmd(event('/帮助'))))
    assert len(response) == 1 and '禁用' in response[0]
    assert '操作流程' not in response[0]


def test_private_help_is_general_and_cannot_submit(plugin_module,tmp_path):
    obj = plugin(plugin_module,tmp_path)
    response = asyncio.run(collect(obj.help_cmd(event('/帮助',group=''))))
    assert '请到' in response[0] and '私聊不能提交' in response[0]
    assert '友谊群操作流程预览' in response[1]


@pytest.fixture
def settlement_batch(plugin_module, tmp_path, monkeypatch):
    from datetime import datetime
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 2)
    monkeypatch.setattr(plugin_module, 'datetime', Clock)
    monkeypatch.setattr(sys.modules[plugin_module.settle_month_range.__module__], 'datetime', Clock)
    obj = plugin(plugin_module, tmp_path)
    obj._require_home = AsyncMock(return_value=(None, 'a队'))
    obj._is_manager = AsyncMock(return_value=True)
    obj.db.get_player_ranking = AsyncMock(return_value=[
        dict(player='云玩家', total_points=100, wins=10, total=12),
        dict(player='萌新', total_points=20, wins=8, total=12)])
    obj.db.get_settlement_entries = AsyncMock(return_value=[])
    obj.db.set_settlements = AsyncMock()
    obj.db.get_qq_ids_by_names = AsyncMock(return_value={'云玩家': '10001'})
    ev = event('/结算 7月 8月 7月 2')
    ev.get_platform_name = lambda: 'aiocqhttp'
    ev.get_self_id = lambda: '10002'
    return obj, ev


@pytest.mark.parametrize('payload,months,ranks', [
    ('', [None], 4), ('七月 八月', [7, 8], 4), ('7月,8月、九月，7月 12', [7, 8, 9], 12),
    ('12 时间=7月 8月', [7, 8], 12)])
def test_settlement_multiple_month_argument_parsing(plugin_module, payload, months, ranks):
    assert plugin_module._parse_settle_args(payload) == (months, ranks)


@pytest.mark.parametrize('payload', ['7月abc', '7月 4 8', '8月 13月', '7-9月'])
def test_settlement_rejects_ambiguous_or_invalid_arguments(plugin_module, payload):
    with pytest.raises(ValueError):
        plugin_module._parse_settle_args(payload)


def test_settlement_batch_saves_each_month_then_publishes_one_full_notice(settlement_batch):
    obj, ev = settlement_batch
    order = []
    async def saved(*args):
        order.append('saved')
    async def published(*args, **kwargs):
        order.append('notice')
        return None
    obj.db.set_settlements.side_effect = saved
    ev.bot.call_action.side_effect = published
    response = asyncio.run(collect(obj.settle(ev)))
    assert order == ['saved', 'notice']
    home, settlements = obj.db.set_settlements.await_args.args
    assert home == 'a队'
    assert [key for key, _ in settlements] == ['2026-07', '2026-08']
    assert all([e['bonus'] for e in entries] == [130, 60] for _, entries in settlements)
    assert [c.args for c in obj.db.get_player_ranking.await_args_list] == [
        ('a队', '2026-07-01', '2026-07-31', 1, None),
        ('a队', '2026-08-01', '2026-08-31', 1, None)]
    assert all(c.kwargs == {'team': 'a队'} for c in obj.db.get_player_ranking.await_args_list)
    ev.bot.call_action.assert_awaited_once()
    assert ev.bot.call_action.await_args.args == ('_send_group_notice',)
    params = ev.bot.call_action.await_args.kwargs
    assert params['group_id'] == 100 and params['self_id'] == 10002
    assert params['confirm_required'] == 1 and params['tip_window_type'] == 0
    content = params['content']
    assert all(s in content for s in ['2026年7月', '2026年8月', '云玩家  奖金260', '萌新  奖金120', '总计 380', '领取'])
    assert sum(type(c).__name__ == 'At' for c in response[0]) == 1
    obj.db.get_qq_ids_by_names.assert_awaited_once_with('a队', ['云玩家', '萌新'])


def test_settlement_unchanged_months_still_included_in_real_group_notice(settlement_batch):
    obj, ev = settlement_batch
    obj.db.get_settlement_entries.return_value = [dict(rank_no=1, player='云玩家'), dict(rank_no=2, player='萌新')]
    response = asyncio.run(collect(obj.settle(ev)))
    ev.bot.call_action.assert_awaited_once()
    assert '2026年7月' in ev.bot.call_action.await_args.kwargs['content']
    assert all(type(c).__name__ != 'At' for c in response[0])
    obj.db.get_qq_ids_by_names.assert_not_awaited()


@pytest.mark.parametrize('failure', [RuntimeError('permission denied'), asyncio.TimeoutError()])
def test_settlement_notice_failure_does_not_undo_or_misreport_saved_result(settlement_batch, failure):
    obj, ev = settlement_batch
    ev.bot.call_action.side_effect = failure
    response = asyncio.run(collect(obj.settle(ev)))
    obj.db.set_settlements.assert_awaited_once()
    ev.bot.call_action.assert_awaited_once()
    text = ''.join(c.args[0] for c in response[0] if type(c).__name__ == 'Plain')
    assert '结算完成' in text and '结算已保存' in text and '结算出错' not in text
    assert ('未确认' if isinstance(failure, asyncio.TimeoutError) else '公告发布失败') in text


def test_settlement_notice_error_envelope_is_not_reported_as_success(settlement_batch):
    obj, ev = settlement_batch
    ev.bot.call_action.return_value = {'status': 'failed', 'retcode': 100}
    response = asyncio.run(collect(obj.settle(ev)))
    assert '公告发布失败' in response[0][0].args[0]


def test_settlement_current_month_rejects_entire_batch_before_queries(settlement_batch):
    obj, ev = settlement_batch
    ev.get_message_str = lambda: '/结算 7月 11月'
    response = asyncio.run(collect(obj.settle(ev)))
    assert '还没过完' in response[0]
    obj.db.get_player_ranking.assert_not_awaited()
    obj.db.set_settlements.assert_not_awaited()
    ev.bot.call_action.assert_not_awaited()


def test_settlement_nonadmin_multiple_months_only_reads_snapshots(settlement_batch):
    obj, ev = settlement_batch
    obj._is_manager.return_value = False
    obj.db.get_settlement_entries.side_effect = [[dict(rank_no=1, player='云玩家', total_points=10, bonus=30)], []]
    response = asyncio.run(collect(obj.settle(ev)))
    assert '结算查询' in response[0] and '2026年8月' in response[0] and '还没结算' in response[0]
    obj.db.set_settlements.assert_not_awaited()
    obj.db.get_player_ranking.assert_not_awaited()
    ev.bot.call_action.assert_not_awaited()


@pytest.mark.parametrize('stage', ['query', 'save'])
def test_settlement_batch_failure_never_publishes_notice(settlement_batch, stage):
    obj, ev = settlement_batch
    if stage == 'query':
        obj.db.get_player_ranking.side_effect = [obj.db.get_player_ranking.return_value, RuntimeError('query failed')]
    else:
        obj.db.set_settlements.side_effect = RuntimeError('transaction failed')
    response = asyncio.run(collect(obj.settle(ev)))
    assert '结算出错' in response[0]
    ev.bot.call_action.assert_not_awaited()
    if stage == 'query':
        obj.db.set_settlements.assert_not_awaited()


@pytest.mark.parametrize('all_empty', [False, True])
def test_settlement_empty_month_is_skipped_without_overwriting_old_snapshot(settlement_batch, all_empty):
    obj, ev = settlement_batch
    obj.db.get_player_ranking.side_effect = [[], [] if all_empty else obj.db.get_player_ranking.return_value]
    response = asyncio.run(collect(obj.settle(ev)))
    if all_empty:
        obj.db.set_settlements.assert_not_awaited()
        ev.bot.call_action.assert_not_awaited()
        assert '已跳过' in response[0]
    else:
        assert [key for key, _ in obj.db.set_settlements.await_args.args[1]] == ['2026-08']
        assert '2026年7月' not in ev.bot.call_action.await_args.kwargs['content']


def test_reset_settlement_rejects_multiple_months_without_deleting(settlement_batch):
    obj, ev = settlement_batch
    obj.db.clear_settlement = AsyncMock()
    ev.get_message_str = lambda: '/重置结算 7月 8月'
    response = asyncio.run(collect(obj.reset_settle(ev)))
    assert '只指定一个月份' in response[0]
    obj.db.clear_settlement.assert_not_awaited()


def test_settlement_reuses_previous_month_default_and_year_rollover(settlement_batch):
    obj, ev = settlement_batch
    ev.get_message_str = lambda: '/结算 12月'
    asyncio.run(collect(obj.settle(ev)))
    assert obj.db.set_settlements.await_args.args[1][0][0] == '2025-12'
    ev.get_message_str = lambda: '/结算'
    asyncio.run(collect(obj.settle(ev)))
    assert obj.db.set_settlements.await_args.args[1][0][0] == '2026-10'


def test_settlement_qq_lookup_failure_keeps_notice_and_receipt(settlement_batch):
    obj, ev = settlement_batch
    obj.db.get_qq_ids_by_names.side_effect = RuntimeError('lookup failed')
    response = asyncio.run(collect(obj.settle(ev)))
    ev.bot.call_action.assert_awaited_once()
    assert '结算完成' in response[0][0].args[0]
    assert any(type(c).__name__ == 'Plain' and '@云玩家' in c.args[0] for c in response[0])


@pytest.mark.parametrize('blocked', ['private', 'disabled', 'unbound'])
def test_settlement_original_group_guards_prevent_writes_and_notices(settlement_batch, blocked):
    obj, ev = settlement_batch
    del obj._require_home
    if blocked == 'private':
        ev.get_group_id = lambda: ''
    elif blocked == 'disabled':
        obj.db.get_group_ban.return_value = True
    else:
        obj.db.get_group_home.return_value = None
    asyncio.run(collect(obj.settle(ev)))
    obj.db.set_settlements.assert_not_awaited()
    obj.db.get_player_ranking.assert_not_awaited()
    ev.bot.call_action.assert_not_awaited()


def test_settlement_non_onebot_platform_does_not_send_qq_action(settlement_batch):
    obj, ev = settlement_batch
    ev.get_platform_name = lambda: 'webchat'
    response = asyncio.run(collect(obj.settle(ev)))
    obj.db.set_settlements.assert_awaited_once()
    ev.bot.call_action.assert_not_awaited()
    assert '公告发布失败' in response[0][0].args[0]


def test_only_lineup_is_registered_as_an_llm_tool(plugin_module):
    import inspect
    tools = {name: method for name, method in vars(plugin_module.BattleReportPlugin).items()
             if hasattr(method, 'llm_tool_name')}
    assert list(tools) == ['lineup_tool']
    assert tools['lineup_tool'].llm_tool_name == 'battle_report_lineup'
    assert list(inspect.signature(tools['lineup_tool']).parameters) == ['self', 'event', 'lineup_text']
    assert 'lineup_text(string)' in tools['lineup_tool'].__doc__
    assert '不编造名单' in tools['lineup_tool'].__doc__


@pytest.mark.parametrize('rule', ['', '人头赛\n'])
@pytest.mark.parametrize('prefix', ['', '/排表 '])
def test_llm_lineup_uses_command_pipeline_and_sends_unmodified_text_once(plugin_module, tmp_path, rule, prefix):
    obj = plugin(plugin_module, tmp_path)
    obj.config.update(pairing_seed='same-lineup', default_rule='2/3【KOF】')
    obj.db.replace_teams = AsyncMock()
    payload = prefix + rule + 'a队:"示例 玩家" 萌新\nb队:遗老 鸽子'
    ev = event('帮我根据这些名单排表')
    original_text = ev.get_message_str()
    assert asyncio.run(obj.lineup_tool(ev, payload)) is None
    ev.send.assert_awaited_once()
    actual = ev.send.await_args.args[0]
    assert '示例 玩家  0:0  ' in actual and '地点: 100' in actual
    assert '规则: ' + ('人头赛' if rule else '2/3【KOF】') in actual
    assert len(re.findall(r'(?m)^.+  0:0  .+$', actual)) == 2
    ev.stop_event.assert_called_once()
    ev.clear_result.assert_called_once()
    assert ev.get_message_str() == original_text
    obj.db.replace_teams.assert_awaited_once_with('100', [('A队', ['示例 玩家', '萌新']), ('B队', ['遗老', '鸽子'])])
    obj.db.insert_report.assert_not_awaited()
    # 同一规则、名单及种子下，手动 /排表 与工具得到逐字相同的正文。
    command_event = event('/排表 ' + rule + 'a队:"示例 玩家" 萌新\nb队:遗老 鸽子')
    assert asyncio.run(collect(obj.lineup_cmd(command_event))) == []
    assert command_event.send.await_args.args[0] == actual


@pytest.mark.parametrize('blocked', ['private', 'disabled', 'database'])
def test_llm_lineup_cannot_bypass_group_and_database_guards(plugin_module, tmp_path, blocked):
    obj = plugin(plugin_module, tmp_path)
    obj.db.replace_teams = AsyncMock()
    ev = event('帮我排表')
    if blocked == 'private':
        ev.get_group_id = lambda: ''
    elif blocked == 'disabled':
        obj.db.get_group_ban.return_value = True
    else:
        obj.db_ready = False
    result = asyncio.run(obj.lineup_tool(ev, 'a队:云玩家\nb队:萌新'))
    assert ('群里' if blocked == 'private' else '禁用' if blocked == 'disabled' else '数据库') in result
    obj.db.replace_teams.assert_not_awaited()
    ev.send.assert_not_awaited()
    ev.stop_event.assert_not_called()
    ev.clear_result.assert_not_called()


@pytest.mark.parametrize('payload', ['', '人头赛', 'a队:云玩家', 'a队:"示例 玩家\nb队:萌新', '```\na队:云玩家\nb队:萌新\n```'])
def test_llm_lineup_returns_missing_or_invalid_input_without_side_effects(plugin_module, tmp_path, payload):
    obj = plugin(plugin_module, tmp_path)
    obj.db.replace_teams = AsyncMock()
    ev = event('帮我排表')
    response = asyncio.run(obj.lineup_tool(ev, payload))
    assert isinstance(response, str) and response
    obj.db.replace_teams.assert_not_awaited()
    ev.send.assert_not_awaited()
    ev.stop_event.assert_not_called()


def test_llm_lineup_does_not_require_team_binding_or_group_property(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.db.replace_teams = AsyncMock()
    obj.db.get_group_home.return_value = None
    obj.db.get_group_chat_type_setting.return_value = None
    ev = event('排表')
    asyncio.run(obj.lineup_tool(ev, 'a队:云玩家 萌新\nb队:遗老'))
    assert 'TK' in ev.send.await_args.args[0]
    obj.db.get_group_home.assert_not_awaited()
    obj.db.get_group_chat_type_setting.assert_not_awaited()


def test_llm_lineup_send_failure_is_not_retried(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.db.replace_teams = AsyncMock()
    ev = event('帮我排表')
    ev.send.side_effect = RuntimeError('upload failed')
    with pytest.raises(RuntimeError, match='upload failed'):
        asyncio.run(obj.lineup_tool(ev, 'a队:云玩家\nb队:萌新'))
    ev.send.assert_awaited_once()
    obj.db.replace_teams.assert_awaited_once()


@pytest.mark.parametrize('team', ['排表队', '排表'])
def test_llm_lineup_preserves_team_names_starting_with_command_word(plugin_module, tmp_path, team):
    obj = plugin(plugin_module, tmp_path)
    obj.db.replace_teams = AsyncMock()
    ev = event('帮忙排表')
    asyncio.run(obj.lineup_tool(ev, f'{team}:云玩家\nb队:萌新'))
    assert obj.db.replace_teams.await_args.args[1][0][0] == team
    assert f'战队: {team} VS B队' in ev.send.await_args.args[0]


@pytest.fixture
def official_waiting(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_group_home.return_value = None
    obj.db.get_official_identity = AsyncMock(return_value=None)
    api = SimpleNamespace(post_group_message=AsyncMock(return_value={'id': 'sent'}))
    platform = SimpleNamespace(appid='app-A', meta=lambda: SimpleNamespace(name='qq_official'),
                               client=SimpleNamespace(api=api))
    obj.context = SimpleNamespace(get_platform_inst=Mock(return_value=platform))
    ev = event('/等车', group='group-openid')
    ev.get_platform_name = lambda: 'qq_official'
    ev.get_platform_id = lambda: 'platform-A'
    ev.get_sender_id = lambda: 'member-openid'
    ev.get_sender_name = lambda: '云玩家'
    ev.message_obj = SimpleNamespace(raw_message=SimpleNamespace(group_openid='group-openid'), message_id='incoming-1')
    return obj, ev, api, platform


def test_official_group_uses_paired_qq_group_settings_and_ban(official_waiting):
    obj, ev, _, _ = official_waiting
    obj.db.get_group_home.side_effect = {'group-openid': None, '12345': 'KC'}.get
    obj.db.get_group_chat_type_setting.side_effect = {'group-openid': None, '12345': '主群'}.get
    obj.db.get_official_group_qq.return_value = '12345'

    async def run():
        assert await obj._require_home(ev) == (None, 'KC')
        assert await obj._get_group_settings('group-openid', 'app-A') == ('KC', '主群')
        assert await obj._get_group_settings('group-openid') == (None, None)
        obj.db.get_group_ban.side_effect = lambda group: group == '12345'
        error, home = await obj._require_home(ev)
        assert '禁用' in error and home is None
        obj.db.get_official_group_qq.assert_awaited_with('app-A', 'group-openid')

    asyncio.run(run())


@pytest.mark.parametrize('platform,expected', [('qq_official', True), ('qq_official_webhook', True), ('aiocqhttp', True), ('webchat', True)])
def test_waiting_filter_handles_official_commands_and_silent_onebot_guard(plugin_module, platform, expected):
    ev = event('/等车')
    ev.get_platform_name = lambda: platform
    assert plugin_module.OfficialQueueFilter().filter(ev, {}) is expected
    ev.get_message_str = lambda: '今天等车有点久'
    assert plugin_module.OfficialQueueFilter().filter(ev, {}) is (platform in plugin_module.QUEUE_PLATFORMS)


@pytest.mark.parametrize('platform_name', ['qq_official', 'qq_official_webhook'])
@pytest.mark.parametrize('text', [
    '/排行', '/我的战绩', '/我的ID', '/绑定ID 云玩家', '/改名 萌新',
    '/绑定战队 a队', '/群聊属性 主群', '/结算', '/排表 a队:云玩家\nb队:萌新',
    '/第二轮', '/帮助', '/确认关联 AABBCCDDEEFF0011', '/解除官方关联',
    '普通聊天', '', '/未知指令',
])
def test_official_bot_silently_ignores_every_non_queue_message(official_waiting, plugin_module, platform_name, text):
    obj, ev, api, _ = official_waiting
    ev.get_platform_name = lambda: platform_name
    ev.get_message_str = lambda: text
    obj.config['official_queue_enabled'] = False
    obj.db_ready = False
    obj._get_waiting_queues = Mock(side_effect=AssertionError('non-queue message must not access queue'))
    assert plugin_module.OfficialQueueFilter().filter(ev, {})
    asyncio.run(obj.official_queue_cmd(ev))
    ev.stop_event.assert_called_once()
    ev.clear_result.assert_called_once()
    ev.send.assert_not_awaited()
    api.post_group_message.assert_not_awaited()
    obj._get_waiting_queues.assert_not_called()
    obj.db.get_group_ban.assert_not_awaited()
    assert not list(obj.data_dir.iterdir())


@pytest.mark.parametrize('platform_name', ['qq_official', 'qq_official_webhook'])
@pytest.mark.parametrize('text', ['/登录Q音', '/查歌词 示例歌曲', '/点歌 示例歌曲', '1', '普通聊天', '/帮助'])
def test_official_router_preserves_other_plugins_and_excludes_own_handlers(
        official_waiting, plugin_module, platform_name, text):
    obj, ev, api, _ = official_waiting
    ev.get_platform_name = lambda: platform_name
    ev.get_message_str = lambda: text
    obj.config['official_queue_enabled'] = False
    obj.db_ready = False
    obj._get_waiting_queues = Mock(side_effect=AssertionError('not a queue command'))

    gate = SimpleNamespace(handler_module_path=plugin_module.__name__,
                           handler_name='official_queue_cmd', handler=obj.official_queue_cmd)
    own = SimpleNamespace(handler_module_path=plugin_module.__name__,
                          handler_name='ranking', handler=obj.ranking)
    foreign = [SimpleNamespace(handler_module_path='data.plugins.astrbot_plugin_music.main',
                               handler_name=name, handler=AsyncMock())
               for name in ('music_route', 'music_reply')]
    handlers = [gate, own, foreign[0], foreign[1]]
    params = {'music_route': {'song': '示例歌曲'}}
    ev.set_extra('activated_handlers', handlers)
    ev.set_extra('handlers_parsed_params', params)

    asyncio.run(obj.official_queue_cmd(ev))

    assert ev.get_extra('activated_handlers') is handlers
    assert handlers == [gate, *foreign]
    assert ev.get_extra('handlers_parsed_params') is params
    ev.should_call_llm.assert_called_once_with(True)
    ev.stop_event.assert_not_called()
    ev.clear_result.assert_not_called()
    ev.send.assert_not_awaited()
    api.post_group_message.assert_not_awaited()
    obj.db.get_group_ban.assert_not_awaited()
    obj._get_waiting_queues.assert_not_called()
    for handler in foreign:
        handler.handler.assert_not_awaited()


@pytest.mark.parametrize('bound', [False, True])
def test_official_router_with_only_own_handlers_still_stops_silently(
        official_waiting, plugin_module, bound):
    obj, ev, api, _ = official_waiting
    ev.get_message_str = lambda: '/排行'
    gate = SimpleNamespace(handler_module_path=plugin_module.__name__,
                           handler_name='official_queue_cmd', handler=obj.official_queue_cmd)
    own = SimpleNamespace(handler_module_path=plugin_module.__name__ if not bound else 'loader_alias',
                          handler_name='ranking', handler=obj.ranking if bound else type(obj).ranking)
    handlers = [gate, own]
    ev.set_extra('activated_handlers', handlers)
    asyncio.run(obj.official_queue_cmd(ev))
    assert handlers == [gate]
    ev.should_call_llm.assert_called_once_with(True)
    ev.stop_event.assert_called_once()
    ev.clear_result.assert_called_once()
    ev.send.assert_not_awaited()
    api.post_group_message.assert_not_awaited()
    obj.db.get_group_ban.assert_not_awaited()


def set_platform_commands(obj, ev, commands, mode='仅开放勾选指令'):
    ev.get_platform_id = lambda: 'platform-A'
    obj.config['platform_command_profiles'] = [{
        '__template_key': 'platform', 'name': '示例配置', 'platform_ids': ['platform-A'],
        'mode': mode, 'allowed_commands': commands,
    }]


@pytest.mark.parametrize('platform', ['qq_official', 'qq_official_webhook', 'aiocqhttp', 'webchat'])
def test_platform_profile_selectively_keeps_own_handlers_and_foreign_plugins(official_waiting, plugin_module, platform):
    obj, ev, _, _ = official_waiting
    ev.get_platform_name = lambda: platform
    ev.get_message_str = lambda: '/排行'
    set_platform_commands(obj, ev, ['排行'])
    gate = SimpleNamespace(handler_module_path=plugin_module.__name__, handler_name='official_queue_cmd', handler=obj.official_queue_cmd)
    rank = SimpleNamespace(handler_module_path=plugin_module.__name__, handler_name='ranking', handler=obj.ranking)
    submit = SimpleNamespace(handler_module_path=plugin_module.__name__, handler_name='submit_report', handler=obj.submit_report)
    foreign = SimpleNamespace(handler_module_path='other_plugin.main', handler_name='official_queue_cmd', handler=AsyncMock())
    handlers = [gate, rank, submit, foreign]
    ev.set_extra('activated_handlers', handlers)
    asyncio.run(obj.official_queue_cmd(ev))
    assert handlers == [gate, rank, foreign]
    ev.should_call_llm.assert_called_once_with(True)
    ev.stop_event.assert_not_called()
    ev.send.assert_not_awaited()
    obj.db.get_group_ban.assert_not_awaited()


def test_platform_filter_is_installed_before_argument_parsing_and_reinstall_is_idempotent(
        official_waiting, plugin_module):
    obj, ev, _, _ = official_waiting
    ev.get_platform_name = lambda: 'aiocqhttp'
    set_platform_commands(obj, ev, ['排行'])
    registry = sys.modules['astrbot.core.star.star_handler'].star_handlers_registry
    target = next(h for h in registry.handlers if h.handler_name == 'delete')
    original = list(target.event_filters)
    original[0].filter = Mock(side_effect=ValueError('invalid integer argument'))
    target.enabled = False
    obj._install_platform_permissions()
    obj._install_platform_permissions()
    assert len(target.event_filters) == len(original) + 1
    assert target.event_filters[1:] == original
    assert not target.event_filters[0].filter(ev, {})
    original[0].filter.assert_not_called()
    obj.config['platform_command_profiles'][0]['allowed_commands'].append('战报删除')
    assert target.event_filters[0].filter(ev, {})
    obj.db.get_group_ban.assert_not_awaited()


def test_platform_installation_does_not_modify_other_plugins_filters(official_waiting, plugin_module):
    obj, ev, _, _ = official_waiting
    set_platform_commands(obj, ev, [], '全部屏蔽')
    registry = sys.modules['astrbot.core.star.star_handler'].star_handlers_registry
    foreign_filters = [Mock()]
    foreign = SimpleNamespace(handler_module_path='other.main', handler_name='ranking',
                              event_type='message', event_filters=foreign_filters)
    registry.handlers.append(foreign)
    obj._install_platform_permissions()
    assert foreign.event_filters is foreign_filters and len(foreign_filters) == 1


@pytest.mark.parametrize('handler,command,text', [
    ('ranking', '排行', '/排行'),
    ('bind_id', '绑定ID', '/绑定iD MiXeD'),
])
def test_constructor_and_reload_install_current_instance_policy_before_commands(
        plugin_module, tmp_path, monkeypatch, handler, command, text):
    monkeypatch.setattr(plugin_module, 'StarTools', SimpleNamespace(get_data_dir=lambda: tmp_path))
    registry = sys.modules['astrbot.core.star.star_handler'].star_handlers_registry
    target = next(h for h in registry.handlers if h.handler_name == handler)
    ev = event(text)
    ev.get_platform_name = lambda: 'qq_official'
    ev.get_platform_id = lambda: 'platform-A'
    config = {'platform_command_profiles': [{'platform_ids': ['platform-A'],
              'mode': '仅开放勾选指令', 'allowed_commands': [command]}]}
    first = plugin_module.BattleReportPlugin(SimpleNamespace(), config)
    assert target.event_filters[0].filter(ev, {})
    first_filter = target.event_filters[0]
    second = plugin_module.BattleReportPlugin(SimpleNamespace(), {'platform_command_profiles': [
        {'platform_ids': ['platform-A'], 'mode': '全部屏蔽', 'allowed_commands': []}]})
    assert target.event_filters[0] is not first_filter
    assert not target.event_filters[0].filter(ev, {})
    assert sum(bool(getattr(f, '_battle_platform_policy', False)) for f in target.event_filters) == 1
    assert first.db is None and second.db is None


@pytest.mark.parametrize('command', ['/进队等车', '/等车', '/帮助 等车', '/友谊等车帮助', '/呼叫全体', '/等车id MiXeD'])
def test_platform_denied_queue_aliases_are_silent_before_services(official_waiting, command):
    obj, ev, api, _ = official_waiting
    ev.get_message_str = lambda: command
    set_platform_commands(obj, ev, ['排行'])
    obj._get_waiting_queues = Mock(side_effect=AssertionError('denied queue must not run'))
    asyncio.run(obj.official_queue_cmd(ev))
    ev.stop_event.assert_called_once()
    ev.clear_result.assert_called_once()
    ev.send.assert_not_awaited()
    api.post_group_message.assert_not_awaited()
    obj.db.get_group_ban.assert_not_awaited()


@pytest.mark.parametrize('platform_name', ['qq_official', 'qq_official_webhook'])
@pytest.mark.parametrize('template', ['', 'approved-template'])
def test_call_all_uses_native_official_markdown_and_selected_permission(official_waiting, platform_name, template):
    obj, ev, api, platform = official_waiting
    obj._get_waiting_queues().clock = lambda: 0
    ev.get_platform_name = lambda: platform_name
    platform.meta = lambda: SimpleNamespace(name=platform_name)
    ev.get_message_str = lambda: '/呼叫全体'
    ev.message_obj.raw_message.author = {'member_nickname': '群名片<qqbot-at-everyone />'}
    set_platform_commands(obj, ev, ['呼叫全体'])
    obj.config['official_queue_markdown_template_id'] = template
    async def scenario():
        await obj.official_queue_cmd(ev)
        api.post_group_message.assert_awaited_once()
        params = api.post_group_message.await_args.kwargs
        assert params['group_openid'] == 'group-openid' and params['msg_type'] == 2
        markdown = params['markdown']
        text = markdown['params'][0]['values'][0] if template else markdown['content']
        assert text.count('<qqbot-at-everyone />') == 1 and '友谊' in text
        assert text.splitlines()[2].startswith('群名片&lt;')
        assert text.splitlines()[2].endswith(' 1970-01-01 08:00:00')
        assert '**友谊等车**' in text and '当前没有队伍喵。' in text
        rows = params['keyboard']['content']['rows']
        assert [len(row['buttons']) for row in rows] == [3, 3]
        assert all(button['id'] != 'call_all' for row in rows for button in row['buttons'])
        ev.message_obj.message_id = 'incoming-2'
        await obj.official_queue_cmd(ev)
        assert api.post_group_message.await_count == 2
        latest = api.post_group_message.await_args.kwargs['markdown']
        text = latest['params'][0]['values'][0] if template else latest['content']
        assert '冷却中' in text and '<qqbot-at-everyone' not in text
        ev.send.assert_not_awaited()
    asyncio.run(scenario())


@pytest.mark.parametrize('platform_name',['qq_official','qq_official_webhook'])
@pytest.mark.parametrize('template',['','approved-template'])
@pytest.mark.parametrize('failure',[
    RuntimeError('消息发送失败，@全体成员次数超限'),
    {'code':40034142,'message':'消息发送失败，@全体成员次数超限'},
    None,{'id':'misleading-id','code':40034142},
])
def test_call_all_official_send_failure_has_no_cooldown_and_explicit_retry_works(official_waiting,platform_name,template,failure):
    obj,ev,api,platform=official_waiting
    obj._get_waiting_queues().clock = lambda: 0
    ev.get_platform_name=lambda:platform_name
    platform.meta=lambda:SimpleNamespace(name=platform_name)
    ev.get_message_str=lambda:'/呼叫全体'
    set_platform_commands(obj, ev, ['呼叫全体'])
    obj.config['official_queue_markdown_template_id']=template
    async def run():
        api.post_group_message.side_effect=[failure,{'id':'notice'}]
        await obj.official_queue_cmd(ev)
        service=obj._get_waiting_queues();scope=('platform-A','app-A','group-openid')
        assert not service.room(scope).get('call_all_until')
        md=api.post_group_message.await_args.kwargs['markdown']
        text=md['params'][0]['values'][0] if template else md['content']
        assert '未进入冷却' in text and '<qqbot-at-everyone' not in text
        if failure is not None:assert '次数已达上限' in text
        ev.send.assert_not_awaited()
        api.post_group_message.side_effect=None
        ev.message_obj.message_id='explicit-retry'
        await obj.official_queue_cmd(ev)
        assert api.post_group_message.await_count==3
        assert service.room(scope)['call_all_until']>service.clock()
        rows=api.post_group_message.await_args.kwargs['keyboard']['content']['rows']
        assert all(b['id']!='call_all' for r in rows for b in r['buttons'])
    asyncio.run(run())


def test_official_call_all_rechecks_open_hours_after_final_group_check(official_waiting):
    obj, ev, api, _ = official_waiting
    ev.get_message_str = lambda: '/呼叫全体'
    set_platform_commands(obj, ev, ['呼叫全体'])
    now = [16 * 3600 - 1]
    service = obj._get_waiting_queues()
    service.clock = lambda: now[0]

    async def check_ban(group_id):
        if obj.db.get_group_ban.await_count > 1:
            now[0] = 16 * 3600
        return False

    obj.db.get_group_ban.side_effect = check_ban
    asyncio.run(obj.official_queue_cmd(ev))
    api.post_group_message.assert_awaited_once()
    text = api.post_group_message.await_args.kwargs['markdown']['content']
    assert '北京时间 08:00–24:00' in text and '<qqbot-at-everyone' not in text
    assert not service.room(('platform-A', 'app-A', 'group-openid')).get('call_all_until')


@pytest.mark.parametrize('platform', ['qq_official', 'aiocqhttp'])
def test_platform_lineup_permission_cannot_be_bypassed_by_llm_tool(official_waiting, platform):
    obj, ev, _, _ = official_waiting
    ev.get_platform_name = lambda: platform
    set_platform_commands(obj, ev, ['排行'])
    obj._prepare_lineup = AsyncMock(side_effect=AssertionError('denied tool must not prepare'))
    assert asyncio.run(obj.lineup_tool(ev, 'a队:云玩家\nb队:萌新')) is None
    obj._prepare_lineup.assert_not_awaited()
    ev.stop_event.assert_called_once()
    ev.clear_result.assert_called_once()


def test_platform_can_explicitly_enable_official_lineup_tool(official_waiting):
    obj, ev, _, _ = official_waiting
    set_platform_commands(obj, ev, ['排表'])
    obj._prepare_lineup = AsyncMock(return_value=([], SimpleNamespace(template='原格式战报', warnings=[])))
    obj._send_report_text = AsyncMock()
    assert asyncio.run(obj.lineup_tool(ev, 'a队:云玩家\nb队:萌新')) is None
    obj._prepare_lineup.assert_awaited_once_with(ev, 'a队:云玩家\nb队:萌新', ANY)
    obj._send_report_text.assert_awaited_once_with(ev, '原格式战报')


@pytest.mark.parametrize('suffix', ['ID', 'id', 'Id', 'iD'])
def test_platform_queue_routing_preserves_whitespace_inside_quoted_id(official_waiting, plugin_module, suffix):
    obj, ev, _, _ = official_waiting
    ev.get_messages = lambda: [plugin_module.Plain(text=f'/等车{suffix} "MiXeD  玩家"')]
    ev.get_message_str = lambda: f'等车{suffix} "MiXeD 玩家"'
    set_platform_commands(obj, ev, ['等车ID'])
    queue = SimpleNamespace(execute=AsyncMock())
    obj._get_waiting_queues = Mock(return_value=queue)
    asyncio.run(obj.official_queue_cmd(ev))
    args = queue.execute.await_args.args
    assert args[1:3] == ('等车ID', '"MiXeD  玩家"')


@pytest.mark.parametrize('platform_name', ['qq_official', 'qq_official_webhook'])
def test_official_queue_keeps_exclusive_routing_with_foreign_listeners(official_waiting, platform_name):
    obj, ev, api, _ = official_waiting
    ev.get_platform_name = lambda: platform_name
    foreign = SimpleNamespace(handler_module_path='data.plugins.astrbot_plugin_music.main',
                              handler_name='music_route', handler=AsyncMock())
    handlers = [foreign]
    ev.set_extra('activated_handlers', handlers)
    asyncio.run(obj.official_queue_cmd(ev))
    ev.stop_event.assert_called_once()
    ev.clear_result.assert_called_once()
    ev.should_call_llm.assert_not_called()
    foreign.handler.assert_not_awaited()
    api.post_group_message.assert_awaited_once()
    assert ev.get_extra('activated_handlers') is handlers and handlers == [foreign]


@pytest.mark.parametrize('platform_name', ['qq_official', 'qq_official_webhook'])
def test_official_bot_cannot_bypass_queue_only_routing_via_llm_lineup_tool(official_waiting, platform_name):
    obj, ev, api, _ = official_waiting
    ev.get_platform_name = lambda: platform_name
    obj._prepare_lineup = AsyncMock(side_effect=AssertionError('official bot must not generate lineup'))
    assert asyncio.run(obj.lineup_tool(ev, 'a队:云玩家\nb队:萌新')) is None
    obj._prepare_lineup.assert_not_awaited()
    ev.send.assert_not_awaited()
    api.post_group_message.assert_not_awaited()
    ev.stop_event.assert_called_once()
    ev.clear_result.assert_called_once()


@pytest.mark.parametrize('text', [
    '/进队等车', '/发送群号 123456789', '/解散队伍', '/离队', '/解散',
    '/友谊等车', '友谊等车', '/友谊等车帮助', '/帮助 友谊等车', '/战报帮助 友谊等车',
    '/等车', '蹲车', '/我也要等车 C1_abcd1234', '/跑路了再见',
    '/人齐了发车 C1_abcd1234 123456789', '/再开一车',
    '/等车ID "示例 玩家"', '/等车帮助', '/帮助 等车', '帮助 等车',
    '/战报帮助 等车', '战报帮助 等车',
])
@pytest.mark.parametrize('group,ready', [('100', True), ('', True), ('100', False)])
def test_onebot_waiting_commands_stop_silently_before_any_services(plugin_module, tmp_path, text, group, ready):
    obj = plugin(plugin_module, tmp_path)
    obj.db_ready = ready
    obj.config['official_queue_enabled'] = False
    obj._get_waiting_queues = Mock(side_effect=AssertionError('OneBot must not access queues'))
    ev = event(text, group=group)
    ev.get_platform_name = lambda: 'aiocqhttp'
    assert plugin_module.OfficialQueueFilter().filter(ev, {})
    asyncio.run(obj.official_queue_cmd(ev))
    ev.stop_event.assert_called_once()
    ev.clear_result.assert_called_once()
    ev.send.assert_not_awaited()
    ev.bot.call_action.assert_not_awaited()
    obj.db.get_group_ban.assert_not_awaited()
    obj._get_waiting_queues.assert_not_called()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('text', ['你好', '今天等车有点久', '解释一下 /点歌 的用法',
                                  '点歌有什么功能', '1', 'https://example.com/帮助'])
def test_onebot_command_guard_leaves_normal_chat_untouched(plugin_module, text):
    ev = event(text)
    ev.get_platform_name = lambda: 'aiocqhttp'
    assert not plugin_module.OfficialQueueFilter().filter(ev, {})
    ev.stop_event.assert_not_called()


@pytest.mark.parametrize('text', ['/呼叫全体', '呼叫全体'])
def test_call_all_defaults_to_onebot_without_needing_an_at_or_wake_prefix(plugin_module, tmp_path, text):
    obj = plugin(plugin_module, tmp_path)
    obj._get_onebot_call_all().clock = lambda: 0
    obj._get_waiting_queues = Mock(side_effect=AssertionError('must not use official room'))
    ev = event(text, messages=[plugin_module.Plain(text=text)])
    ev.get_platform_name = lambda: 'aiocqhttp'
    ev.get_platform_id = lambda: 'snowluma-A'
    ev.get_self_id = lambda: '90001'
    ev.is_at_or_wake_command = False
    ev.message_obj = SimpleNamespace(message_id='1001', raw_message={
        'sender': {'card':'KC-红莲', 'nickname':'昵称'}})
    ev.bot.call_action.return_value = {'message_id': 77}
    assert plugin_module.OfficialQueueFilter().filter(ev, {'wake_prefix': ['!']})
    async def run():
        await obj.official_queue_cmd(ev)
        ev.bot.call_action.assert_awaited_once_with('send_group_msg', self_id=90001,
            group_id=100, message=[{'type': 'at', 'data': {'qq': 'all'}},
                {'type': 'text', 'data': {'text': '\n来打友谊喵！发送 /友谊等车 查看或创建队伍，一起接友谊～'
                                                   '\nKC-红莲 1970-01-01 08:00:00'}}])
        ev.send.assert_not_awaited()
        ev.message_obj.message_id = '1002'
        await obj.official_queue_cmd(ev)
        assert ev.bot.call_action.await_count == 1
        assert '冷却中' in ev.send.await_args.args[0]
    asyncio.run(run())


def test_onebot_call_all_uses_configured_window_without_extending_cooldown(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.config.update(call_all_start_hour=9, call_all_end_hour=10)
    now = [3599]
    service = obj._get_onebot_call_all()
    service.clock = lambda: now[0]
    ev = event('/呼叫全体')
    ev.get_platform_name = lambda: 'aiocqhttp'
    ev.get_platform_id = lambda: 'snowluma-A'
    ev.get_self_id = lambda: '90001'
    ev.message_obj = SimpleNamespace(message_id='before-opening')
    ev.bot.call_action.return_value = {'message_id': 77}

    async def run():
        await obj.official_queue_cmd(ev)
        assert '09:00–10:00' in ev.send.await_args.args[0]
        ev.bot.call_action.assert_not_awaited()

        now[0] = 7199
        ev.message_obj.message_id = 'before-closing'
        await obj.official_queue_cmd(ev)
        ev.bot.call_action.assert_awaited_once()
        room = service.state['rooms'][service.key(('snowluma-A', '90001', '100'))]
        assert room['until'] == 8999

        now[0] = 7200
        ev.message_obj.message_id = 'after-closing'
        await obj.official_queue_cmd(ev)
        assert '09:00–10:00' in ev.send.await_args.args[0]
        ev.bot.call_action.assert_awaited_once()
        assert room['until'] == 8999

    asyncio.run(run())


@pytest.mark.parametrize('platform', ['qq_official', 'qq_official_webhook'])
def test_call_all_official_is_silent_by_default_even_when_enabled(official_waiting, platform):
    obj, ev, api, _ = official_waiting
    ev.get_platform_name = lambda: platform
    ev.get_message_str = lambda: '/呼叫全体'
    obj._get_waiting_queues = Mock(side_effect=AssertionError('must not access official room'))
    asyncio.run(obj.official_queue_cmd(ev))
    api.post_group_message.assert_not_awaited()
    ev.send.assert_not_awaited()
    obj.db.get_group_ban.assert_not_awaited()


@pytest.mark.parametrize('condition', ['denied', 'banned', 'db', 'disabled', 'private', 'bad_args'])
def test_onebot_call_all_preserves_existing_platform_and_group_checks(plugin_module, tmp_path, condition):
    obj = plugin(plugin_module, tmp_path)
    ev = event('/呼叫全体 其他' if condition == 'bad_args' else '/呼叫全体',
               group='' if condition == 'private' else '100')
    ev.get_platform_name = lambda: 'aiocqhttp'
    ev.get_platform_id = lambda: 'snowluma-A'
    ev.get_self_id = lambda: '90001'
    ev.message_obj = SimpleNamespace(message_id='1001', raw_message={})
    if condition == 'denied':
        obj.config['platform_command_defaults'] = {'aiocqhttp': {'mode': '全部屏蔽'}}
    elif condition == 'banned':
        obj.db.get_group_ban.return_value = True
    elif condition == 'db':
        obj.db_ready = False
    elif condition == 'disabled':
        obj.config['official_queue_enabled'] = False
    asyncio.run(obj.official_queue_cmd(ev))
    ev.bot.call_action.assert_not_awaited()
    assert not (tmp_path / 'onebot_call_all.json').exists()
    if condition == 'denied':
        ev.send.assert_not_awaited()
        obj.db.get_group_ban.assert_not_awaited()


@pytest.mark.parametrize('text', ['/帮助', '/确认关联 AABBCCDDEEFF0011', '/解除官方关联',
                                  '/等车天气', '/帮助 等车 其他', '/未安装指令 参数',
                                  '/点歌 示例歌曲', '帮助', '查ID 云玩家'])
def test_onebot_commands_only_disable_default_llm_and_keep_plugin_dispatch(plugin_module, tmp_path, text):
    obj = plugin(plugin_module, tmp_path)
    obj.db_ready = False
    obj.config['official_queue_enabled'] = False
    obj._get_waiting_queues = Mock(side_effect=AssertionError('not a queue command'))
    ev = event(text)
    ev.get_platform_name = lambda: 'aiocqhttp'
    handlers = [SimpleNamespace(handler_name='other', handler=AsyncMock())]
    params = {'other': {'query': '示例歌曲'}}
    ev.set_extra('activated_handlers', handlers)
    ev.set_extra('handlers_parsed_params', params)
    assert plugin_module.OfficialQueueFilter().filter(ev, {})
    asyncio.run(obj.official_queue_cmd(ev))
    ev.should_call_llm.assert_called_once_with(True)
    ev.stop_event.assert_not_called()
    ev.clear_result.assert_not_called()
    ev.send.assert_not_awaited()
    obj.db.get_group_ban.assert_not_awaited()
    obj._get_waiting_queues.assert_not_called()
    assert ev.get_extra('activated_handlers') is handlers
    assert ev.get_extra('handlers_parsed_params') is params


def test_onebot_guard_reads_original_plain_before_wake_prefix_stripping(plugin_module):
    ev = event('未安装指令 参数', messages=[plugin_module.At(qq='10002'),
                                             plugin_module.Plain(text='/未安装指令 参数')])
    ev.get_platform_name = lambda: 'aiocqhttp'
    assert plugin_module.OfficialQueueFilter().filter(ev, {})
    assert ev.get_message_str() == '未安装指令 参数'
    assert ev.get_messages()[1].text == '/未安装指令 参数'


def test_onebot_guard_discovers_disabled_plugin_commands_aliases_and_live_reload(plugin_module):
    registry = sys.modules['astrbot.core.star.star_handler'].star_handlers_registry
    cls = sys.modules['astrbot.core.star.filter.command'].CommandFilter
    command_filter = cls('点歌', ['选歌'])
    command_filter.filter = Mock(side_effect=AssertionError('must not execute other filters'))
    metadata = SimpleNamespace(event_filters=[command_filter], enabled=False)
    registry.handlers.append(metadata)
    ev = event('选歌 示例歌曲')
    ev.get_platform_name = lambda: 'aiocqhttp'
    assert plugin_module.OfficialQueueFilter().filter(ev, {})
    registry.get_handlers_by_event_type.assert_called_with('message', only_activated=False)
    command_filter.filter.assert_not_called()
    registry.handlers.remove(metadata)
    assert not plugin_module.OfficialQueueFilter().filter(ev, {})


@pytest.mark.parametrize('group,platform', [('', 'aiocqhttp'), ('100', 'webchat'), ('100', 'telegram')])
def test_command_guard_does_not_expand_to_private_chat_or_other_platforms(plugin_module, group, platform):
    ev = event('/未安装指令', group=group)
    ev.get_platform_name = lambda: platform
    assert not plugin_module.OfficialQueueFilter().filter(ev, {})
    ev.should_call_llm.assert_not_called()


@pytest.mark.parametrize('topic', ['友谊等车', '等车'])
def test_onebot_waiting_help_direct_handler_is_also_silent(plugin_module, tmp_path, topic):
    obj = plugin(plugin_module, tmp_path)
    ev = event('/帮助 等车')
    ev.get_platform_name = lambda: 'aiocqhttp'
    assert asyncio.run(collect(obj.help_cmd(ev, topic))) == []
    ev.stop_event.assert_called_once()
    ev.clear_result.assert_called_once()
    ev.send.assert_not_awaited()
    obj.db.get_group_ban.assert_not_awaited()


@pytest.mark.parametrize('platform_name', ['qq_official', 'qq_official_webhook'])
@pytest.mark.parametrize('command', ['/友谊等车', '/等车', '/进队等车'])
def test_official_waiting_posts_real_sdk_markdown_and_keyboard_payload(official_waiting, platform_name, command):
    obj, ev, api, _ = official_waiting
    ev.get_platform_name = lambda: platform_name
    ev.get_message_str = lambda: command
    asyncio.run(obj.official_queue_cmd(ev))
    api.post_group_message.assert_awaited_once()
    params = api.post_group_message.await_args.kwargs
    assert params['group_openid'] == 'group-openid' and params['msg_type'] == 2
    assert params['msg_id'] == 'incoming-1' and params['msg_seq'] == 1
    assert '已创建并加入1号车' in params['markdown']['content']
    assert '当月胜率' not in params['markdown']['content']
    assert '![头像 #32px #32px](https://q.qlogo.cn/qqapp/app-A/member-openid/100)' in params['markdown']['content']
    assert '广播间隔：4分钟' in params['markdown']['content']
    assert params['keyboard']['content']['rows'][0]['buttons'][2]['action']['enter'] is False
    ev.send.assert_not_awaited()
    ev.stop_event.assert_called_once()
    ev.clear_result.assert_called_once()
    obj.db.insert_report.assert_not_awaited()


def test_official_waiting_uses_approved_markdown_template_when_configured(official_waiting):
    obj, ev, api, _ = official_waiting
    obj.config.update(official_queue_markdown_template_id='approved-template', official_queue_markdown_param='body')
    asyncio.run(obj.official_queue_cmd(ev))
    md = api.post_group_message.await_args.kwargs['markdown']
    assert md['custom_template_id'] == 'approved-template'
    assert md['params'][0]['key'] == 'body' and md['params'][0]['values']
    assert '![头像 #32px #32px](https://q.qlogo.cn/qqapp/app-A/member-openid/100)' in md['params'][0]['values'][0]
    assert 'content' not in md


@pytest.mark.parametrize('blocked', ['private', 'guild', 'banned', 'database', 'disabled'])
def test_official_waiting_rejects_ineligible_contexts_without_mutating_state(official_waiting, blocked):
    obj, ev, api, _ = official_waiting
    if blocked in ('private', 'guild'):
        ev.message_obj.raw_message = SimpleNamespace()
        if blocked == 'private':
            ev.get_group_id = lambda: ''
    elif blocked == 'banned':
        obj.db.get_group_ban.return_value = True
    elif blocked == 'database':
        obj.db_ready = False
    else:
        obj.config['official_queue_enabled'] = False
    asyncio.run(obj.official_queue_cmd(ev))
    api.post_group_message.assert_not_awaited()
    assert not (obj.data_dir / 'official_waiting_queues.json').exists()


def test_waiting_sender_cannot_reuse_another_bot_connection(official_waiting):
    obj, _, api, _ = official_waiting
    with pytest.raises(RuntimeError, match='原 QQ 官方机器人连接不可用'):
        asyncio.run(obj._send_waiting_message(('platform-A', 'different-app', 'group-openid'), 'test', None, {}))
    api.post_group_message.assert_not_awaited()


def test_waiting_sender_cannot_use_onebot_even_with_matching_appid(official_waiting):
    obj, _, api, platform = official_waiting
    platform.meta = lambda: SimpleNamespace(name='aiocqhttp')
    with pytest.raises(RuntimeError, match='原 QQ 官方机器人连接不可用'):
        asyncio.run(obj._send_waiting_message(('platform-A', 'app-A', 'group-openid'), 'test', None, {}))
    api.post_group_message.assert_not_awaited()
    obj.db.get_group_ban.assert_not_awaited()


def test_official_waiting_api_failure_does_not_claim_panel_success(official_waiting):
    obj, ev, api, _ = official_waiting
    api.post_group_message.return_value = None
    asyncio.run(obj.official_queue_cmd(ev))
    assert '发送失败' in ev.send.await_args.args[0]
    assert obj._get_waiting_queues().room(('platform-A', 'app-A', 'group-openid'))['cars']


def test_waiting_identity_request_preserves_spaces_and_does_not_claim_before_confirmation(official_waiting):
    obj, _, _, _ = official_waiting
    obj.db.get_group_home.return_value = 'a队'
    obj.db.request_official_link = AsyncMock(return_value=dict(linked=False, name='云玩家', code='AABBCCDDEEFF0011'))
    obj.db.bind_player_to_user = AsyncMock()
    binding = asyncio.run(obj._bind_waiting_id(('platform-A', 'app-A', 'group-openid'), 'member-openid', '示例 玩家'))
    assert binding['pending'] and '确认关联 AABBCCDDEEFF0011' in binding['message']
    obj.db.request_official_link.assert_awaited_once_with('a队', 'app-A', 'member-openid', '示例 玩家')
    obj.db.bind_player_to_user.assert_not_awaited()


def test_waiting_roster_requires_group_team(official_waiting):
    obj, _, _, _ = official_waiting
    assert asyncio.run(obj._waiting_roster(('p', 'app', 'g'), {'u'})) == ('', {})
    obj.db.get_official_role_names.assert_not_awaited()


def test_waiting_timer_task_is_cancelled_before_plugin_database_closes(plugin_module, tmp_path, monkeypatch):
    obj = plugin(plugin_module, tmp_path)
    obj._friendly_round_display = Mock()
    db = SimpleNamespace(initialize=AsyncMock(), close=AsyncMock())
    monkeypatch.setattr(plugin_module, 'Database', Mock(return_value=db))
    queues = SimpleNamespace(tick=AsyncMock())
    obj._get_waiting_queues = Mock(return_value=queues)
    async def scenario():
        await obj.initialize()
        await asyncio.sleep(0)
        task = obj._waiting_task
        queues.tick.assert_awaited_once()
        await obj.terminate()
        assert task.done()
        db.close.assert_awaited_once()
    asyncio.run(scenario())


def setup_linked_official(obj):
    obj.db.get_official_identity.return_value = dict(qq_id='10001', user_id=7, name='云玩家', home_team='a队')
    obj.db.get_group_home.return_value = 'a队'
    obj.db.get_user_by_qq = AsyncMock(return_value=dict(id=7, name='云玩家', qq_id='10001'))
    obj.db.get_user_players = AsyncMock(return_value=['示例 玩家', '萌新'])


@pytest.mark.parametrize('command,handler', [('/我的ID', 'auth'), ('/改名 遗老', 'rename_me')])
def test_official_commands_use_existing_qq_user_instead_of_creating_an_openid_user(official_waiting, command, handler):
    obj, ev, _, _ = official_waiting
    setup_linked_official(obj)
    obj.db.rename_user = AsyncMock(return_value='ok')
    ev.get_message_str = lambda: command
    response = asyncio.run(collect(getattr(obj, handler)(ev)))
    assert '❌' not in response[0]
    obj.db.get_user_by_qq.assert_awaited_once_with('a队', '10001')
    if handler == 'rename_me':
        obj.db.rename_user.assert_awaited_once_with('a队', 7, '遗老')


def test_official_self_binding_and_unbinding_use_original_user_ownership(official_waiting):
    obj, ev, _, _ = official_waiting
    setup_linked_official(obj)
    obj.db.bind_player_to_self = AsyncMock(return_value=('ok', dict(id=7, name='云玩家', qq_id='10001')))
    obj.db.get_player_binding = AsyncMock(return_value=dict(user_id=7, user_name='云玩家'))
    obj.db.unbind_player = AsyncMock(return_value=1)
    ev.get_message_str = lambda: '/绑定ID "示例 玩家"'
    asyncio.run(collect(obj.bind_id(ev)))
    obj.db.bind_player_to_self.assert_awaited_once_with('a队', '示例 玩家', '10001')
    obj._is_manager = AsyncMock(return_value=False)
    ev.get_message_str = lambda: '/解绑ID "示例 玩家"'
    asyncio.run(collect(obj.unbind_id(ev)))
    obj.db.unbind_player.assert_awaited_once_with('a队', '示例 玩家', 7)


def test_unverified_official_cannot_claim_a_role_through_bind_id(official_waiting):
    obj, ev, _, _ = official_waiting
    obj.db.get_group_home.return_value = 'a队'
    obj.db.bind_player_to_self = AsyncMock()
    ev.get_message_str = lambda: '/绑定ID 云玩家'
    response = asyncio.run(collect(obj.bind_id(ev)))
    assert '确认关联' in response[0]
    obj.db.bind_player_to_self.assert_not_awaited()


@pytest.mark.parametrize('permission', ['super', 'team', 'astrbot'])
def test_verified_original_qq_permissions_are_inherited_by_official_account(official_waiting, permission):
    obj, ev, _, _ = official_waiting
    setup_linked_official(obj)
    ev.get_group = AsyncMock(return_value=None)
    if permission == 'super':
        obj.config['super_admin'] = '10001'
        assert asyncio.run(obj._is_super_admin(ev)) is True
    elif permission == 'team':
        obj.db.is_team_admin = AsyncMock(side_effect=lambda home, qq: home == 'a队' and qq == '10001')
    else:
        obj.context.get_config = Mock(return_value={'admins_id': ['10001']})
    assert asyncio.run(obj._is_manager(ev)) is True
    assert ev.is_admin() is False  # 不篡改 AstrBot 事件或其他插件的权限。


def test_verification_is_required_before_super_admin_inheritance_and_revoke_takes_effect(official_waiting):
    obj, ev, _, _ = official_waiting
    obj.config['super_admin'] = '10001'
    assert asyncio.run(obj._is_super_admin(ev)) is False
    setup_linked_official(obj)
    assert asyncio.run(obj._is_super_admin(ev)) is True
    obj.db.get_official_identity.return_value = None
    assert asyncio.run(obj._is_super_admin(ev)) is False


def test_official_group_binding_uses_inherited_original_super_admin(official_waiting):
    obj, ev, _, _ = official_waiting
    setup_linked_official(obj)
    obj.config['super_admin'] = '10001'
    obj.db.get_group_home.return_value = None
    obj.db.set_group_home = AsyncMock()
    obj.db.backfill_group_home = AsyncMock(return_value=0)
    ev.get_message_str = lambda: '/绑定战队 a队'
    asyncio.run(collect(obj.bind_home(ev)))
    obj.db.set_group_home.assert_awaited_once_with('group-openid', 'A队')


def test_waiting_panel_prefers_verified_role_in_paired_group(official_waiting):
    from urllib.parse import unquote

    obj, ev, api, _ = official_waiting
    obj.db.get_group_home.side_effect = {'12345': 'KC'}.get
    obj.db.get_official_group_qq.return_value = '12345'
    obj.db.get_official_role_names.return_value = {'member-openid': '战队角色'}
    obj.db.get_player_record = AsyncMock()
    ev.message_obj.raw_message.member = SimpleNamespace(card='原群名片')

    asyncio.run(obj.official_queue_cmd(ev))

    obj.db.get_official_role_names.assert_awaited_once_with('KC', 'app-A', {'member-openid'})
    obj.db.get_player_record.assert_not_awaited()
    body = unquote(api.post_group_message.await_args.kwargs['markdown']['content'])
    assert 'text="@战队角色 " show="战队角色"' in body
    assert '原群名片' not in body


def test_original_qq_must_confirm_in_onebot_and_official_cannot_spoof_confirmation(official_waiting):
    obj, ev, _, _ = official_waiting
    obj.db.confirm_official_link = AsyncMock(return_value='ok')
    ev.get_message_str = lambda: '/确认关联 AABBCCDDEEFF0011'
    response = asyncio.run(collect(obj.confirm_identity(ev)))
    assert '原 QQ' in response[0]
    obj.db.confirm_official_link.assert_not_awaited()
    ev.get_platform_name = lambda: 'aiocqhttp'
    ev.get_sender_id = lambda: '10001'
    response = asyncio.run(collect(obj.confirm_identity(ev)))
    assert '关联成功' in response[0]
    obj.db.confirm_official_link.assert_awaited_once_with('AABBCCDDEEFF0011', '10001')


def test_original_qq_can_revoke_own_links_without_target_argument(official_waiting):
    obj, ev, _, _ = official_waiting
    obj.db.revoke_official_links = AsyncMock(return_value=1)
    ev.get_platform_name = lambda: 'aiocqhttp'
    ev.get_sender_id = lambda: '10001'
    ev.get_message_str = lambda: '/解除官方关联'
    assert '已解除' in asyncio.run(collect(obj.revoke_identity(ev)))[0]
    obj.db.revoke_official_links.assert_awaited_once_with('10001')


def test_first_identity_request_does_not_need_an_already_bound_official_group(official_waiting):
    obj, _, _, _ = official_waiting
    obj.db.find_official_link_home = AsyncMock(return_value='a队')
    obj.db.request_official_link = AsyncMock(return_value=dict(linked=False, name='云玩家', code='AABBCCDDEEFF0011'))
    result = asyncio.run(obj._bind_waiting_id(('p', 'app-A', 'g'), 'member-openid', '云玩家'))
    assert result['pending']
    obj.db.find_official_link_home.assert_awaited_once_with('云玩家')
    obj.db.request_official_link.assert_awaited_once_with('a队', 'app-A', 'member-openid', '云玩家')


def test_official_my_record_queries_original_roles_full_id_set(official_waiting):
    obj, ev, _, _ = official_waiting
    setup_linked_official(obj)
    obj.db.get_players_aggregate = AsyncMock(return_value=dict(wins=3, losses=1, active_players=[]))
    obj.db.get_players_trend = AsyncMock(return_value=[])
    async def rendered(*args, **kwargs):
        yield 'rendered-original-user'
    obj._record_results = rendered
    ev.get_message_str = lambda: '/我的战绩 七月'
    response = asyncio.run(collect(obj.my_record(ev)))
    assert response == ['rendered-original-user']
    obj.db.get_user_by_qq.assert_awaited_once_with('a队', '10001')
    obj.db.get_user_players.assert_awaited_once_with('a队', 7)
    assert obj.db.get_players_aggregate.await_args.args[:2] == ('a队', ['示例 玩家', '萌新'])


def test_official_privileges_do_not_cross_bot_appids(official_waiting):
    obj, ev, _, platform = official_waiting
    obj.config['super_admin'] = '10001'
    obj.db.get_official_identity.side_effect = lambda app, uid: dict(qq_id='10001') if app == 'app-A' else None
    assert asyncio.run(obj._is_super_admin(ev)) is True
    platform.appid = 'app-B'
    assert asyncio.run(obj._is_super_admin(ev)) is False


def test_verified_ordinary_account_does_not_gain_roles_it_never_had(official_waiting):
    obj, ev, _, _ = official_waiting
    setup_linked_official(obj)
    obj.config['super_admin'] = '30003'
    obj.context.get_config = Mock(return_value={'admins_id': []})
    ev.get_group = AsyncMock(return_value=SimpleNamespace())
    assert asyncio.run(obj._is_super_admin(ev)) is False
    assert asyncio.run(obj._is_manager(ev)) is False


def test_official_numeric_sender_cannot_bypass_openid_verification(official_waiting):
    obj, ev, _, _ = official_waiting
    obj.config['super_admin'] = '10001'
    ev.get_sender_id = lambda: '10001'
    assert asyncio.run(obj._is_super_admin(ev)) is False


def test_inherited_team_administration_remains_scoped_to_original_team(official_waiting):
    obj, ev, _, _ = official_waiting
    setup_linked_official(obj)
    obj.db.get_group_home.return_value = 'b队'
    obj.db.is_team_admin = AsyncMock(side_effect=lambda home, qq: home == 'a队' and qq == '10001')
    ev.get_group = AsyncMock(return_value=None)
    assert asyncio.run(obj._is_manager(ev)) is False
    obj.db.is_team_admin.assert_awaited_once_with('b队', '10001')


def test_unlinked_official_never_checks_an_empty_team_admin_subject(official_waiting):
    obj, ev, _, _ = official_waiting
    obj.db.is_team_admin.return_value = True
    assert asyncio.run(obj._has_team_permission(ev, 'a队')) is False
    obj.db.is_team_admin.assert_not_awaited()


def test_all_custom_filters_are_instantiated_by_registration_with_framework_options(plugin_module):
    cls = plugin_module.BattleReportPlugin
    assert isinstance(cls.official_queue_cmd.custom_filter, plugin_module.OfficialQueueFilter)
    assert isinstance(cls.review_request.custom_filter, plugin_module.RequestReviewFilter)
    assert isinstance(cls.round_cmd.custom_filter, plugin_module.RoundCommandFilter)
    assert isinstance(cls.set_auto_record.custom_filter, plugin_module.AutoRecordCommandFilter)
    assert cls.set_auto_record.custom_filter.raise_error is False
    assert isinstance(cls.auto_record_score.custom_filter, plugin_module.AutoScoreFilter)
    assert cls.auto_record_score.custom_filter.raise_error is False
    assert cls.review_request.filter_options == {'priority': 100}
    assert cls.official_queue_cmd.filter_options == {'priority': 10000}
    assert all(fn.custom_filter.raise_error is True for fn in
               (cls.official_queue_cmd, cls.review_request, cls.round_cmd))


def test_custom_filter_regression_harness_rejects_the_previous_instance_registration(plugin_module):
    with pytest.raises(TypeError, match='not callable'):
        plugin_module.filter.custom_filter(plugin_module.OfficialQueueFilter())


@pytest.mark.parametrize('has_card', [True, False])
def test_official_waiting_uses_group_card_before_qq_nickname(official_waiting, has_card):
    from urllib.parse import unquote
    obj, ev, api, _ = official_waiting
    raw = {'author': {'username': 'QQ昵称'}}
    if has_card:
        raw['member'] = {'nick': '群昵称'}
    ev.message_obj.raw_message.raw_data = raw
    asyncio.run(obj.official_queue_cmd(ev))
    text = unquote(api.post_group_message.await_args.kwargs['markdown']['content'])
    member = obj._get_waiting_queues().room(('platform-A', 'app-A', 'group-openid'))['cars'][0]['members']['member-openid']
    assert member['name'] == ('群昵称' if has_card else 'QQ昵称')
    assert 'qqbot-at-user' not in text
    name = '群昵称' if has_card else 'QQ昵称'
    assert f'text="@{name} " show="{name}"' in text
    if has_card:
        assert 'QQ昵称' not in text
    obj.db.get_group_home.assert_awaited_once_with('group-openid')
    obj.db.get_official_role_names.assert_not_awaited()
    obj.db.get_official_identity.assert_not_awaited()


@pytest.mark.parametrize('template', ['', 'approved-template'])
def test_waiting_group_number_uses_plain_api_payload_even_when_template_configured(official_waiting, template):
    obj, _, api, _ = official_waiting
    obj.config['official_queue_markdown_template_id'] = template
    asyncio.run(obj._send_waiting_message(('platform-A', 'app-A', 'group-openid'), '123456789', None,
                                         {'msg_id': 'incoming', 'msg_seq': 2}, plain=True))
    assert api.post_group_message.await_args.kwargs == dict(
        group_openid='group-openid', msg_type=0, content='123456789', msg_id='incoming', msg_seq=2)


def test_official_departure_posts_real_mentions_then_plain_group_number_and_roster(official_waiting):
    obj, ev, api, _ = official_waiting
    obj.db.get_group_home.side_effect = {'12345': 'KC'}.get
    obj.db.get_official_group_qq.return_value = '12345'
    obj.db.get_official_role_names.return_value = {'u1': '红莲', 'u2': '摇篮曲', 'u3': '傀儡'}
    async def scenario():
        for i, (uid, text) in enumerate([('u1', '/友谊等车'), ('u2', '/进队等车'),
                                         ('u3', '/进队等车'), ('u1', '/发送群号 123456789')]):
            ev.get_sender_id = lambda: uid
            ev.get_message_str = lambda: text
            ev.message_obj.message_id = str(i)
            await obj.official_queue_cmd(ev)
        calls = api.post_group_message.await_args_list
        number_index, roster_index = [i for i, c in enumerate(calls) if c.kwargs['msg_type'] == 0]
        assert roster_index == number_index + 1
        number, roster = calls[number_index].kwargs, calls[roster_index].kwargs
        assert number['content'] == '123456789' and roster['content'] == 'KC:红莲 摇篮曲 傀儡'
        assert all('markdown' not in message and 'keyboard' not in message for message in (number, roster))
        notice = calls[number_index - 1].kwargs['markdown']['content']
        assert '发车啦' in notice and '123456789' not in notice
        assert '<qqbot-at-user id="u2" />' in notice and '<qqbot-at-user id="u3" />' in notice
    asyncio.run(scenario())


def test_comparison_page_registers_on_constructor_and_stops_before_database(plugin_module,tmp_path,monkeypatch):
    routes=[]
    monkeypatch.setattr(plugin_module,'StarTools',SimpleNamespace(get_data_dir=lambda:tmp_path))
    context=SimpleNamespace(register_web_api=lambda *entry:routes.append(entry),registered_web_apis=routes)
    obj=plugin_module.BattleReportPlugin(context,{})
    assert obj._comparison_webui is not None and len(routes)==32
    assert all(r[0].startswith('/astrbot_plugin_battle_report/comparison/') for r in routes)
    assert obj.db is None and not obj.db_ready
    obj.db=SimpleNamespace(close=AsyncMock())
    asyncio.run(obj.terminate())
    obj.db.close.assert_awaited_once()
    assert not routes and obj._comparison_webui.jobs.closed


@pytest.mark.parametrize('cold_start', [True, False])
def test_standalone_mounts_on_startup_or_install_and_unmounts_on_disable(plugin_module,tmp_path,monkeypatch,cold_start):
    fastapi=pytest.importorskip('fastapi')
    routes=[]
    monkeypatch.setattr(plugin_module,'StarTools',SimpleNamespace(get_data_dir=lambda:tmp_path))
    context=SimpleNamespace(register_web_api=lambda *entry:routes.append(entry),registered_web_apis=routes)
    app=fastapi.FastAPI()
    app.state.core_lifecycle=SimpleNamespace(star_context=context)
    original=list(app.router.routes)
    adapter=SimpleNamespace(_app=app)
    server=types.ModuleType('astrbot.dashboard.server')
    server.APP=None if cold_start else adapter
    dashboard=types.ModuleType('astrbot.dashboard')
    dashboard.server=server
    monkeypatch.setitem(sys.modules,'astrbot.dashboard',dashboard)
    monkeypatch.setitem(sys.modules,'astrbot.dashboard.server',server)
    obj=plugin_module.BattleReportPlugin(context,{})
    assert obj._standalone_frontend is not None
    assert len(app.router.routes)==len(original)+(0 if cold_start else 4)
    server.APP=adapter
    asyncio.run(obj.report_frontend_loaded())
    assert len(app.router.routes)==len(original)+4
    asyncio.run(obj.report_frontend_loaded())
    assert len(app.router.routes)==len(original)+4
    asyncio.run(obj.terminate())
    assert app.router.routes==original and not routes


@pytest.mark.parametrize('platform,group,authorized,issued',[
    ('aiocqhttp','',True,True),('aiocqhttp','100',True,False),
    ('qq_official','',True,False),('aiocqhttp','',False,False),
])
def test_team_login_code_only_for_real_onebot_private_team_admin(plugin_module,tmp_path,platform,group,authorized,issued):
    obj=plugin(plugin_module,tmp_path)
    from web_accounts import WebAccounts
    auth=WebAccounts(tmp_path/'web_accounts.json',AsyncMock(return_value=['a队'] if authorized else []))
    obj._comparison_webui=SimpleNamespace(auth=auth)
    ev=event(group=group);ev.get_platform_name=lambda:platform
    result=asyncio.run(collect(obj.report_web_login(ev)))
    if issued:
        ev.stop_event.assert_called_once();ev.send.assert_awaited_once()
        assert re.search(r'(?m)^[A-HJ-NP-Z2-9]{8}$',ev.send.await_args.args[0]) and '5分钟' in ev.send.await_args.args[0]
        assert not result and len(auth.codes)==1
    else:
        ev.send.assert_not_awaited();assert not auth.codes
        if group and platform=='aiocqhttp':assert '私聊' in result[0]


@pytest.mark.parametrize('sync_fails',[False,True])
def test_setting_admins_auto_provisions_after_grant_without_group_password(plugin_module,tmp_path,sync_fails):
    obj=plugin(plugin_module,tmp_path);obj.config['super_admin']='10001'
    granted=[]
    async def grant(home,qqs):granted.extend(qqs)
    async def sync(qqs):
        assert granted==['12345','67890']
        if sync_fails:raise OSError('disk full')
    obj.db.set_team_admins=AsyncMock(side_effect=grant)
    obj._comparison_webui=SimpleNamespace(sync_accounts=AsyncMock(side_effect=sync))
    reply=asyncio.run(collect(obj.set_team_admins(event('/设置战队管理员 a队 12345,67890'))))[0]
    assert '✅' in reply and '12345' in reply
    obj._comparison_webui.sync_accounts.assert_awaited_once_with(['12345','67890'])
    assert ('暂未同步' in reply) is sync_fails
    if not sync_fails:assert '私聊 /战报登录' in reply
    assert 'Br!' not in reply


@pytest.mark.parametrize('sync_fails',[False,True])
def test_initialize_backfills_admin_accounts_without_disabling_db_on_store_failure(plugin_module,tmp_path,monkeypatch,sync_fails):
    obj=plugin(plugin_module,tmp_path)
    db=SimpleNamespace(initialize=AsyncMock(), get_auto_record_groups=AsyncMock(return_value={'100'}))
    monkeypatch.setattr(plugin_module,'Database',lambda **kwargs:db)
    obj._friendly_round_display=lambda:None
    obj._get_waiting_queues=Mock(side_effect=RuntimeError('no queue needed in auth test'))
    obj._comparison_webui=SimpleNamespace(sync_accounts=AsyncMock(side_effect=OSError('disk full') if sync_fails else None))
    asyncio.run(obj.initialize())
    assert obj.db_ready and obj.db is db
    assert obj._auto_record_groups == {'100'}
    obj._comparison_webui.sync_accounts.assert_awaited_once_with()


def test_private_login_returns_initial_account_and_keeps_code_when_store_fails(plugin_module,tmp_path):
    obj=plugin(plugin_module,tmp_path)
    from web_accounts import WebAccounts
    auth=WebAccounts(tmp_path/'web_accounts.json',AsyncMock(return_value=['a队']))
    obj._comparison_webui=SimpleNamespace(auth=auth)
    async def run():
        ev=event(group='');ev.get_platform_name=lambda:'aiocqhttp'
        assert not await collect(obj.report_web_login(ev))
        reply=ev.send.await_args.args[0]
        creds=await auth.credentials('10001')
        assert '登录账号：10001' in reply and creds['password'] in reply
        assert re.search(r'(?m)^[A-HJ-NP-Z2-9]{8}$',reply) and '5分钟' in reply
        code=re.search(r'(?m)^[A-HJ-NP-Z2-9]{8}$',reply).group()
        assert await auth.login_code(code,'one')
        account=auth.list_accounts()[0]
        await auth.update(account['id'],dict(action='reset',password='ChangedPass9'))
        auth.code_issued_at.clear()
        await collect(obj.report_web_login(ev))
        assert '密码已修改' in ev.send.await_args.args[0] and creds['password'] not in ev.send.await_args.args[0]
        auth.code_issued_at.clear()
        auth.ensure_accounts=AsyncMock(side_effect=OSError('disk full'))
        await collect(obj.report_web_login(ev))
        assert '暂未同步' in ev.send.await_args.args[0] and re.search(r'(?m)^[A-HJ-NP-Z2-9]{8}$',ev.send.await_args.args[0])
    asyncio.run(run())


@pytest.mark.parametrize('prefix,handler', [
    ('', 'query_mc'), ('我的', 'my_mc'), ('绑定', 'bind_mc'), ('解绑', 'unbind_mc'),
])
def test_mc_commands_registered_case_insensitively_and_restricted_to_main_groups(
        plugin_module, tmp_path, prefix, handler):
    obj = plugin(plugin_module, tmp_path)
    obj._mc = Mock()
    obj.db.get_mc_ids = AsyncMock()
    obj.db.bind_mc_id = AsyncMock()
    obj.db.unbind_mc_id = AsyncMock()
    fn = getattr(obj, handler)
    canonical = prefix + 'MC'
    for slash in ('', '/'):
        for suffix in ('MC', 'mc', 'Mc', 'mC'):
            cmd = slash + prefix + suffix
            assert cmd in {fn.command_name, *fn.aliases}
            assert plugin_module._message_command(event(cmd + ' AbC')) == canonical
            assert plugin_module._message_command(event(cmd + 'A')) is None

    for group, role, banned in [('', '主群', False), ('123', '友谊群', False),
                                ('123', '战报群', False), ('123', None, False), ('123', '主群', True)]:
        obj.db.get_group_chat_type_setting.return_value = role
        obj.db.get_group_ban.return_value = banned
        result = asyncio.run(collect(fn(event('/' + prefix + 'mC MiXeD', group=group))))
        assert len(result) == 1 and ('群' in result[0] or '私聊' in result[0])
    assert not obj._mc.mock_calls
    obj.db.get_mc_ids.assert_not_awaited()
    obj.db.bind_mc_id.assert_not_awaited()
    obj.db.unbind_mc_id.assert_not_awaited()


def test_mc_binding_and_unbinding_are_local_and_deduplicated(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_group_chat_type_setting.return_value = '主群'
    obj.db.get_mc_ids = AsyncMock()
    obj.db.bind_mc_id = AsyncMock(side_effect=[plugin_module.MCBindingResult.CREATED,
                                             plugin_module.MCBindingResult.UNCHANGED,
                                             plugin_module.MCBindingResult.SWITCHED])
    obj.db.unbind_mc_id = AsyncMock(return_value=True)
    obj._mc = Mock(spec_set=[])
    ev = event('/绑定mc "MiXeD  Name"')

    replies = asyncio.run(collect(obj.bind_mc(ev)))
    assert len(replies) == 1 and '绑定成功' in replies[0]
    obj.db.bind_mc_id.assert_awaited_once_with('10001', 'MiXeD  Name')
    assert '已绑定' in asyncio.run(collect(obj.bind_mc(ev)))[0]
    assert '已解绑' in asyncio.run(collect(obj.unbind_mc(event('/解绑Mc "MiXeD  Name"'))))[0]
    obj.db.unbind_mc_id.assert_awaited_once_with('10001', 'MiXeD  Name')
    for invalid in ('/绑定MC', '/绑定MC ' + 'a' * 65):
        assert '请用' in asyncio.run(collect(obj.bind_mc(event(invalid))))[0]
    assert obj.db.bind_mc_id.await_count == 2
    switched = asyncio.run(collect(obj.bind_mc(event('/绑定mC 陆枫'))))
    assert switched == ['你的 MC ID 已切换为「陆枫」，用 /我的MC 查询喵。']
    obj.db.bind_mc_id.assert_awaited_with('10001', '陆枫')
    obj.db.get_mc_ids.assert_not_awaited()
    assert not obj._mc.mock_calls


@pytest.mark.parametrize('command', ['/解绑MC', '/解绑mc  ', '解绑mC', '/解绑Mc'])
def test_mc_unbind_current_without_name_is_local(plugin_module, tmp_path, command):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_group_chat_type_setting.return_value = '主群'
    obj.db.get_mc_ids = AsyncMock(side_effect=[['Ice  Player'], []])
    obj.db.unbind_mc_id = AsyncMock(return_value=True)
    obj._mc = Mock(spec_set=[])
    assert asyncio.run(collect(obj.unbind_mc(event(command)))) == ['已解绑 MC「Ice  Player」喵。']
    obj.db.get_mc_ids.assert_awaited_once_with('10001')
    assert asyncio.run(collect(obj.unbind_mc(event(command)))) == ['你还没有绑定 MC ID 喵。']
    obj.db.unbind_mc_id.assert_awaited_once_with('10001', 'Ice  Player')
    assert not obj._mc.mock_calls


def test_mc_unbind_does_not_retry_after_switch_or_fallback_on_invalid_id(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_group_chat_type_setting.return_value = '主群'
    obj.db.get_mc_ids = AsyncMock(return_value=['原账号'])
    obj.db.unbind_mc_id = AsyncMock(return_value=False)
    obj._mc = Mock(spec_set=[])
    assert '已变化' in asyncio.run(collect(obj.unbind_mc(event('/解绑MC'))))[0]
    for invalid in ('/解绑MC ""', '/解绑mc "未闭合', '/解绑MC ' + 'x' * 65):
        assert '已解绑' not in asyncio.run(collect(obj.unbind_mc(event(invalid))))[0]
    obj.db.get_mc_ids.assert_awaited_once_with('10001')
    obj.db.unbind_mc_id.assert_awaited_once_with('10001', '原账号')
    assert not obj._mc.mock_calls


@pytest.mark.parametrize('unavailable', ['full', 'cooldown'])
def test_mc_binding_ignores_query_queue_and_cooldown(plugin_module, tmp_path, unavailable):
    from mc_arena import GROUP_CAPACITY

    obj = plugin(plugin_module, tmp_path)
    obj.db.get_group_chat_type_setting.return_value = '主群'
    obj.db.bind_mc_id = AsyncMock(return_value=True)
    obj._mc = plugin_module.MCClient(obj.db, clock=lambda: 0)
    obj._mc._request = AsyncMock(side_effect=AssertionError('unexpected MC request'))
    group = ('aiocqhttp', '', '100')
    if unavailable == 'full':
        obj._mc._groups[group] = asyncio.Lock(), GROUP_CAPACITY
    else:
        obj._mc._blocked = 900

    async def run():
        with pytest.raises(plugin_module.MCError, match='队列已满|休息'):
            await obj._mc.report('陆枫', group=group)
        replies = await collect(obj.bind_mc(event('/绑定mc 陆枫')))
        assert len(replies) == 1 and '绑定成功' in replies[0]
        obj.db.bind_mc_id.assert_awaited_once_with('10001', '陆枫')
        obj._mc._request.assert_not_awaited()
        await obj._mc.close()

    asyncio.run(run())


def test_mc_public_lookup_and_current_id_with_text_fallback(plugin_module, tmp_path, monkeypatch):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_group_chat_type_setting.return_value = '主群'
    obj.db.get_mc_ids = AsyncMock(return_value=['Ice'])
    obj._mc = SimpleNamespace(has_report=lambda name: False, report=AsyncMock())
    obj._mc.report.return_value = SimpleNamespace(text=lambda: 'D.P 1320 胜率 50%')
    make = Mock()
    monkeypatch.setattr(plugin_module.chart, 'make_mc_image', make)
    out = asyncio.run(collect(obj.query_mc(event('/mC "Ice  Player"'))))
    assert make.call_args.kwargs['show_crest'] is False
    assert out[0] == '正在查询 MC 竞技场，请稍候喵。' and out[1][0].file.endswith('.png')
    obj._mc.report.assert_awaited_once_with('Ice  Player', group=('aiocqhttp', '', '100'))
    obj.db.get_mc_ids.assert_not_awaited()
    make.side_effect = OSError('missing font')
    out = asyncio.run(collect(obj.my_mc(event('/我的Mc'))))
    assert out[0] == '正在查询 MC 竞技场，请稍候喵。'
    assert len(out) == 2 and 'D.P' in out[1] and '胜率' in out[1]
    obj.db.get_mc_ids.assert_awaited_once_with('10001')
    assert [c.args[0] for c in obj._mc.report.await_args_list] == ['Ice  Player', 'Ice']
    assert '/绑定MC' in asyncio.run(collect(obj.my_mc(event('/我的MC 2'))))[0]
    assert obj._mc.report.await_count == 2
    obj.db.get_mc_ids.return_value = ['红莲']
    obj._mc.report.side_effect = plugin_module.MCError('没查到')
    out = asyncio.run(collect(obj.my_mc(event('/我的MC'))))
    assert '红莲' in out[1] and '没查到' in out[1]
    assert obj._mc.report.await_args.args == ('红莲',)
    obj.db.get_mc_ids.return_value = []
    assert '/绑定MC' in asyncio.run(collect(obj.my_mc(event('/我的MC'))))[0]


def test_mc_mapped_official_uses_verified_qq_and_main_group_only(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    ev = event('/我的mc', group='gid')
    ev.get_sender_id = lambda: 'openid'
    ev.get_platform_id = lambda: 'official-1'
    ev.get_platform_name = lambda: 'qq_official'
    obj.context.get_platform_inst = lambda _: SimpleNamespace(appid='app', meta=lambda: SimpleNamespace(name='qq_official'))
    obj.db.get_official_group_qq.return_value = '789'
    obj.db.get_group_home.side_effect = lambda gid: 'KC' if gid == '789' else None
    obj.db.get_group_chat_type_setting.side_effect = lambda gid: '主群' if gid == '789' else None
    obj.db.get_official_identity = AsyncMock(return_value=None)
    obj.db.get_mc_ids = AsyncMock(return_value=[])
    assert asyncio.run(collect(obj.my_mc(ev))) == []
    obj.db.get_official_identity.assert_not_awaited()
    obj.config['platform_command_profiles'] = [
        {'platform_ids': ['official-1'], 'mode': '仅开放勾选指令', 'allowed_commands': ['我的MC']}]
    assert '关联原 QQ' in asyncio.run(collect(obj.my_mc(ev)))[0]
    obj.db.get_mc_ids.assert_not_awaited()
    obj.db.get_official_identity.return_value = {'qq_id': '12345'}
    assert '/绑定MC' in asyncio.run(collect(obj.my_mc(ev)))[0]
    obj.db.get_mc_ids.assert_awaited_once_with('12345')


def test_mc_default_upgrade_respects_manual_permissions(plugin_module, tmp_path):
    class Config(dict):
        save_config = Mock()
    obj = plugin(plugin_module, tmp_path)
    policy = plugin_module.platform_policy
    old = list(policy.PRE_MC_DEFAULTS['aiocqhttp'])
    onebot = {'mode': '仅开放勾选指令', 'allowed_commands': old}
    other = {'mode': '仅开放勾选指令', 'allowed_commands': ['战绩']}
    profile = {'platform_ids': ['special'], 'mode': '仅开放勾选指令', 'allowed_commands': old}
    obj.config = Config(platform_command_defaults={'aiocqhttp': onebot, 'other': other},
                        platform_command_profiles=[profile])
    obj._migrate_mc_defaults()
    obj.config.save_config.assert_called_once()
    for command in policy.MC_COMMANDS:
        assert policy.command_allowed(obj.config, 'aiocqhttp', 'default', command)
        assert not policy.command_allowed(obj.config, 'aiocqhttp', 'special', command)
        assert not policy.command_allowed(obj.config, 'webchat', 'default', command)
        assert not policy.command_allowed(obj.config, 'qq_official', 'default', command)
    onebot['allowed_commands'] = old
    obj._migrate_mc_defaults()
    assert onebot['allowed_commands'] == old


@pytest.mark.parametrize("version", ["1.35", "1.37", "1.41"])
def test_mc_repairs_historical_selections_skipped_by_v1_once(plugin_module, tmp_path, version):
    class Config(dict):
        save_config = Mock()

    obj = plugin(plugin_module, tmp_path)
    policy = plugin_module.platform_policy
    (tmp_path / "mc-defaults-v1").touch()
    selected = list(policy.LEGACY_ONEBOT_DEFAULTS)
    if version == "1.35":
        selected.remove("自动记录")
    elif version == "1.41":
        selected = sorted(policy.PRE_MC_DEFAULTS["aiocqhttp"])
    default = {"mode": "仅开放勾选指令", "allowed_commands": selected}
    obj.config = Config(platform_command_defaults={"aiocqhttp": default})
    obj._migrate_mc_defaults()
    assert set(default["allowed_commands"]) == set(selected) | policy.MC_COMMANDS
    obj.config.save_config.assert_called_once()
    default["allowed_commands"] = selected
    obj._migrate_mc_defaults()
    assert default["allowed_commands"] == selected


@pytest.mark.parametrize("prefix,handler", [
    ("", "query_mc"), ("我的", "my_mc"), ("绑定", "bind_mc"), ("解绑", "unbind_mc"),
])
@pytest.mark.parametrize("override", [True, False])
def test_mc_disabled_whitelist_reports_correct_scope_without_accessing_services(
        plugin_module, tmp_path, prefix, handler, override):
    obj = plugin(plugin_module, tmp_path)
    obj._mc = Mock()
    obj._require_home = AsyncMock()
    ev = event("/" + prefix + "mc 陆枫")
    ev.get_platform_id = lambda: "platform-A"
    ev.get_platform_name = lambda: "aiocqhttp"
    rule = {"mode": "仅开放勾选指令", "allowed_commands": ["战绩"]}
    if override:
        set_platform_commands(obj, ev, ["战绩"])
        expected = "平台指令配置"
    else:
        obj.config["platform_command_defaults"] = {"aiocqhttp": rule}
        expected = "平台默认权限"
    registry = sys.modules["astrbot.core.star.star_handler"].star_handlers_registry
    obj._install_platform_permissions()
    gate = next(h for h in registry.handlers if h.handler_name == "official_queue_cmd")
    target = next(h for h in registry.handlers if h.handler_name == handler)
    assert not obj._command_allowed(ev, prefix + "MC")
    assert target.event_filters[0].filter(ev, {})
    handlers = [gate, target]
    ev.set_extra("activated_handlers", handlers)
    asyncio.run(obj.official_queue_cmd(ev))
    assert handlers == [gate, target]
    out = asyncio.run(collect(getattr(obj, handler)(ev)))
    assert len(out) == 1 and expected in out[0] and f"未开放 /{prefix}MC" in out[0]
    set_platform_commands(obj, ev, [], "全部屏蔽")
    assert not target.event_filters[0].filter(ev, {})
    assert asyncio.run(collect(getattr(obj, handler)(ev))) == []
    obj._require_home.assert_not_awaited()
    assert not obj._mc.mock_calls


def test_mc_bare_usage_and_debug_routing_are_local(plugin_module, tmp_path, caplog):
    obj = plugin(plugin_module, tmp_path)
    obj._mc = Mock()
    obj.db.get_group_chat_type_setting.return_value = "主群"
    assert "/我的MC" in asyncio.run(collect(obj.query_mc(event("/Mc"))))[0]
    ev = event("/mc SecretName")
    ev.get_platform_name = lambda: "aiocqhttp"
    ev.get_platform_id = lambda: "test"
    ev.set_extra("activated_handlers", [])
    with caplog.at_level(logging.INFO):
        asyncio.run(obj.official_queue_cmd(ev))
        assert "[MC 指令]" not in caplog.text
        obj.config["debug_mode"] = True
        asyncio.run(obj.official_queue_cmd(ev))
    assert "command=MC" in caplog.text and "selected=False" in caplog.text
    assert "SecretName" not in caplog.text
    assert not obj._mc.mock_calls


def test_mc_personal_commands_share_qq_in_another_main_group_without_a_role(plugin_module, tmp_path):
    obj = plugin(plugin_module, tmp_path)
    obj.db.get_group_home.side_effect = lambda gid: {'100':'KC', '200':'ATS'}[gid]
    obj.db.get_group_chat_type_setting.return_value = '主群'
    obj.db.bind_mc_id = AsyncMock(return_value=plugin_module.MCBindingResult.CREATED)
    obj.db.get_mc_ids = AsyncMock(return_value=['陆枫'])
    obj.db.unbind_mc_id = AsyncMock(return_value=True)
    obj.db.get_user_by_qq = AsyncMock(side_effect=AssertionError('不需要本队角色'))
    obj._mc = SimpleNamespace(has_report=lambda name: True,
                              report=AsyncMock(side_effect=plugin_module.MCError('测试回执')))

    async def run():
        assert '成功' in (await collect(obj.bind_mc(event('/绑定MC 陆枫', group='100'))))[0]
        assert '陆枫' in (await collect(obj.my_mc(event('/我的MC', group='200'))))[0]
        assert '已解绑' in (await collect(obj.unbind_mc(event('/解绑MC', group='200'))))[0]
        obj.db.bind_mc_id.assert_awaited_once_with('10001', '陆枫')
        assert [call.args for call in obj.db.get_mc_ids.await_args_list] == [('10001',), ('10001',)]
        obj.db.unbind_mc_id.assert_awaited_once_with('10001', '陆枫')
        obj._mc.report.assert_awaited_once_with('陆枫', group=('aiocqhttp', '', '200'))
        obj.db.get_user_by_qq.assert_not_awaited()

    asyncio.run(run())
