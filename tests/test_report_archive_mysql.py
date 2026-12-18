"""仅在明确启用隔离测试MySQL时执行；绝不读取插件生产配置。"""
import asyncio
import os
from datetime import date
from uuid import uuid4

import pytest
from conftest import DEFAULTS
from database import Database, DuplicateReportError, SCHEMA_VERSION
from battle_report_parser import parse_battle_report
from lineup import report_to_text
from report_site import enrich

pytestmark=pytest.mark.skipif(os.environ.get('ASTRBOT_TEST_MYSQL_ENABLE')!='1',reason='requires explicit isolated MySQL opt-in')
BODY='战队: a队 VS b队\n时间: 2026.10.10\n规则: 2/3【KOF】\n地点: 123456789\n------第一轮------\n云玩家  2:0  萌新'


def cloud(rid='1',body=BODY):
    return enrich(dict(id=rid,body=body,winner_site='A队',loser_site='B队',publish_date='2026-10-11',publisher='示例用户'),'2026-10-01','2026-10-31')


def run_db(check):
    async def run():
        name=f'astrbot_battle_report_test_{os.getpid()}_cloud_{uuid4().hex[:6]}'
        db=Database(host=DEFAULTS['mysql_host'],port=DEFAULTS['mysql_port'],user=DEFAULTS['mysql_user'],password=DEFAULTS['mysql_password'],db=name)
        await db.initialize()
        try:await check(db)
        finally:
            assert name.startswith('astrbot_battle_report_test_')
            await db._execute(f'DROP DATABASE `{name}`')
            await db.close()
    asyncio.run(run())


def test_archive_upsert_and_migration_replay_leave_local_tables_untouched():
    async def check(db):
        first=await db.archive_cloud_reports([cloud()],'a队','https://rep.ygobbs2.com/')
        assert first==dict(total=1,inserted=1,refreshed=0)
        second=await db.archive_cloud_reports([cloud(body=BODY.replace('2:0','2:1'))],'a队','https://rep.ygobbs2.com/')
        assert second['inserted']==0 and second['refreshed']==1
        rows=await db.get_cloud_reports_by_ids([1]);assert len(rows)==1 and '2:1' in rows[0]['body']
        assert (await db._query('SELECT COUNT(*) AS n FROM matches'))[0]['n']==0
        assert (await db._query('SELECT COUNT(*) AS n FROM duels'))[0]['n']==0
        await db._execute('UPDATE schema_version SET version=20')
        await db._init_schema();await db._init_schema()
        assert (await db._query('SELECT MAX(version) AS v FROM schema_version'))[0]['v']==SCHEMA_VERSION
        assert len(await db.get_cloud_reports_by_ids([1]))==1
    run_db(check)


def test_daily_friendly_limits_count_whole_matches_across_groups_and_scope_month_and_home():
    from friendly_audit import daily_friendly_limits
    async def check(db):
        fixtures=[]
        fixtures += [('2026-11-01','a队','b队','A队','a队','friendly',bool(i%2)) for i in range(4)]
        fixtures += [('2026-11-01','a队','b队','B队','a队','friendly',False) for _ in range(3)]
        fixtures += [('2026-11-02','a队','b队',winner,'a队','friendly',False) for winner in ['A队']*3+['B队']*3]
        fixtures += [('2026-11-30','a队','c队','A队','a队','friendly',False) for _ in range(4)]
        fixtures += [('2026-11-01','a队','b队',winner,'a队','friendly',False) for winner in ['', '无关队']]
        fixtures += [('2026-11-01','c队','d队','C队','a队','friendly',False),
                     ('2026-11-01','a队','a队','A队','a队','friendly',False),
                     ('2026-11-01','a队','b队','A队','b队','friendly',False),
                     ('2026-11-01','a队','b队','A队','a队','raid',False),
                     ('2026-10-31','a队','b队','A队','a队','friendly',False),
                     ('2026-12-01','a队','b队','A队','a队','friendly',False)]
        ids = []
        for i,(day,a,b,winner,home,kind,reverse) in enumerate(fixtures):
            if reverse:a,b=b,a
            score='2:0' if winner.upper()==a.upper() else '0:2'
            header_b='b队' if a==b else b
            body=f'战队: {a} VS {header_b}\n时间: {day.replace("-", ".")}\n规则: 2/3【KOF】\n地点: 123456789\n------第一轮------\n玩家{i}  {score}  萌新{i}\n遗老{i}  {score}  对手{i}'
            parsed=parse_battle_report(body).report;parsed.group_id=f'group-{i%2}'
            mid=await db.insert_report(parsed,winner,home,body)
            ids.append(mid)
            if a==b:await db._execute('UPDATE matches SET team_b=%s WHERE id=%s',(b,mid))
            if kind=='raid':await db._execute('UPDATE matches SET kind=%s WHERE id=%s',(kind,mid))
        await db.archive_cloud_reports([cloud()],'a队','https://rep.ygobbs2.com/')
        before=await db._query('SELECT * FROM matches ORDER BY id')
        counts=await db.get_daily_friendly_counts('a队','2026-11-01','2026-11-30')
        data=daily_friendly_limits(counts,'a队',limit=1)
        assert data['summary']==dict(reports=17,skipped_reports=4,days=3,pair_days=3,
                                     exceeded_days=2,exceeded_pairs=2,excess_wins=2)
        assert data['total']==2 and data['records'][0]['date']=='2026-11-01'
        second=daily_friendly_limits(counts,'a队',offset=1,limit=1)
        assert second['summary']==data['summary'] and second['records'][0]['date']=='2026-11-30'
        assert data['records'][0]['opponent_wins']==3
        assert daily_friendly_limits(counts,'a队',only_exceeded=False)['total']==3
        details=await db.get_daily_friendly_reports('a队','2026-11-01','b队',0,2)
        assert details['total']==7 and len(details['records'])==2
        assert all(len(r['duels'])==2 for r in details['records'])
        next_page=await db.get_daily_friendly_reports('a队','2026-11-01','B队',2,2)
        assert [r['match_id'] for r in details['records']] == ids[:2]
        assert [r['match_id'] for r in next_page['records']] == ids[2:4]
        assert (await db.get_daily_friendly_reports('a队','2026-11-01','c队',0,30))['total']==0
        assert not await db.get_daily_friendly_counts('c队','2026-11-01','2026-11-30')
        assert await db._query('SELECT * FROM matches ORDER BY id')==before
        assert (await db._query('SELECT MAX(version) AS v FROM schema_version'))[0]['v']==SCHEMA_VERSION
    run_db(check)


def test_archive_batch_is_atomic_on_sql_failure():
    async def check(db):
        await db._execute("""CREATE TRIGGER reject_cloud BEFORE INSERT ON cloud_battle_reports FOR EACH ROW
                           BEGIN IF NEW.cloud_id=2 THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='isolated rollback test'; END IF; END""")
        with pytest.raises(Exception,match='isolated rollback test'):
            await db.archive_cloud_reports([cloud('1'),cloud('2')],'a队','https://rep.ygobbs2.com/')
        assert (await db._query('SELECT COUNT(*) AS n FROM cloud_battle_reports'))[0]['n']==0
    run_db(check)


async def insert_friendly(db, day, player, *, winner='A队', home='A队', reverse=False):
    a, b = ('B队', 'A队') if reverse else ('A队', 'B队')
    score = '2:0' if winner == a else '0:2'
    body = BODY.replace('a队 VS b队', f'{a} VS {b}').replace('2026.10.10', day.isoformat())
    body = body.replace('云玩家  2:0  萌新', f'{player} {score} 萌新')
    report = parse_battle_report(body).report
    report.group_id = player
    return await db.insert_report(report, winner, home, body), body


def test_move_friendly_date_preserves_original_and_checks_both_teams_and_duplicates():
    async def check(db):
        old = date(2026, 11, 1)
        new = date(2026, 10, 31)
        blocked = date(2026, 11, 3)
        duplicate_day = date(2026, 11, 4)
        mid, original = await insert_friendly(db, old, '示例 玩家')
        for i in range(3):
            await insert_friendly(db, new, f'对手胜{i}', winner='B队', reverse=bool(i % 2))
        for i in range(2):
            await insert_friendly(db, new, f'本队胜{i}', reverse=bool(i % 2))
        for i in range(4):
            await insert_friendly(db, blocked, f'对手额外胜{i}', winner='B队')
        await insert_friendly(db, new, '另一战队归档', home='B队')
        await insert_friendly(db, duplicate_day, '示例 玩家')
        await db.set_reports_export_sent_through('A队', mid, True)

        preview = await db.move_daily_friendly_report('A队', mid, old, new, save=False)
        assert (preview['wins'], preview['opponent_wins'], preview['next_wins'], preview['next_opponent_wins']) == (2, 3, 3, 3)
        assert preview['allowed'] and not preview['saved']
        denied = await db.move_daily_friendly_report('A队', mid, old, blocked, save=True)
        assert not denied['allowed'] and not denied['saved'] and denied['next_opponent_wins'] == 4
        with pytest.raises(ValueError, match='相同内容'):
            await db.move_daily_friendly_report('A队', mid, old, duplicate_day, save=True)
        with pytest.raises(ValueError, match='找不到'):
            await db.move_daily_friendly_report('B队', mid, old, new, save=True)
        assert (await db.get_webui_local_reports_by_ids('A队', [mid]))[0]['match_time'] == str(old)
        assert (await db.get_player_record('A队', '示例 玩家', str(new), str(new)))['wins'] == 0

        saved = await db.move_daily_friendly_report('A队', mid, old, new, save=True)
        assert saved['saved']
        r, = await db.get_webui_local_reports_by_ids('A队', [mid])
        assert r['match_time'] == str(new) and r['raw_text'] == original and r['export_sent']
        assert f'时间: {new}' in report_to_text(r)
        assert '示例 玩家  2:0  萌新' in report_to_text(r)
        assert (await db.get_player_record('A队', '示例 玩家', str(new), str(new)))['wins'] == 1
        moved_body = parse_battle_report(report_to_text(r)).report
        with pytest.raises(DuplicateReportError) as error:
            await db.insert_report(moved_body, 'A队', 'A队')
        assert error.value.match_id == mid
        with pytest.raises(ValueError, match='日期已变化'):
            await db.move_daily_friendly_report('A队', mid, old, new, save=True)
    run_db(check)


def test_two_concurrent_friendly_date_moves_share_destination_capacity():
    async def check(db):
        old, new = date(2026, 11, 1), date(2026, 11, 2)
        ids = [(await insert_friendly(db, old, f'待移{i}'))[0] for i in range(2)]
        for i in range(2):
            await insert_friendly(db, new, f'目标已有{i}')
        results = await asyncio.gather(
            *(db.move_daily_friendly_report('A队', mid, old, new, save=True) for mid in ids),
        )
        assert sorted(item['next_wins'] for item in results) == [3, 4]
        assert sum(item['saved'] for item in results) == 1
        details = await db.get_daily_friendly_reports('a队', str(new), 'B队', 0, 30)
        assert details['total'] == 3
    run_db(check)


def test_concurrent_same_cloud_id_has_single_row():
    async def check(db):
        results=await asyncio.gather(*(db.archive_cloud_reports([cloud()],'a队','https://rep.ygobbs2.com/') for _ in range(3)))
        assert sum(r['inserted'] for r in results)==1
        assert (await db._query('SELECT COUNT(*) AS n FROM cloud_battle_reports'))[0]['n']==1
    run_db(check)


def test_local_pagination_and_team_scoped_id_lookup():
    async def check(db):
        ids=[]
        for name,home,day in [
            ('云玩家','a队','20'), ('遗老','a队','01'), ('复读机','b队','02'),
            ('示例甲','a队','10'), ('示例乙','a队','01'),
        ]:
            body=BODY.replace('云玩家',name).replace('2026.10.10',f'2026.10.{day}')
            parsed=parse_battle_report(body).report;parsed.group_id='test-group';parsed.submitted_name='示例上传者';parsed.created_at=1
            ids.append(await db.insert_report(parsed,'A队',home,body))
        first=await db.get_webui_local_reports('a队','2026-10-01','2026-10-31','all',0,2)
        second=await db.get_webui_local_reports('a队','2026-10-01','2026-10-31','all',2,2)
        assert first['total']==second['total']==4
        assert [r['match_id'] for r in first['records']]==[ids[1],ids[4]]
        assert [r['match_id'] for r in second['records']]==[ids[3],ids[0]]
        assert first['records'][0]['created_at']==1
        assert not await db.get_webui_local_reports_by_ids('a队',[ids[2]])
        await db.archive_cloud_reports([cloud()],'a队','https://rep.ygobbs2.com/')
        assert (await db.get_webui_local_reports('a队','2026-10-01','2026-10-31','all',0,30))['total']==4
        assert (await db.get_cloud_reports('2026-10-01','2026-10-31','a队',0,30))['total']==1
    run_db(check)


def test_webui_outcome_filters_sql_count_and_pages_for_local_and_cloud():
    async def check(db):
        wins=[]
        for i,(winner,kind,other_team) in enumerate([
            ('A队','friendly',False),('B队','friendly',False),('', 'friendly',False),
            ('A队','raid',False),('无关队','friendly',False),('C队','friendly',True),
        ]):
            body=BODY.replace('云玩家',f'示例玩家{i}')
            if other_team:body=body.replace('a队 VS b队','c队 VS d队')
            parsed=parse_battle_report(body).report;parsed.group_id='isolated-group'
            mid=await db.insert_report(parsed,winner,'a队',body)
            await db._execute('UPDATE matches SET kind=%s WHERE id=%s',(kind,mid))
            if winner=='A队':wins.append(mid)
        first=await db.get_webui_local_reports('a队','2026-10-01','2026-10-31','all',0,1,outcome='win')
        second=await db.get_webui_local_reports('a队','2026-10-01','2026-10-31','all',1,1,outcome='win')
        assert first['total']==second['total']==2
        assert {first['records'][0]['match_id'],second['records'][0]['match_id']}==set(wins)
        assert (await db.get_webui_local_reports('a队','2026-10-01','2026-10-31','all',0,30,outcome='loss'))['total']==1
        assert (await db.get_webui_local_reports('a队','2026-10-01','2026-10-31','friendly',0,30,outcome='win'))['total']==1
        assert (await db.get_webui_local_reports('a队','2026-10-01','2026-10-31','raid',0,30,outcome='win'))['total']==1
        await db.set_reports_export_sent_through('a队', wins[-1], True)
        start, end = '2026-10-01', '2026-10-31'
        for offset, match_id in enumerate(wins):
            page = await db.get_webui_local_reports('a队', start, end, 'all', offset, 1, outcome='win', sent=True)
            assert page['total'] == 2
            record, = page['records']
            assert record['match_id'] == match_id and record['export_sent']
        unsent = await db.get_webui_local_reports('a队', start, end, 'friendly', 0, 1, sent=False)
        assert unsent['total'] == 2 and not unsent['records'][0]['export_sent']
        assert (await db.get_webui_local_reports('a队', start, end, 'raid', 0, 1, sent=False))['total'] == 0
        assert (await db.get_webui_local_reports('a队', start, end, 'all', 0, 1))['total'] == 6
        rows=[cloud(str(i),BODY.replace('2026.10.10',f'2026.10.{day}'))
              for i,day in enumerate(('20','01','25','01'),1)]
        rows[1].update(winner_site='B队',loser_site='A队')
        rows[2].update(winner_site='',loser_site='',match_time=None,publish_date='2026-10-12')
        rows[3].update(winner_site='C队',loser_site='D队')
        await db.archive_cloud_reports(rows,'a队','https://rep.ygobbs2.com/')
        assert (await db.get_cloud_reports('2026-10-01','2026-10-31','a队',0,30))['total']==4
        cloud_first=await db.get_cloud_reports('2026-10-01','2026-10-31','a队',0,2)
        cloud_second=await db.get_cloud_reports('2026-10-01','2026-10-31','a队',2,2)
        assert [r['cloud_id'] for r in cloud_first['records']]==[2,4]
        assert [r['cloud_id'] for r in cloud_second['records']]==[3,1]
        assert (await db.get_cloud_reports('2026-10-01','2026-10-31','a队',0,30,outcome='win'))['total']==1
        assert (await db.get_cloud_reports('2026-10-01','2026-10-31','a队',0,30,outcome='loss'))['total']==1
    run_db(check)


def test_web_admin_team_lookup_is_qq_scoped_and_follows_revocation():
    async def check(db):
        await db.set_team_admins('a队',['20000001','20000003'])
        await db.set_team_admins('c队',['20000002','20000003'])
        assert await db.get_team_admin_qqs()==['20000001','20000002','20000003']
        assert await db.get_admin_teams('20000001')==['a队']
        assert set(await db.get_admin_teams('20000003'))=={'a队','c队'}
        assert await db.get_admin_teams("20000001' OR 1=1 --")==[]
        await db.remove_team_admin('a队','20000003')
        assert await db.get_admin_teams('20000003')==['c队']
        await db.set_team_admins('c队',['20000002'])
        assert await db.get_admin_teams('20000003')==[]
        assert await db.get_team_admin_qqs()==['20000001','20000002']
    run_db(check)


def test_management_team_overview_includes_admin_and_role_only_teams_and_bound_groups():
    async def check(db):
        await db.set_team_admins('管理员队',['20000001','20000002'])
        uid=await db.find_or_create_user('角色队','云玩家','20000001')
        await db.bind_player_to_user('角色队','示例 ID',uid)
        await db.set_group_home('12345678','角色队')
        await db.set_group_chat_type('12345678','战报群')
        await db.set_group_ban('12345678',True)
        result=await db.get_webui_teams('',0,1)
        assert result['total']==2 and len(result['records'])==1
        admin=(await db.get_webui_teams('管理员',0,30))['records'][0]
        assert admin['admins']==['20000001','20000002'] and admin['member_count']==0
        role=(await db.get_webui_teams('角色',0,30))['records'][0]
        assert role['member_count']==role['player_count']==1
        assert role['groups']==[dict(group_id='12345678',banned=True,chat_type='战报群',official_ids=[])]
        assert (await db.get_webui_teams("' OR 1=1 --",0,30))['total']==0
        assert (await db.get_webui_teams('%',0,30))['total']==0
        await db.set_team_admins('管理员队',['20000003'],expected=['20000002','20000001'])
        with pytest.raises(ValueError,match='已变化'):
            await db.set_team_admins('管理员队',[],expected=['20000001'])
        assert await db.get_team_admins('管理员队')==['20000003']
    run_db(check)


def test_member_list_shows_only_current_team_and_qq_mc_bindings():
    async def check(db):
        first = await db.save_webui_member("KC", "红莲", "20000001")
        await db.save_webui_member("KC", "Ice  Player", "")
        await db.save_webui_member("KC", "别天", "20000002")
        await db.save_webui_member("FW", "红莲", "20000001")
        await db.bind_player_to_user("KC", "原参赛名", int(first))
        for name in ("Ice  Player", "ice  player", "陆枫"):
            await db.bind_mc_id("KC", "20000001", name)
        await db.bind_mc_id("FW", "20000001", "其他队账号")
        await db.bind_mc_id("KC", "other:20000001", "其他平台账号")
        await db.bind_mc_id("KC", "20000003", "新QQ的账号")
        page = await db.get_webui_members("KC", "", 0, 30)
        assert page["total"] == 3
        member, unlinked, unbound = page["records"]
        assert member["mc_ids"] == await db.get_mc_ids("KC", "20000001")
        assert member["mc_ids"] == ["陆枫"]
        assert member["players"] == ["原参赛名"]
        assert unlinked["mc_ids"] == unbound["mc_ids"] == []
        assert (await db.get_webui_members("FW", "", 0, 1))["records"][0]["mc_ids"] == ["其他队账号"]
        await db.unbind_mc_id("KC", "20000001", "陆枫")
        result = await db.get_webui_members("KC", "原参赛名", 0, 1)
        assert result["records"][0]["mc_ids"] == []
        await db.bind_mc_id("KC", "20000001", "Ice  Player")
        assert (await db.get_webui_members("KC", "红莲", 0, 1))["records"][0]["mc_ids"] == ["Ice  Player"]
        await db.save_webui_member("KC", "红莲", "20000003", user_id=int(first),
                                   expected=dict(name="红莲", qq_id="20000001"))
        result = await db.get_webui_members("KC", "红莲", 0, 1)
        assert result["records"][0]["mc_ids"] == ["新QQ的账号"]
        assert await db.get_mc_ids("KC", "20000001") == ["Ice  Player"]
    run_db(check)


def test_management_member_and_id_search_is_team_scoped_paginated_and_preserves_spaces():
    async def check(db):
        first=await db.save_webui_member('a队','云 玩家','20000001')
        second=await db.save_webui_member('a队','萌新','')
        foreign=await db.save_webui_member('b队','云 玩家','20000001')
        await db.bind_player_to_user('a队','示例  ID',int(first))
        await db.bind_player_to_user('a队','另一 ID',int(second))
        await db.bind_player_to_user('b队','示例  ID',int(foreign))
        page=await db.get_webui_members('a队','',0,1)
        assert page['total']==2 and page['records'][0]['id']==first
        assert page['records'][0]['players']==['示例  ID']
        assert (await db.get_webui_members('a队','',1,1))['records'][0]['id']==second
        for keyword in ['云 玩家','20000001','示例  ID']:
            result=await db.get_webui_members('a队',keyword,0,30)
            assert result['total']==1 and result['records'][0]['id']==first
        assert (await db.get_webui_members('a队',"' OR 1=1 --",0,30))['total']==0
        ids=await db.get_webui_players('a队','',0,1)
        assert ids['total']==2 and ids['records'][0]['user_id']==first
        await db.unbind_player('a队','另一 ID')
        unbound=await db.get_webui_players('a队','',0,30,unbound=True)
        assert unbound['total']==1 and unbound['records'][0]['user_id'] is None
        assert unbound['records'][0]['player_name']=='另一 ID'
    run_db(check)


def test_management_role_edit_rejects_conflicts_and_unlinks_official_identity_atomically():
    async def check(db):
        uid=int(await db.save_webui_member('a队','云玩家','20000001'))
        await db.save_webui_member('a队','萌新','20000002')
        await db.set_team_admins('a队',['20000001'])
        request=await db.request_official_link('a队','test-app','test-open','云玩家')
        assert await db.confirm_official_link(request['code'],'20000001')=='ok'
        await db.request_official_link('a队','other-app','other-open','云玩家')
        expected=dict(name='云玩家',qq_id='20000001')
        for name,qq in [('萌新','20000001'),('云玩家','20000002')]:
            with pytest.raises(ValueError):await db.save_webui_member('a队',name,qq,user_id=uid,expected=expected)
        with pytest.raises(ValueError):await db.save_webui_member('b队','云玩家','',user_id=uid,expected=expected)
        with pytest.raises(ValueError,match='已变化'):await db.save_webui_member('a队','改名','',user_id=uid,expected=dict(name='旧名称',qq_id='20000001'))
        await db._execute("""CREATE TRIGGER reject_web_edit BEFORE UPDATE ON users FOR EACH ROW
            BEGIN IF NEW.name='拒绝修改' THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='management rollback'; END IF; END""")
        with pytest.raises(Exception,match='management rollback'):
            await db.save_webui_member('a队','拒绝修改','20000003',user_id=uid,expected=expected)
        assert len(await db._query('SELECT * FROM official_user_accounts WHERE user_id=%s',(uid,)))==1
        assert len(await db._query('SELECT * FROM official_link_requests WHERE user_id=%s',(uid,)))==1
        assert (await db.get_user_by_id(uid))['qq_id']=='20000001'
        await db.save_webui_member('a队','新 名字','20000001',user_id=uid,expected=expected)
        assert len(await db._query('SELECT * FROM official_user_accounts WHERE user_id=%s',(uid,)))==1
        await db.save_webui_member('a队','新 名字','20000003',user_id=uid,expected=dict(name='新 名字',qq_id='20000001'))
        assert not await db._query('SELECT * FROM official_user_accounts WHERE user_id=%s',(uid,))
        assert not await db._query('SELECT * FROM official_link_requests WHERE user_id=%s',(uid,))
        assert await db.get_team_admins('a队')==['20000001']
        assert not await db.get_admin_teams('20000003')
    run_db(check)


def test_management_id_transfer_requires_current_owner_and_same_team_and_never_invents_ids():
    async def check(db):
        first=int(await db.save_webui_member('a队','云玩家',''))
        second=int(await db.save_webui_member('a队','萌新',''))
        foreign=int(await db.save_webui_member('b队','云玩家',''))
        await db.bind_player_to_user('a队','示例 ID',first)
        with pytest.raises(ValueError,match='没有这个'):
            await db.set_webui_player_owner('a队','不存在ID',second,expected_owner=None)
        with pytest.raises(ValueError,match='不属于'):
            await db.set_webui_player_owner('a队','示例 ID',foreign,expected_owner=first)
        assert (await db.get_player_binding('a队','示例 ID'))['user_id']==first
        await db.set_webui_player_owner('a队','示例 ID',second,expected_owner=first)
        with pytest.raises(ValueError,match='已变化'):
            await db.set_webui_player_owner('a队','示例 ID',None,expected_owner=first)
        await db.set_webui_player_owner('a队','示例 ID',None,expected_owner=second)
        results=await asyncio.gather(db.set_webui_player_owner('a队','示例 ID',first,expected_owner=None),
                                    db.set_webui_player_owner('a队','示例 ID',second,expected_owner=None),return_exceptions=True)
        assert sum(result is None for result in results)==1
        assert sum(isinstance(result,ValueError) for result in results)==1
        assert (await db._query('SELECT COUNT(*) AS n FROM player_ids'))[0]['n']==1
        assert (await db._query('SELECT COUNT(*) AS n FROM matches'))[0]['n']==0
    run_db(check)
