"""Import confirmed QQ Official Plus mappings for a SnowLuma team's groups and roles."""

import asyncio
import re

try:
    from .report_dispatch import action_data
    from .report_site import ComparisonError
except ImportError:
    from report_dispatch import action_data
    from report_site import ComparisonError


QQ_ID = re.compile(r'[1-9][0-9]{0,19}')
OPENID = re.compile(r'[A-Za-z0-9_.:-]{1,128}')


async def _onebot_ids(client, action, key, **params):
    rows = action_data(await asyncio.wait_for(client.call_action(action, **params), timeout=10))
    if not isinstance(rows, list):
        raise ValueError('OneBot 名单响应格式无效')
    values = (str(row.get(key) or '') for row in rows if isinstance(row, dict))
    return {value for value in values if QQ_ID.fullmatch(value)}


async def sync_official_mappings(context, db, dispatch, team, log):
    get_star = getattr(context, 'get_registered_star', None)
    star = get_star('astrbot_plugin_qq_official_plus') if callable(get_star) else None
    api = getattr(star.star_cls, 'public_api', None) if star and star.activated else None
    methods = ('list_official_bots', 'resolve_appid', 'resolve_group_openid', 'resolve_group_qq', 'resolve_openid')
    if not all(callable(getattr(api, name, None)) for name in methods):
        raise ComparisonError('请先在同一个 AstrBot 实例启用支持身份映射 API 的「QQ 官机增强」。')
    bots = await api.list_official_bots()
    targets = {bot.appid: bot.platform_id for bot in bots
               if bot.online and bot.platform_id and re.fullmatch(r'[0-9]{1,64}', bot.appid)}
    if not targets:
        raise ComparisonError('QQ 官机增强未找到已加载的官方机器人连接。')

    groups = {str(row['group_id']) for row in await db.get_all_groups(team)
              if QQ_ID.fullmatch(str(row['group_id']))}
    if not groups:
        raise ComparisonError('该战队还没有绑定 QQ 群，请先在 SnowLuma 群内绑定战队。')

    sources = {group: [] for group in groups}
    reachable = False
    connection_errors = 0
    for conn in dispatch.connections():
        client = dispatch.platform(conn['id']).get_client()
        for account in conn['accounts'] or ['']:
            params = {'self_id': int(account)} if account else {}
            try:
                found = await _onebot_ids(client, 'get_group_list', 'group_id', **params)
            except Exception as exc:
                connection_errors += 1
                log.warning('同步 OpenID 获取 SnowLuma 群列表失败：连接=%s 错误=%s',
                            conn['id'], type(exc).__name__)
                continue
            reachable = True
            for group in groups.intersection(found):
                sources[group].append((client, params))
    if not reachable:
        raise ComparisonError('无法获取 SnowLuma 群列表，请检查 OneBot 连接。')

    roles = await db.get_official_sync_roles(team)
    roles_by_qq = {str(row['qq_id']): row['id'] for row in roles if QQ_ID.fullmatch(str(row['qq_id']))}
    group_bindings, user_bindings = [], []
    member_lists = {}
    unpaired = 0
    unmatched = 0
    for appid, target in sorted(targets.items()):
        if await api.resolve_appid(target) != appid:
            raise ComparisonError('官方机器人连接已变化，请重新同步。')
        member_qqs = set()
        for group, clients in sorted(sources.items()):
            if not clients:
                continue
            openid = await api.resolve_group_openid(target, group)
            if (not openid or not OPENID.fullmatch(openid)
                    or await api.resolve_group_qq(target, openid) != group):
                unpaired += 1
                continue
            group_bindings.append((appid, openid, group))
            if group not in member_lists:
                for client, params in clients:
                    try:
                        member_lists[group] = await _onebot_ids(
                            client, 'get_group_member_list', 'user_id', group_id=int(group), **params,
                        )
                    except Exception as exc:
                        log.warning('同步 OpenID 获取 SnowLuma 群成员失败：群=%s 错误=%s', group, type(exc).__name__)
                    else:
                        break
                else:
                    member_lists[group] = None
            member_qqs.update(member_lists[group] or ())
        for qq in sorted(member_qqs.intersection(roles_by_qq)):
            openid = await api.resolve_openid(target, qq)
            if openid and OPENID.fullmatch(openid):
                user_bindings.append((appid, openid, roles_by_qq[qq], qq))
            else:
                unmatched += 1

    result = await db.import_official_bindings(team, group_bindings, user_bindings)
    return dict(result, team=team, unpaired=unpaired, unmatched=unmatched,
                inaccessible_groups=sum(not clients for clients in sources.values()),
                member_errors=sorted(group for group, members in member_lists.items() if members is None),
                connection_errors=connection_errors)
