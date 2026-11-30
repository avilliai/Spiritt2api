import asyncio
import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from spiritt2api.api import create_app
from spiritt2api.pool import PoolManager, PoolUnavailable
from spiritt2api.store import Store
from spiritt2api.workspace import WorkspaceClient


def account(store, name='one'):
    a = store.ensure_account(name+'@example.com')
    store.save_secret(a['id'], {'scope':'workspace','workspace_origin':'https://abcdef.spiritt.app',
                               'cookies':[{'name':'__Host-spiritt-function','value':'old.session'}]}, 'authenticated')
    return store.account(a['id'])


def factory(email='one@example.com', refresh=204, me=200, billing=200, malformed=False):
    def handle(request):
        if request.url.path == '/_auth/function/refresh':
            return httpx.Response(refresh, headers={'set-cookie':'__Host-spiritt-function=new.session; Path=/; Secure; HttpOnly'})
        if request.url.path == '/api/v1/me':
            return httpx.Response(me, json={'email':email,'id':'verified'})
        assert request.url.path == '/api/v1/org/billing'
        return httpx.Response(billing, json=[] if malformed else {'balance':24,'paid_balance':16,'daily_free':{'remaining':8,'limit':8}})
    return lambda secret, **kw: WorkspaceClient(secret, transport=httpx.MockTransport(handle), **kw)


@pytest.fixture
def store(tmp_path):
    s=Store(tmp_path)
    yield s
    s.close()


async def test_round_robin_persisted_cursor(store):
    items=[account(store,n) for n in ['a','b','c']]
    pool=PoolManager(store)
    seen=[]
    for _ in range(4):
        async with pool.lease() as a:
            seen.append(a['id'])
    assert seen==[items[i]['id'] for i in [0,1,2,0]]
    async with PoolManager(store).lease() as a:
        assert a['id']==items[1]['id']


async def test_unavailable_exclusions_and_stale_balance(store):
    items=[account(store,str(i)) for i in range(5)]
    store.patch_account(items[0]['id'],enabled=False)
    store.patch_account(items[1]['id'],state='expired')
    store.patch_account(items[2]['id'],cooldown=time.time()+100)
    store.set_health(items[3]['id'],balance_json='{"total":0}',balance_checked=time.time())
    store.save_secret(items[4]['id'],{'scope':'hub'})
    pool=PoolManager(store)
    with pytest.raises(PoolUnavailable):
        async with pool.lease(): pass
    store.set_health(items[3]['id'],balance_checked=time.time()-700)
    async with pool.lease() as a: assert a['id']==items[3]['id']


async def test_same_account_waits_and_mutation_blocks(store):
    a=account(store); pool=PoolManager(store); acquired=asyncio.Event()
    async def second():
        async with pool.lease(): acquired.set()
    async with pool.lease():
        task=asyncio.create_task(second())
        await asyncio.sleep(.03)
        assert not acquired.is_set()
        with pytest.raises(PoolUnavailable):
            async with pool.lease(wait_seconds=.01): pass
    await task
    acquired.clear()
    async with pool.mutation():
        task=asyncio.create_task(second()); await asyncio.sleep(.03)
        assert not acquired.is_set()
    await task
    assert not pool.busy and not pool.importing


async def test_independent_accounts_parallel(store):
    a,b=account(store,'a'),account(store,'b'); pool=PoolManager(store)
    async with pool.lease() as first:
        async with pool.lease() as second:
            assert first['id']!=second['id']


async def test_204_refresh_rotates_persists_and_balance(store):
    a=account(store); pool=PoolManager(store,client_factory=factory())
    r=await pool.maintain(a['id'])
    assert r['http_status']==200 and r['refresh_accepted'] and r['cookie_rotated']
    assert store.secret(a['id'])['cookies'][0]['value']=='new.session'
    h=store.health(a['id'])
    assert h['balance']['total']==24 and h['refresh_count']==1 and h['next_check']>time.time()
    assert store.events()[0]['code']=='cookie_rotated'


async def test_refresh_rejected_but_valid_session_warns(store):
    a=account(store);pool=PoolManager(store,client_factory=factory(refresh=401))
    r=await pool.maintain(a['id'])
    assert r['authenticated'] and not r['refresh_accepted']
    assert store.account(a['id'])['state']=='authenticated'
    assert store.health(a['id'])['last_error']
    assert store.health(a['id'])['next_check'] <= time.time()+61


@pytest.mark.parametrize('me,expected',[(401,'expired'),(403,'blocked')])
async def test_invalid_sessions_excluded(store,me,expected):
    a=account(store);pool=PoolManager(store,client_factory=factory(refresh=401,me=me))
    assert not (await pool.maintain(a['id']))['authenticated']
    assert store.account(a['id'])['state']==expected
    assert not pool.available(store.account(a['id']))


async def test_wrong_identity_never_persisted(store):
    a=account(store);pool=PoolManager(store,client_factory=factory(email='someone@example.com'))
    await pool.maintain(a['id'])
    assert store.secret(a['id'])['cookies'][0]['value']=='old.session'
    assert store.account(a['id'])['state']=='expired'


async def test_malformed_billing_is_502_with_valid_session(store):
    a=account(store);pool=PoolManager(store,client_factory=factory(malformed=True))
    r=await pool.maintain(a['id'])
    assert r['http_status']==502 and r['authenticated']
    assert store.events()[0]['status']==502


async def test_worker_skips_busy_and_stops(store):
    a=account(store);pool=PoolManager(store,client_factory=factory())
    async with pool.lease():
        assert (await pool.run_due())[0]['skipped']=='busy'
    pool.start()
    for _ in range(100):
        if store.health(a['id'])['refresh_count']:break
        await asyncio.sleep(.01)
    await pool.stop()
    assert pool.task.done() and store.health(a['id'])['refresh_count']==1


async def test_network_error_retries(store):
    def handle(request):raise httpx.ConnectError('secret must never escape', request=request)
    a=account(store);pool=PoolManager(store,client_factory=lambda s,**kw:WorkspaceClient(s,transport=httpx.MockTransport(handle),**kw))
    r=await pool.maintain(a['id'])
    assert r['http_status']==502 and 'secret' not in json.dumps(r)
    assert store.health(a['id'])['next_check']>time.time()
    assert store.account(a['id'])['state']=='authenticated'


def test_dashboard_auth_cookie_csrf_and_redaction(tmp_path):
    app=create_app(tmp_path,background=False)
    s=app.state.store
    a=account(s)
    with TestClient(app) as c:
        assert c.get('/dashboard').status_code==200
        assert c.get('/static/app.js').status_code==200
        assert c.get('/admin/accounts',headers={'Authorization':'Bearer '+s.api_key}).status_code==401
        assert c.post('/admin/login',json={'key':s.admin_key}).status_code==403
        headers={'X-Spiritt-Admin':'1'}
        r=c.post('/admin/login',json={'key':s.admin_key},headers=headers)
        assert r.status_code==200 and 'HttpOnly' in r.headers['set-cookie'] and 'SameSite=strict' in r.headers['set-cookie']
        r=c.get('/admin/state');assert r.status_code==200
        assert 'old.session' not in r.text and s.api_key not in r.text and s.admin_key not in r.text
        assert c.patch('/admin/accounts/'+a['id'],json={'enabled':False},headers={**headers,'Origin':'https://evil.example'}).status_code==403
        assert c.patch('/admin/accounts/'+a['id'],json={'enabled':False},headers=headers).status_code==200
        assert not s.account(a['id'])['enabled']
        assert c.post('/admin/accounts',json={'cookie':'sensitive-value'},headers=headers).status_code==422
        assert 'sensitive-value' not in c.post('/admin/accounts',json={'cookie':'sensitive-value'},headers=headers).text
        assert c.post('/admin/api-key',headers=headers).json()['api_key']==s.api_key
        token=c.cookies.get('spiritt_admin_http')
        assert c.post('/admin/logout',headers=headers).status_code==200
        c.cookies.set('spiritt_admin_http',token,path='/admin')
        assert c.get('/admin/state').status_code==401


def test_direct_paste_import_update_settings_delete(tmp_path,monkeypatch):
    app=create_app(tmp_path,background=False,client_factory=factory())
    s=app.state.store
    async def fake_import(store,text,origin,provider=None,expected_account_id=None):
        assert text=='sensitive-cookie' and origin=='https://abcdef.spiritt.app'
        a=account(store)
        return {'account_id':a['id']}
    monkeypatch.setattr('spiritt2api.dashboard.import_workspace_cookie',fake_import)
    with TestClient(app) as c:
        c.headers['Authorization']='Bearer '+s.admin_key
        body={'origin':'https://abcdef.spiritt.app','cookie':'sensitive-cookie','label':'主账号'}
        r=c.post('/admin/accounts',json=body)
        assert r.status_code==200 and 'sensitive-cookie' not in r.text
        a=r.json()['account'];assert a['label']=='主账号' and a['balance']['total']==24
        body['label']='更新';assert c.put('/admin/accounts/'+a['id']+'/session',json=body).status_code==200
        assert c.post('/admin/accounts/'+a['id']+'/balance').json()['balance']['total']==24
        assert c.put('/admin/settings',json={'enabled':False,'interval':60}).status_code==200
        assert c.put('/admin/settings',json={'enabled':True,'interval':1}).status_code==422
        assert c.delete('/admin/accounts/'+a['id']).status_code==200
        assert s.accounts()==[]


def test_login_rate_limited(tmp_path):
    app=create_app(tmp_path,background=False)
    with TestClient(app) as c:
        for i in range(10):
            assert c.post('/admin/login',json={'key':'wrong'},headers={'X-Spiritt-Admin':'1'}).status_code==401
        assert c.post('/admin/login',json={'key':'wrong'},headers={'X-Spiritt-Admin':'1'}).status_code==429


@pytest.mark.parametrize('scheme,cookie_name,other_name', [
    ('http', 'spiritt_admin_http', '__Secure-spiritt_admin'),
    ('https', '__Secure-spiritt_admin', 'spiritt_admin_http'),
])
def test_admin_session_scheme_isolation_and_logout(tmp_path, scheme, cookie_name, other_name):
    app = create_app(tmp_path, background=False)
    headers = {'X-Spiritt-Admin': '1'}
    with TestClient(app, base_url=scheme+'://dashboard.test') as client:
        client.cookies.set('spiritt_admin', 'legacy-https-session', path='/admin')
        assert client.post('/admin/login', json={'key':'wrong'}, headers=headers).status_code == 401
        response = client.post('/admin/login', json={'key':app.state.store.admin_key}, headers=headers)
        assert response.status_code == 200
        assert response.headers['set-cookie'].startswith(cookie_name+'=')
        assert ('; Secure' in response.headers['set-cookie']) == (scheme == 'https')
        assert client.get('/admin/state').status_code == 200
        token = client.cookies.get(cookie_name)
        client.cookies.clear()
        client.cookies.set(other_name, token, path='/admin')
        assert client.get('/admin/state').status_code == 401
        client.cookies.clear()
        client.cookies.set(cookie_name, token, path='/admin')
        response = client.post('/admin/logout', headers=headers)
        assert response.status_code == 200
        assert 'Max-Age=0' in response.headers['set-cookie']
        assert ('; Secure' in response.headers['set-cookie']) == (scheme == 'https')
        assert client.get('/admin/state').status_code == 401
        # Even replaying the signed-out token must not revive the session.
        client.cookies.set(cookie_name, token, path='/admin')
        assert client.get('/admin/state').status_code == 401

async def test_balance_only_does_not_erase_refresh_warning(store):
    a=account(store);pool=PoolManager(store,client_factory=factory(refresh=401))
    await pool.maintain(a['id'])
    previous=store.health(a['id'])
    await pool.maintain(a['id'],refresh=False)
    h=store.health(a['id'])
    assert h['last_error']==previous['last_error'] and h['error_count']==previous['error_count']
    assert h['next_check']<=previous['next_check']+.1


def test_unicode_bad_admin_key_is_401(tmp_path):
    app=create_app(tmp_path,background=False)
    with TestClient(app) as c:
        assert c.post('/admin/login',json={'key':'错误密钥'},headers={'X-Spiritt-Admin':'1'}).status_code==401


async def test_mutation_waits_for_existing_leases(store):
    account(store);pool=PoolManager(store);mutated=asyncio.Event()
    async def change():
        async with pool.mutation():mutated.set()
    async with pool.lease():
        task=asyncio.create_task(change())
        await asyncio.sleep(.02)
        assert not mutated.is_set()
    await task
    assert mutated.is_set()
