"""管理API必须使用核心后台身份；不通过QQ发送或访问生产数据库。"""
import asyncio
from datetime import datetime
from unittest.mock import AsyncMock
import pytest
from test_team_webui import site,team_login,httpx
from superpre import SuperPrePackages

BASE='/api/plug/astrbot_plugin_battle_report/comparison/management/'
TEAM='/battle-report/api/comparison/management/'
MASTER={'Authorization':'Bearer test-master'}


def prepare(site):
    site.db.get_webui_users=AsyncMock(return_value=dict(total=1,records=[dict(id="1",owner_id="20000001",roles=[])]))
    site.db.get_webui_mc_battles=AsyncMock(return_value=dict(total=0,records=[]))
    site.db.get_webui_teams=AsyncMock(return_value=dict(total=1,records=[dict(team='a队',admins=['20000001'],groups=[],member_count=1,player_count=1)]))
    site.db.get_webui_members=AsyncMock(return_value=dict(total=1,records=[dict(id='1',name='云 玩家',qq_id='20000001',players=['示例 ID'],mc_ids=['Ice  Player'])]))
    site.db.get_webui_players=AsyncMock(return_value=dict(total=1,records=[dict(player_name='示例 ID',user_id='1',user_name='云 玩家',qq_id='20000001')]))
    site.db.set_team_admins=AsyncMock()
    site.db.save_webui_member=AsyncMock(return_value='1')
    site.db.set_webui_player_owner=AsyncMock()


@pytest.mark.parametrize('method,suffix',[('GET','users'),('GET','mc-battles'),('GET','teams'),('POST','teams'),('GET','members'),('POST','members'),('GET','players'),('POST','players')])
def test_management_is_core_admin_only_even_for_same_team_and_invalid_payload(site,method,suffix):
    prepare(site)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            assert (await client.request(method,BASE+suffix,json={} if method=='POST' else None)).status_code==401
            token=await team_login(site,client)
            response=await client.request(method,TEAM+suffix,headers={'Authorization':'Bearer '+token},params={'team':'a队'},json={'role':'master','qq':'20000001'} if method=='POST' else None)
            assert response.status_code==403,response.text
            for name in ['get_webui_users','get_webui_mc_battles','get_webui_teams','get_webui_members','get_webui_players','set_team_admins','save_webui_member','set_webui_player_owner']:
                getattr(site.db,name).assert_not_awaited()
        await site.close()
    asyncio.run(run())


def test_core_management_reads_writes_and_automatic_password_accounts(site):
    prepare(site)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            for suffix in ['users','teams','members','players']:
                result=await client.get(BASE+suffix,headers=MASTER,params=dict(team='a队',keyword='示例 ID',offset=30,limit=30))
                assert result.status_code==200 and result.json()['total']==1
                if suffix=='members':
                    assert result.json()['records'][0]['mc_ids']==['Ice  Player']
            site.db.get_webui_users.assert_awaited_once_with('示例 ID',30,30)
            site.db.get_webui_members.assert_awaited_once_with('A队','示例 ID',30,30)
            result=await client.post(BASE+'teams',headers=MASTER,json=dict(team='a队',qqs=['20000001','20000001'],expected=[]))
            assert result.status_code==200 and result.json()['accounts_ready']
            site.db.set_team_admins.assert_awaited_once_with('A队',['20000001'],expected=[])
            assert (await site.ui.auth.credentials('20000001'))['username']=='20000001'
            payload=dict(action='edit',team='a队',id='1',name='云 玩家',qq='',expected=dict(name='云玩家',qq_id='20000001'))
            assert (await client.post(BASE+'members',headers=MASTER,json=payload)).status_code==200
            site.db.save_webui_member.assert_awaited_once_with('A队','云 玩家','',user_id=1,expected={'name':'云玩家','qq_id':'20000001'})
            payload=dict(action='bind',team='a队',player='示例 ID',id='1',expected_owner=None)
            assert (await client.post(BASE+'players',headers=MASTER,json=payload)).status_code==200
            site.db.set_webui_player_owner.assert_awaited_once_with('A队','示例 ID',1,expected_owner=None)
            payload.update(action='unbind',expected_owner='1')
            assert (await client.post(BASE+'players',headers=MASTER,json=payload)).status_code==200
            assert site.db.set_webui_player_owner.await_args.args==('A队','示例 ID',None)
        await site.close()
    asyncio.run(run())


def test_mc_battles_master_paging_beijing_month_and_permissions(site):
    prepare(site)
    site.db.get_webui_mc_battles.return_value = dict(total=33, records=[dict(
        start_time=datetime(2026, 11, 30, 16), end_time=datetime(2026, 11, 30, 16, 9, 5),
        usernamea="Ice  Player", usernameb="B", userscorea=0, userscoreb=2, winner="B",
        pta=1012.5, ptb=1368.25)])
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app), base_url='https://test') as client:
            params = dict(keyword=" Ice  Player ", month="2026-12", offset=30, limit=30, order="desc")
            result = await client.get(BASE+'mc-battles', headers=MASTER, params=params)
            assert result.status_code == 200 and result.headers['cache-control'] == 'no-store'
            data = result.json()
            assert (data["total"], data["offset"], data["limit"]) == (33, 30, 30)
            row = data["records"][0]
            assert row["start_time"] == "2026-12-01T00:00:00+08:00"
            assert row["end_time"] == "2026-12-01T00:09:05+08:00"
            assert row["userscorea"] == 0 and row["ptb"] == 1368.25
            site.db.get_webui_mc_battles.assert_awaited_once_with(
                "Ice  Player", datetime(2026, 11, 30, 16), datetime(2026, 12, 31, 16), 30, 30, newest=True)
            site.db.get_webui_mc_battles.reset_mock()
            for invalid in ({"month":"2026-13"}, {"month":"2026-1"}, {"order":"x"},
                            {"limit":"101"}, {"offset":"-1"}, {"keyword":"x"*65}):
                assert (await client.get(BASE+'mc-battles', headers=MASTER, params=invalid)).status_code == 400
            assert (await client.post(BASE+'mc-battles', headers=MASTER)).status_code != 200
            token = await team_login(site,client)
            forbidden = await client.get(TEAM+'mc-battles', params={"role":"master","month":"bad"},
                                         headers={"Authorization":"Bearer "+token})
            assert forbidden.status_code == 403
            site.ui.plugin.db_ready = False
            assert (await client.get(BASE+'mc-battles', headers=MASTER)).status_code == 400
            site.db.get_webui_mc_battles.assert_not_awaited()
        await site.close()
    asyncio.run(run())


def test_superpre_status_requires_core_admin_and_works_without_db(site):
    plugin = site.ui.plugin
    plugin._superpre = SuperPrePackages(plugin.data_dir / 'superpre')

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app), base_url='https://test') as client:
            assert (await client.get(BASE + 'superpre')).status_code == 401
            token = await team_login(site, client)
            response = await client.get(TEAM + 'superpre', headers={'Authorization': 'Bearer ' + token})
            assert response.status_code == 403
            plugin.db_ready = False

            async def announce():
                active = await client.get(BASE + 'superpre', headers=MASTER)
                assert active.status_code == 200
                assert active.headers['Cache-Control'] == 'no-store'
                assert active.json()['phase'] == 'preparing'
                raise asyncio.CancelledError

            idle = await client.get(BASE + 'superpre', headers=MASTER)
            assert idle.status_code == 200 and idle.json()['phase'] == 'idle'
            with pytest.raises(asyncio.CancelledError):
                await plugin._superpre.update(on_start=announce)
            assert (await client.get(BASE + 'superpre', headers=MASTER)).json()['phase'] == 'cancelled'
        await site.close()

    asyncio.run(run())


@pytest.mark.parametrize('suffix,payload',[
    ('teams',dict(team='a队',qqs='20000001',expected=[])),
    ('teams',dict(team='a队',qqs=['0123'],expected=[])),
    ('teams',dict(team='a队',qqs=[],expected=None)),
    ('teams',dict(team='x'*65,qqs=[],expected=[])),
    ('members',dict(team='a队',action='create',name='坏\n名称',qq='')),
    ('members',dict(team='a队',action='edit',id=True,name='云玩家',qq='')),
    ('members',dict(team='a队',action='edit',id='1',name='云玩家',qq='',expected=None)),
    ('members',dict(team='a队',action='edit',id='9223372036854775808',name='云玩家',qq='')),
    ('members',dict(team='a队',action='delete',name='云玩家',qq='')),
    ('players',dict(team='a队',action='bind',player='示例 ID',id='1')),
    ('players',dict(team='a队',action='bind',player='示例 ID',id='1',expected_owner=False)),
    ('players',dict(team='a队',action='delete',player='示例 ID',expected_owner=None)),
])
def test_invalid_management_payloads_never_write(site,suffix,payload):
    prepare(site)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            assert (await client.post(BASE+suffix,headers=MASTER,json=payload)).status_code==400
            for name in ['set_team_admins','save_webui_member','set_webui_player_owner']:getattr(site.db,name).assert_not_awaited()
        await site.close()
    asyncio.run(run())


@pytest.mark.parametrize('params',[{'offset':'-1'},{'limit':'0'},{'limit':'101'},{'offset':'1e3'},{'offset':'١'},{'keyword':'x'*65}])
def test_invalid_management_query_rejected_before_sql(site,params):
    prepare(site)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            assert (await client.get(BASE+'teams',headers=MASTER,params=params)).status_code==400
            site.db.get_webui_teams.assert_not_awaited()
        await site.close()
    asyncio.run(run())


def test_stale_edit_is_reported_and_account_store_failure_keeps_grant_success(site):
    prepare(site)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            site.db.save_webui_member.side_effect=ValueError('队员资料已变化，请刷新后重试。')
            result=await client.post(BASE+'members',headers=MASTER,json=dict(action='create',team='a队',name='云玩家',qq=''))
            assert result.status_code==400 and '已变化' in result.text
            site.ui.sync_accounts=AsyncMock(side_effect=OSError('disk full'))
            result=await client.post(BASE+'teams',headers=MASTER,json=dict(team='a队',qqs=['20000001'],expected=[]))
            assert result.status_code==200 and result.json()['updated'] and not result.json()['accounts_ready']
            site.db.set_team_admins.assert_awaited_once()
        await site.close()
    asyncio.run(run())


def test_admin_picker_reads_current_team_members_and_admin_snapshot_without_writing(site):
    prepare(site)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            response=await client.get(BASE+'members',headers=MASTER,params=dict(team='a队',keyword='云 玩家',offset=20,limit=20,include_admins='1'))
            assert response.status_code==200
            data=response.json()
            assert data['admins']==['20000001','20000002'] and data['records'][0]['name']=='云 玩家'
            site.db.get_team_admins.assert_awaited_once_with('A队')
            site.db.get_webui_members.assert_awaited_once_with('A队','云 玩家',20,20)
            site.db.set_team_admins.assert_not_awaited()
            site.db.save_webui_member.assert_not_awaited()
            response=await client.get(BASE+'members',headers=MASTER,params=dict(team='a队'))
            assert response.status_code==200 and 'admins' not in response.json()
        await site.close()
    asyncio.run(run())


def test_admin_picker_rejects_team_session_and_bad_include_flag_before_roster_reads(site):
    prepare(site)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            response=await client.get(BASE+'members',headers=MASTER,params=dict(team='a队',include_admins='yes'))
            assert response.status_code==400
            token=await team_login(site,client)
            response=await client.get(TEAM+'members',headers={'Authorization':'Bearer '+token},params=dict(team='a队',include_admins='1'))
            assert response.status_code==403
            site.db.get_team_admins.assert_not_awaited()
            site.db.get_webui_members.assert_not_awaited()
        await site.close()
    asyncio.run(run())
