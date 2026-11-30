import asyncio
import importlib.util
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from spiritt2api.api import create_app
from spiritt2api.workspace import workspace_origin, WorkspaceClient, COOKIE_NAME

HOST='example1234.spiritt.app'
ORIGIN='https://'+HOST


@pytest.mark.parametrize('value',[
    ORIGIN, ORIGIN+'/', ORIGIN+'//', ORIGIN+'/////',
    '  '+ORIGIN+'///  ', HOST, HOST+'///', '//'+HOST+'//',
    'http://'+HOST+'//', 'HTTPS://EXAMPLE1234.SPIRITT.APP///',
    '`'+ORIGIN+'///`', '"'+ORIGIN+'/"', ORIGIN+':443///',
])
def test_pasted_origin_is_canonical(value):
    assert workspace_origin(value)==ORIGIN


@pytest.mark.parametrize('value',[
    ORIGIN+'//xxxx', ORIGIN+'/api/v1/me', ORIGIN+'/?token=secret', ORIGIN+'/#fragment',
    ORIGIN+'.evil.test///', 'https://evil.test/'+HOST, 'https://user:pass@'+HOST+'/',
    'https://'+HOST+':8443/', 'https://'+HOST+'\\evil', 'ftp://'+HOST,
    'javascript:alert(1)', 'https://947808 c5cf.spiritt.app/', ORIGIN+'/%2f/', 'https://@'+HOST, '\x00'+ORIGIN,
])
def test_correction_does_not_erase_unsafe_or_ambiguous_input(value):
    with pytest.raises(ValueError):workspace_origin(value)


@pytest.mark.parametrize('value',[ORIGIN+'//', HOST+'////', 'http://'+HOST+'///'])
def test_final_request_has_exactly_one_separator(value):
    seen=[]
    async def run():
        def handler(request):
            seen.append(str(request.url));return httpx.Response(200,json={})
        secret={'workspace_origin':value,'cookies':[{'name':COOKIE_NAME,'value':'fixture.session'}]}
        async with WorkspaceClient(secret,transport=httpx.MockTransport(handler)) as client:
            await client.request('GET','/api/v1/me')
            await client.request('POST','/_auth/function/refresh')
    asyncio.run(run())
    assert seen==[ORIGIN+'/api/v1/me',ORIGIN+'/_auth/function/refresh']


def test_dashboard_preview_is_protected_and_same_normalizer(tmp_path):
    app=create_app(tmp_path,background=False)
    with TestClient(app) as client:
        body={'origin':'  '+HOST+'////  '}
        assert client.post('/admin/normalize-origin',json=body).status_code in {401,403}
        client.headers['Authorization']='Bearer '+app.state.store.admin_key
        result=client.post('/admin/normalize-origin',json=body)
        assert result.status_code==200
        assert result.json()['origin']==ORIGIN and result.json()['corrected']
        assert client.post('/admin/normalize-origin',json={'origin':ORIGIN+'//xxxx'}).status_code==400
