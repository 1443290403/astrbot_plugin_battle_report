"""授权在服务端覆盖所有页面API；SDK运输边界使用最小桩，真实SDK另做浏览器验证。"""
import asyncio
import copy
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from datetime import date
import json
import logging
from pathlib import Path
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

pytest.importorskip('fastapi')
httpx=pytest.importorskip('httpx')
from fastapi import FastAPI,Request
from fastapi.responses import JSONResponse,FileResponse
from report_webui import ComparisonWebUI,atomic_json
from report_site import ComparisonQuery
from standalone_web import StandaloneFrontend
import test_report_comparison_webui as sample


@pytest.fixture
def site(tmp_path,monkeypatch):
    current=ContextVar('test_web_request')
    class PluginRequest:
        def __init__(self,request,username=None,**kwargs):
            self.raw=request;self.username=username;self.query=request.query_params
        async def json(self,default=None):
            try:return await self.raw.json()
            except ValueError:return default
    class Proxy:
        def __getattr__(self,key):return getattr(current.get(),key)
    @contextmanager
    def bind(req):
        token=current.set(req)
        try:yield
        finally:current.reset(token)
    sdk=types.ModuleType('astrbot.api.web')
    sdk.PluginRequest=PluginRequest;sdk.bind_request_context=bind;sdk.request=Proxy()
    sdk.json_response=lambda data:JSONResponse(data)
    sdk.error_response=lambda message,status_code=400:JSONResponse(dict(status='error',message=message),status_code=status_code)
    sdk.file_response=lambda path,filename,content_type:FileResponse(path,filename=filename,media_type=content_type)
    for name in ('astrbot','astrbot.api'):
        module=types.ModuleType(name);module.__path__=[];monkeypatch.setitem(sys.modules,name,module)
    monkeypatch.setitem(sys.modules,'astrbot.api.web',sdk)
    roles={'20000001':['a队'],'20000002':['c队'],'20000003':['a队','c队']}
    local={1:sample.report(),2:dict(sample.report(2),home_team='c队',raw_text=sample.BODY.replace('a队','c队').replace('b队','d队'))}
    def cloud(rid,team,other):
        record=sample.record(str(rid),sample.BODY.replace('a队',team).replace('b队',other))
        return dict(cloud_id=rid,team_a=team,team_b=other,winner_site=team,loser_site=other,query_team=team,
                    match_time='2026-10-10',publish_date='2026-10-11',last_seen_at=1,body=record['body'],
                    parsed_json=json.dumps(record),publisher='示例用户',source_url='https://rep.ygobbs2.com/')
    clouds={101:cloud(101,'a队','b队'),102:cloud(102,'c队','d队')}
    async def local_list(home,*args,**kwargs):
        rows=[copy.deepcopy(r) for r in local.values() if r['home_team'].upper()==home.upper()]
        return dict(total=len(rows),records=rows)
    async def local_ids(home,ids):return [copy.deepcopy(r) for rid,r in local.items() if rid in ids and r['home_team'].upper()==home.upper()]
    async def cloud_list(start,end,team,*args,**kwargs):
        rows=[r for r in clouds.values() if team.upper() in {r['team_a'].upper(),r['team_b'].upper()}]
        return dict(total=len(rows),records=copy.deepcopy(rows))
    db=SimpleNamespace(get_team_admin_qqs=AsyncMock(side_effect=lambda:list(roles)),get_admin_teams=AsyncMock(side_effect=lambda qq:list(roles.get(qq,[]))),get_all_teams=AsyncMock(return_value=['a队','c队']),
        get_dispatch_admin_teams=AsyncMock(return_value=['a队','c队']),get_team_admins=AsyncMock(return_value=['20000001','20000002']),
        get_webui_local_reports=AsyncMock(side_effect=local_list),get_webui_local_reports_by_ids=AsyncMock(side_effect=local_ids),
        set_reports_export_sent_through=AsyncMock(return_value=1),
        get_cloud_reports=AsyncMock(side_effect=cloud_list),get_cloud_reports_by_ids=AsyncMock(side_effect=lambda ids:[copy.deepcopy(r) for rid,r in clouds.items() if rid in ids]),
        archive_cloud_reports=AsyncMock(return_value=dict(inserted=0,refreshed=1)),get_comparison_reports=AsyncMock(return_value=[sample.report()]))
    calls=[]
    async def action(name,**params):
        if name=='get_login_info':return {'user_id':10000001}
        assert name=='send_private_forward_msg';calls.append(params);return {'message_id':len(calls)}
    bot=SimpleNamespace(call_action=action,_wsr_api_clients={10000001:object()})
    platform=SimpleNamespace(meta=lambda:SimpleNamespace(name='aiocqhttp',id='onebot'),get_client=lambda:bot)
    registered=[]
    context=SimpleNamespace(register_web_api=lambda *r:registered.append(r),registered_web_apis=registered,
        platform_manager=SimpleNamespace(platform_insts=[platform]),get_platform_inst=lambda pid:platform if pid=='onebot' else None)
    plugin=SimpleNamespace(context=context,data_dir=tmp_path,db=db,db_ready=True)
    ui=ComparisonWebUI(plugin,logging.getLogger('team-test'));ui.register();ui.dispatch.delay=0
    ui.jobs.client=SimpleNamespace(crawl=AsyncMock(return_value=[sample.record()]))
    app=FastAPI();app.state.core_lifecycle=SimpleNamespace(star_context=context)
    frontend=StandaloneFrontend(context,logging.getLogger('team-test'),webui=ui)
    assert frontend.register(SimpleNamespace(_app=app))
    @app.api_route('/api/plug/{path:path}',methods=['GET','POST'])
    async def master(request:Request,path:str):
        if request.headers.get('authorization')!='Bearer test-master':return JSONResponse({},status_code=401)
        endpoint=path.removeprefix('astrbot_plugin_battle_report/')
        import re
        for pattern,fn,methods in ui.endpoints():
            match=re.fullmatch(re.sub(r'<([a-z_]+)>',r'(?P<\1>[^/]+)','comparison/'+pattern),endpoint)
            if match and request.method in methods:
                with bind(PluginRequest(request,username='master')):return await fn(**match.groupdict())
        return JSONResponse({},status_code=404)
    async def close():frontend.close();await ui.close()
    return SimpleNamespace(app=app,ui=ui,roles=roles,db=db,calls=calls,bot=bot,close=close)


async def team_login(site,client,qq='20000001'):
    code=await site.ui.auth.issue_code(qq)
    response=await client.post('/battle-report/auth/code-login',json={'code':code})
    assert response.status_code==200,response.text
    return response.json()['data']['token']


def test_friendly_audit_summary_and_details_stay_in_authorized_team_scope(site):
    site.db.get_daily_friendly_counts=AsyncMock(return_value=[
        dict(match_time='2026-11-01',team_a='a队',team_b='b队',winner='a队',match_count=4),
        dict(match_time='2026-11-01',team_a='b队',team_b='a队',winner='b队',match_count=3),
    ])
    updated = dict(sample.report(), match_time='2026-11-01')
    site.db.get_daily_friendly_reports=AsyncMock(return_value=dict(total=7,records=[updated]))
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            token=await team_login(site,client);headers={'Authorization':'Bearer '+token}
            base='/battle-report/api/comparison/'
            params=dict(team='a队',month='2026-11')
            data=(await client.get(base+'friendly-limits',headers=headers,params=params)).json()
            assert data['summary']['reports']==7 and data['summary']['excess_wins']==1
            assert data['total']==1 and data['records'][0]['wins']==4 and data['records'][0]['opponent_wins']==3
            site.db.get_daily_friendly_counts.assert_awaited_once_with('a队','2026-11-01','2026-11-30')
            detail=await client.get(base+'friendly-limits/reports',headers=headers,params={**params,'day':'2026-11-01','opponent':'b队'})
            assert detail.status_code==200
            row = detail.json()['records'][0]
            assert row['body'] == sample.BODY.replace('2026.10.10', '2026-11-01')
            assert 'original_body' not in row
            site.db.get_daily_friendly_reports.assert_awaited_once_with('a队','2026-11-01','b队',0,30)
            before=site.db.get_daily_friendly_counts.await_count
            assert (await client.get(base+'friendly-limits',headers=headers,params={**params,'team':'c队'})).status_code==403
            assert site.db.get_daily_friendly_counts.await_count==before
            before=site.db.get_daily_friendly_reports.await_count
            assert (await client.get(base+'friendly-limits/reports',headers=headers,params={**params,'team':'c队','day':'2026-11-01','opponent':'d队'})).status_code==403
            assert site.db.get_daily_friendly_reports.await_count==before
            assert (await client.get('/api/plug/astrbot_plugin_battle_report/comparison/friendly-limits',headers=headers,params=params)).status_code==401
            site.roles['20000001']=[]
            assert (await client.get(base+'friendly-limits',headers=headers,params=params)).status_code==401
        await site.close()
    asyncio.run(run())


def test_view_original_local_report_returns_exact_text_with_current_team_permission(site):
    async def run():
        read = site.db.get_webui_local_reports_by_ids
        suffix = '/comparison/local-reports/'
        team_path = '/battle-report/api' + suffix
        master_path = '/api/plug/astrbot_plugin_battle_report' + suffix
        params = {'team': 'a队'}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app), base_url='https://test') as client:
            assert (await client.get(team_path + '1/original', params=params)).status_code == 401
            token = await team_login(site, client)
            headers = {'Authorization': 'Bearer ' + token}
            assert (await client.get(team_path + '1/original', params={'team': 'c队'}, headers=headers)).status_code == 403
            assert (await client.get(team_path + '9223372036854775808/original', params=params, headers=headers)).status_code == 400
            read.assert_not_awaited()

            response = await client.get(team_path + '1/original', params=params, headers=headers)
            assert response.status_code == 200 and response.json() == {'body': sample.BODY}
            read.assert_awaited_once_with('a队', [1])
            assert (await client.get(team_path + '2/original', params=params, headers=headers)).status_code == 400

            master = {'Authorization': 'Bearer test-master'}
            response = await client.get(master_path + '2/original', params={'team': 'c队'}, headers=master)
            assert response.status_code == 200 and response.json()['body'].startswith('战队: c队 VS d队')

            read.side_effect = None
            read.return_value = [{'raw_text': ''}]
            missing = await client.get(team_path + '1/original', params=params, headers=headers)
            assert missing.status_code == 400 and '未存档' in missing.json()['message']
            read.reset_mock()
            site.roles['20000001'] = ['c队']
            assert (await client.get(team_path + '1/original', params=params, headers=headers)).status_code == 403
            read.assert_not_awaited()
        await site.close()
    asyncio.run(run())


def test_local_delete_checks_team_and_returns_original_only_after_success(site):
    original = sample.BODY.replace('\n', '\r\n') + '  \n'
    delete = site.db.delete_team_report = AsyncMock(return_value=(1, original))

    async def run():
        team_base = '/battle-report/api/comparison/local-reports/'
        master_base = '/api/plug/astrbot_plugin_battle_report/comparison/local-reports/'
        team_path, master_path = team_base + '1/delete', master_base + '1/delete'
        payload = {'team': 'a队'}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app), base_url='https://test') as client:
            assert (await client.post(team_path, json=payload)).status_code == 401
            token = await team_login(site, client)
            headers = {'Authorization': 'Bearer ' + token}
            assert (await client.post(master_path, headers=headers, json=payload)).status_code == 401
            assert (await client.get(team_path, headers=headers)).status_code == 405
            assert (await client.post(team_path, headers=headers, json={'team': 'c队'})).status_code == 403
            invalid_id = await client.post(team_base + '9223372036854775808/delete', headers=headers, json=payload)
            assert invalid_id.status_code == 400
            delete.assert_not_awaited()

            response = await client.post(team_path, headers=headers, json=payload)
            assert response.status_code == 200 and response.json() == {'id': '1', 'body': original}
            delete.assert_awaited_once_with('a队', 1, admin_qq='20000001')

            delete.reset_mock()
            site.roles['20000001'] = ['c队']
            assert (await client.post(team_path, headers=headers, json=payload)).status_code == 403
            delete.assert_not_awaited()

            master = {'Authorization': 'Bearer test-master'}
            delete.return_value = (1, None)
            response = await client.post(master_path, headers=master, json=payload)
            assert response.status_code == 200 and response.json() == {'id': '1', 'body': None}
            delete.assert_awaited_once_with('a队', 1, admin_qq=None)
            delete.return_value = None
            assert (await client.post(master_path, headers=master, json=payload)).status_code == 400
        await site.close()

    asyncio.run(run())


def test_friendly_date_preview_and_save_require_current_team_authorization(site):
    move = site.db.move_daily_friendly_report = AsyncMock()

    async def run():
        suffix = 'friendly-limits/reports/1781/date'
        team_path = '/battle-report/api/comparison/' + suffix
        master_path = '/api/plug/astrbot_plugin_battle_report/comparison/' + suffix
        payload = dict(team='a队', old_date='2026-11-01', new_date='2026-10-31', save=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app), base_url='https://test') as client:
            assert (await client.post(team_path, json=payload)).status_code == 401
            token = await team_login(site, client)
            headers = {'Authorization': 'Bearer ' + token}
            for changes in (dict(team='c队'), dict(new_date='2026-11-31'), dict(save='true')):
                response = await client.post(team_path, headers=headers, json={**payload, **changes})
                assert response.status_code == (403 if 'team' in changes else 400)
            move.assert_not_awaited()

            move.return_value = dict(allowed=False, saved=False, next_wins=4)
            preview = await client.post(team_path, headers=headers, json=payload)
            assert preview.status_code == 200 and preview.json() == move.return_value
            move.assert_awaited_once_with('a队', 1781, date(2026, 11, 1), date(2026, 10, 31), save=False)
            move.reset_mock()

            move.return_value = dict(allowed=True, saved=True)
            saved = await client.post(master_path, headers={'Authorization': 'Bearer test-master'},
                                      json={**payload, 'team': 'c队', 'save': True})
            assert saved.status_code == 200 and saved.json()['saved']
            move.assert_awaited_once_with('c队', 1781, date(2026, 11, 1), date(2026, 10, 31), save=True)
            move.reset_mock()
            site.roles['20000001'] = ['c队']
            assert (await client.post(team_path, headers=headers, json={**payload, 'save': True})).status_code == 403
            move.assert_not_awaited()
        await site.close()
    asyncio.run(run())


@pytest.mark.parametrize('changes',[
    dict(month='2026-13'),dict(offset='-1'),dict(limit='101'),dict(only_exceeded='true'),
])
def test_friendly_audit_rejects_invalid_summary_queries_before_reading_db(site,changes):
    site.db.get_daily_friendly_counts=AsyncMock()
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            token=await team_login(site,client)
            response=await client.get('/battle-report/api/comparison/friendly-limits',headers={'Authorization':'Bearer '+token},params={**dict(team='a队',month='2026-11'),**changes})
            assert response.status_code==400
            site.db.get_daily_friendly_counts.assert_not_awaited()
        await site.close()
    asyncio.run(run())


@pytest.mark.parametrize('changes',[
    dict(day='2026-10-31'),dict(day='2026-11-31'),dict(day='2026-11-1'),
    dict(opponent='a队'),dict(opponent='x'*65),dict(opponent='b\n队'),
])
def test_friendly_audit_rejects_invalid_detail_queries_before_reading_db(site,changes):
    site.db.get_daily_friendly_reports=AsyncMock()
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            token=await team_login(site,client)
            response=await client.get('/battle-report/api/comparison/friendly-limits/reports',headers={'Authorization':'Bearer '+token},params={**dict(team='a队',month='2026-11',day='2026-11-01',opponent='b队'),**changes})
            assert response.status_code==400
            site.db.get_daily_friendly_reports.assert_not_awaited()
        await site.close()
    asyncio.run(run())


def test_friendly_audit_database_failure_is_not_reported_as_no_violations(site):
    site.db.get_daily_friendly_counts=AsyncMock(side_effect=RuntimeError('isolated read failure'))
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            token=await team_login(site,client)
            response=await client.get('/battle-report/api/comparison/friendly-limits',headers={'Authorization':'Bearer '+token},params=dict(team='a队',month='2026-11'))
            assert response.status_code==500 and 'summary' not in response.json()
        await site.close()
    asyncio.run(run())


def test_short_login_code_api_accepts_lowercase_and_rejects_invalid_inputs_without_consuming(site):
    async def run():
        code=await site.ui.auth.issue_code('20000001')
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            for invalid in [code[:-1],code+'A',code+'-', 'O0I1AB23', 'Ａ234BCDE', {'code':code}]:
                response=await client.post('/battle-report/auth/code-login',json=dict(code=invalid))
                assert response.status_code==401
            response=await client.post('/battle-report/auth/code-login',json=dict(code=' '+code.lower()+'\n'))
            assert response.status_code==200,response.text
            assert response.json()['data']['actor']['qq']=='20000001'
            assert 'secure' in response.headers['set-cookie'].lower()
            assert (await client.post('/battle-report/auth/code-login',json=dict(code=code))).status_code==401
        await site.close()
    asyncio.run(run())


def test_scoped_login_all_api_boundaries_and_account_management_are_server_enforced(site):
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            master={'Authorization':'Bearer test-master'}
            response=await client.post('/api/plug/astrbot_plugin_battle_report/comparison/accounts',headers=master,
                json=dict(action='sync'))
            assert response.status_code==200,response.text
            assert response.json()['created']==3
            aid=next(a['id'] for a in response.json()['accounts'] if a['qq']=='20000001')
            initial=await client.post('/api/plug/astrbot_plugin_battle_report/comparison/accounts/'+aid,headers=master,json=dict(action='initial'))
            assert initial.status_code==200
            response=await client.post('/battle-report/auth/login',json=dict(username='20000001',password=initial.json()['password']))
            assert response.status_code==200
            token=response.json()['data']['token'];headers={'Authorization':'Bearer '+token}
            assert 'httponly' in response.headers['set-cookie'].lower() and 'path=/battle-report' in response.headers['set-cookie'].lower()
            assert (await client.get('/api/plug/astrbot_plugin_battle_report/comparison/options',headers=headers)).status_code==401
            base='/battle-report/api/comparison/'
            data=(await client.get(base+'options',headers=headers)).json()
            assert data['teams']==['a队'] and data['role']=='team'
            for path in ['local-reports','cloud-reports']:
                own=await client.get(base+path,headers=headers,params=dict(team='a队',month='2026-10'))
                assert own.status_code==200 and own.json()['total']==1
                assert (await client.get(base+path,headers=headers,params=dict(team='c队',month='2026-10'))).status_code==403
                assert (await client.get(base+path,headers=headers,params=dict(team='a队',site_team='c队',month='2026-10'))).status_code==403
            for method,path,body in [('GET','accounts',None),('POST','accounts',dict(username='evil',password='InitialPass8',qq='20000002')),
                                     ('POST','accounts/'+aid,dict(action='delete'))]:
                r=await client.request(method,base+path,headers=headers,json=body)
                assert r.status_code==403,r.text
            assert (await client.get(base+'dispatch/admins',headers=headers,params={'team':'c队'})).status_code==403
            assert (await client.get(base+'dispatch/options',headers=headers)).json()['admin_teams']==['a队']
            site.roles['20000001']=[]
            assert (await client.get(base+'options',headers=headers)).status_code==401
            site.roles['20000001']=['a队']
            assert (await client.get(base+'options',headers=headers)).status_code==401
        await site.close()
    asyncio.run(run())


def test_local_report_sent_status_filter_is_validated_and_team_scoped(site):
    async def run():
        list_reports = site.db.get_webui_local_reports
        path = '/battle-report/api/comparison/local-reports'
        params = dict(team='a队', month='2026-10', kind='friendly', outcome='win', offset=30, limit=10)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app), base_url='https://test') as client:
            token = await team_login(site, client)
            headers = {'Authorization': 'Bearer ' + token}
            for status, sent in ((None, None), ('all', None), ('sent', True), ('unsent', False)):
                query = params if status is None else {**params, 'sent_status': status}
                response = await client.get(path, headers=headers, params=query)
                assert response.status_code == 200
                list_reports.assert_awaited_once_with(
                    'a队', '2026-10-01', '2026-10-31', 'friendly', 30, 10, outcome='win', sent=sent,
                )
                list_reports.reset_mock()
            assert (await client.get(path, headers=headers, params={**params, 'sent_status': 'invalid'})).status_code == 400
            assert (await client.get(path, headers=headers, params={**params, 'team': 'c队', 'sent_status': 'sent'})).status_code == 403
            list_reports.assert_not_awaited()
        await site.close()
    asyncio.run(run())


def test_official_sync_webui_requires_master_and_imports_snowluma_matches(site):
    api = SimpleNamespace(
        list_official_bots=AsyncMock(return_value=[SimpleNamespace(appid='101', platform_id='official-101', online=True),
                                                 SimpleNamespace(appid='202', online=False)]),
        resolve_appid=AsyncMock(side_effect={'official-101': '101'}.get),
        resolve_group_openid=AsyncMock(side_effect=lambda _, group: {'10001': 'GroupA', '10002': 'GroupB'}.get(group)),
        resolve_group_qq=AsyncMock(side_effect=lambda _, oid: {'GroupA': '10001', 'GroupB': '10002'}.get(oid)),
        resolve_openid=AsyncMock(side_effect=lambda _, qq: 'UserA' if qq == '20001' else None),
    )
    star = SimpleNamespace(activated=True, star_cls=SimpleNamespace(public_api=api))
    site.ui.plugin.context.get_registered_star = {'astrbot_plugin_qq_official_plus': star}.get
    site.db.get_all_groups = AsyncMock(return_value=[{'group_id': g} for g in ('10001', '10002', '10003', '10004')])
    site.db.get_official_sync_roles = AsyncMock(return_value=[{'id': i, 'qq_id': str(20000 + i)} for i in (1, 2, 3)])
    site.db.import_official_bindings = AsyncMock(return_value={})

    async def action(name, **params):
        assert params['self_id'] == 10000001
        if name == 'get_group_list':
            return {'status': 'ok', 'data': [{'group_id': g} for g in (10001, 10002, 10003)]}
        assert name == 'get_group_member_list'
        if params['group_id'] == 10002:
            return {'status': 'failed', 'retcode': 100}
        assert params['group_id'] == 10001
        return [{'user_id': 20001}, {'user_id': '20002'}, {'user_id': 20009}]

    async def run():
        site.bot.call_action = action
        path = 'comparison/management/official-sync'
        master_path = '/api/plug/astrbot_plugin_battle_report/' + path
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app), base_url='https://test') as client:
            assert (await client.post(master_path, json={'team': 'a队'})).status_code == 401
            token = await team_login(site, client)
            response = await client.post('/battle-report/api/' + path, headers={'Authorization': 'Bearer ' + token},
                                         json={'team': 'a队'})
            assert response.status_code == 403
            api.list_official_bots.assert_not_awaited()
            response = await client.post(master_path, headers={'Authorization': 'Bearer test-master'},
                                         json={'team': ' a队 ', 'openid': 'client-supplied'})
            assert response.status_code == 200, response.text
            site.db.import_official_bindings.assert_awaited_once_with(
                'A队', [('101', 'GroupA', '10001'), ('101', 'GroupB', '10002')], [('101', 'UserA', 1, '20001')],
            )
            api.resolve_appid.assert_awaited_once_with('official-101')
            assert response.json() == dict(team='A队', unpaired=1, unmatched=1, inaccessible_groups=1,
                                           member_errors=['10002'], connection_errors=0)
        await site.close()
    asyncio.run(run())


def test_export_status_requires_current_team_authorization_or_dashboard_admin(site):
    async def run():
        team_path = '/battle-report/api/comparison/local-reports/export-status'
        master_path = '/api/plug/astrbot_plugin_battle_report/comparison/local-reports/export-status'
        payload = dict(team='a队', cutoff_id='9007199254740993', sent=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app), base_url='https://test') as client:
            assert (await client.post(team_path, json=payload)).status_code == 401
            token = await team_login(site, client)
            headers = {'Authorization': 'Bearer ' + token}
            response = await client.post(team_path, headers=headers, json=payload)
            assert response.status_code == 200
            assert response.json() == {**payload, 'changed': 1}
            write = site.db.set_reports_export_sent_through
            write.assert_awaited_once_with('a队', 9007199254740993, True)
            write.reset_mock()

            other_team = dict(team='c队', cutoff_id='2', sent=False)
            assert (await client.post(team_path, headers=headers, json=other_team)).status_code == 403
            assert (await client.post(master_path, headers=headers, json=other_team)).status_code == 401
            site.roles['20000001'] = ['c队']
            assert (await client.post(team_path, headers=headers, json=payload)).status_code == 403
            write.assert_not_awaited()

            master = {'Authorization': 'Bearer test-master'}
            write.return_value = 0
            response = await client.post(master_path, headers=master, json=other_team)
            assert response.status_code == 200
            assert response.json() == {**other_team, 'changed': 0}
            write.assert_awaited_once_with('c队', 2, False)
        await site.close()
    asyncio.run(run())


def test_export_status_rejects_invalid_values_and_reports_missing_cutoff(site):
    async def run():
        path = '/api/plug/astrbot_plugin_battle_report/comparison/local-reports/export-status'
        headers = {'Authorization': 'Bearer test-master'}
        payload = dict(team='a队', cutoff_id='1', sent=True)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app), base_url='https://test') as client:
            for invalid in ({'team': ''}, {'team': ['a队']}, {'cutoff_id': '0'}, {'cutoff_id': '1 2'},
                            {'cutoff_id': 1}, {'cutoff_id': '9223372036854775808'}, {'sent': 'true'}, {'sent': 0}):
                response = await client.post(path, headers=headers, json={**payload, **invalid})
                assert response.status_code == 400, response.text
            write = site.db.set_reports_export_sent_through
            write.assert_not_awaited()
            write.side_effect = ValueError('截止战报不存在或不属于本战队喵。')
            response = await client.post(path, headers=headers, json=payload)
            assert response.status_code == 400
            assert '截止战报不存在' in response.json()['message']
        await site.close()
    asyncio.run(run())


def test_other_team_jobs_download_cancel_history_and_source_url_cannot_bypass_scope(site):
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            token=await team_login(site,client);headers={'Authorization':'Bearer '+token};base='/battle-report/api/comparison/'
            for team in ['a队','c队']:
                job=await site.ui.jobs.start(dict(team=team,month='2026-10'));await site.ui.jobs.task
                if team=='c队':foreign=job['id']
            opts=(await client.get(base+'options',headers=headers)).json()
            assert len(opts['history'])==1 and opts['history'][0]['query']['team']=='a队'
            for method,suffix in [('GET',''),('GET','/download'),('POST','/cancel')]:
                response=await client.request(method,base+'jobs/'+foreign+suffix,headers=headers,json={} if method=='POST' else None)
                assert response.status_code==403,response.text
            response=await client.post(base+'jobs',headers=headers,json=dict(team='a队',month='2026-10',source_url='https://rep.ygobbs2.com/?c=search&a=sub&groupname=c%E9%98%9F&starttime=2026-10-01&endtime=2026-10-31'))
            assert response.status_code==403
            response=await client.post(base+'jobs',headers=headers,json=dict(team='a队',month='2026-10'))
            assert response.status_code==200;await site.ui.jobs.task
            jid=response.json()['id']
            assert (await client.get(base+'jobs/'+jid+'/download',headers=headers)).status_code==200
        await site.close()
    asyncio.run(run())


def test_dispatch_rejects_forged_references_and_revocation_stops_between_recipients(site):
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            token=await team_login(site,client);headers={'Authorization':'Bearer '+token};base='/battle-report/api/comparison/'
            payload=dict(target_mode='custom',qq_ids='20000010,20000011',platform_id='onebot',self_id='10000001')
            for ref in [dict(source='local',id='2',home_team='c队'),dict(source='cloud',id='102')]:
                response=await client.post(base+'dispatch/prepare',headers=headers,json={**payload,'reports':[ref]})
                assert response.status_code==403,response.text
            own=dict(source='local',id='1',home_team='a队',body='forged')
            response=await client.post(base+'dispatch/prepare',headers=headers,json={**payload,'reports':[own]})
            assert response.status_code==200,response.text
            plan=response.json();assert plan['reports'][0]['body']!='forged'
            original=site.bot.call_action
            async def revoke(name,**params):
                result=await original(name,**params)
                if name=='send_private_forward_msg':site.roles['20000001']=[]
                return result
            site.bot.call_action=revoke
            sent=await client.post(base+'dispatch/'+plan['id']+'/send',headers=headers,json={})
            assert sent.status_code==200,sent.text
            await site.ui.dispatch.task
            assert len(site.calls)==1
            stored=site.ui.dispatch.plans[plan['id']]
            assert stored['entries'][0]['status']=='sent' and stored['entries'][1]['status']=='cancelled'
            assert stored['status']=='interrupted'
        await site.close()
    asyncio.run(run())


def test_credentials_do_not_cross_users_and_logout_replay_limits_are_enforced(site):
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            code=await site.ui.auth.issue_code('20000001')
            response=await client.post('/battle-report/auth/code-login',json=dict(code=code))
            token=response.json()['data']['token']
            assert (await client.post('/battle-report/auth/code-login',json=dict(code=code))).status_code==401
            assert (await client.post('/battle-report/auth/logout',headers={'Authorization':'Bearer '+token})).status_code==200
            assert (await client.get('/battle-report/auth/session',headers={'Authorization':'Bearer '+token})).status_code==401
            assert (await client.post('/battle-report/auth/login',content=b'x'*8193)).status_code==413
            assert (await client.post('/battle-report/auth/login',headers={'Sec-Fetch-Site':'cross-site'},json={})).status_code==403
            assert (await client.get('/battle-report/auth/login')).status_code==405
            assert (await client.get('/battle-report/auth/unknown')).status_code==404
        await site.close()
    asyncio.run(run())


def test_parallel_sessions_keep_distinct_team_context_and_do_not_change_master_scope(site):
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            a=await team_login(site,client,'20000001');c=await team_login(site,client,'20000002')
            async def read(token,team):
                response=await client.get('/battle-report/api/comparison/local-reports',headers={'Authorization':'Bearer '+token},params=dict(team=team,month='2026-10'))
                assert response.status_code==200,response.text
                assert response.json()['records'][0]['home_team']==team
            await asyncio.gather(*(read(a,'a队') if i%2 else read(c,'c队') for i in range(20)))
            master=await client.get('/api/plug/astrbot_plugin_battle_report/comparison/options',headers={'Authorization':'Bearer test-master'})
            assert master.json()['teams']==['a队','c队'] and master.json()['role']=='master'
        await site.close()
    asyncio.run(run())


def test_https_reverse_proxy_session_cookie_remains_secure(site):
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            code=await site.ui.auth.issue_code('20000001')
            response=await client.post('/battle-report/auth/code-login',headers={'X-Forwarded-Proto':'https'},json={'code':code})
            assert response.status_code==200
            assert 'secure' in response.headers['set-cookie'].lower()
        await site.close()
    asyncio.run(run())


def test_root_sync_preserves_credentials_and_initial_password_is_not_public(site):
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://test') as client:
            root='/api/plug/astrbot_plugin_battle_report/comparison/accounts';master={'Authorization':'Bearer test-master'}
            response=await client.post(root,headers=master,json=dict(username='manual',qq='20000001',password='InitialPass8'))
            assert response.status_code==400
            response=await client.post(root,headers=master,json=dict(action='sync'))
            account=next(a for a in response.json()['accounts'] if a['qq']=='20000001')
            initial=await client.post(root+'/'+account['id'],headers=master,json=dict(action='initial'))
            secret=initial.json()['password']
            assert secret and secret not in (await client.get(root,headers=master)).text
            token=await team_login(site,client)
            for path in ['/battle-report/api/comparison/accounts/'+account['id'],root+'/'+account['id']]:
                response=await client.post(path,headers={'Authorization':'Bearer '+token},json=dict(action='initial'))
                assert response.status_code in (401,403) and secret not in response.text
            assert (await client.post(root+'/'+account['id'],headers=master,json=dict(action='reset',password='ChangedPass9'))).status_code==200
            assert (await client.post(root,headers=master,json=dict(action='sync'))).json()['created']==0
            assert (await client.post(root+'/'+account['id'],headers=master,json=dict(action='initial'))).json()['password'] is None
            assert (await client.post(root+'/'+account['id'],headers=master,json=dict(action='delete'))).status_code==400
            assert await site.ui.auth.login('20000001','ChangedPass9','check')
        await site.close()
    asyncio.run(run())


def test_public_plain_http_and_forged_proxy_header_never_reach_password_verification(site):
    async def run():
        login=site.ui.auth.login=AsyncMock()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app,client=('8.8.8.8',1234)),base_url='http://reports.test') as client:
            for headers in [{},{'X-Forwarded-Proto':'https'}]:
                response=await client.post('/battle-report/auth/login',headers=headers,json={'username':'admin','password':'never-send-over-http'})
                assert response.status_code==403 and 'HTTPS' in response.text
            assert (await client.get('/battle-report/api/comparison/options')).status_code==403
            login.assert_not_awaited()
        await site.close()
    asyncio.run(run())


def test_https_cookie_lasts_week_and_survives_auth_service_restart(site):
    async def run():
        from web_accounts import WebAccounts,SESSION_TTL
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='https://reports.test') as client:
            await site.ui.auth.ensure_accounts(['20000001'])
            initial=await site.ui.auth.credentials('20000001')
            response=await client.post('/battle-report/auth/login',json=dict(username=initial['username'],password=initial['password']))
            assert response.status_code==200
            cookie=response.headers['set-cookie'].lower()
            assert 'max-age=604800' in cookie and 'secure' in cookie and 'httponly' in cookie and 'samesite=strict' in cookie
            old=site.ui.auth;old.close();site.ui.auth=WebAccounts(old.path,site.ui.admin_teams)
            assert (await client.get('/battle-report/auth/session')).json()['data']['qq']=='20000001'
            assert (await client.get('/battle-report/api/comparison/options')).status_code==200
            assert (await client.post('/battle-report/auth/logout')).status_code==200
            assert not site.ui.auth.sessions
        await site.close()
    asyncio.run(run())


def test_trusted_https_proxy_and_localhost_tunnel_transport_are_supported(site):
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app,client=('172.17.0.1',1234)),base_url='http://reports.test') as client:
            code=await site.ui.auth.issue_code('20000001')
            response=await client.post('/battle-report/auth/code-login',headers={'X-Forwarded-Proto':'https'},json=dict(code=code))
            assert response.status_code==200 and 'Secure' in response.headers['set-cookie']
        site.ui.auth.code_issued_at.clear()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app),base_url='http://127.0.0.1') as client:
            response=await client.post('/battle-report/auth/code-login',json=dict(code=await site.ui.auth.issue_code('20000001')))
            assert response.status_code==200
            assert (await client.get('/battle-report/auth/session')).status_code==200
        await site.close()
    asyncio.run(run())


@pytest.mark.parametrize('action',['initial','reset'])
def test_core_password_view_and_reset_are_blocked_over_public_http(site,action):
    async def run():
        site.ui.auth.update=AsyncMock();site.ui.auth.credentials=AsyncMock()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=site.app,client=('8.8.8.8',1234)),base_url='http://reports.test') as client:
            headers={'Authorization':'Bearer test-master'}
            response=await client.get('/api/plug/astrbot_plugin_battle_report/comparison/options',headers=headers)
            assert response.json()['secure_passwords'] is False
            response=await client.post('/api/plug/astrbot_plugin_battle_report/comparison/accounts/'+'0'*32,headers=headers,json=dict(action=action,password='must-use-tls'))
            assert response.status_code==403 and 'HTTPS' in response.text
            site.ui.auth.update.assert_not_awaited();site.ui.auth.credentials.assert_not_awaited()
        await site.close()
    asyncio.run(run())
