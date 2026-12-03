"""The authenticated profile refresh API relays to the running gateway, not this web worker."""
from fastapi.testclient import TestClient


def test_profile_mcp_refresh_requires_auth_and_reports_gateway_refusal(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    from hermes_cli import profiles, web_server
    from gateway import control_socket
    home = profiles.get_profile_dir('demo')
    home.mkdir(parents=True, exist_ok=True)
    (home / 'config.yaml').write_text('{}\n')
    calls = []
    result = {'refreshed': True, 'restarted': ['mail'], 'profile': 'demo'}
    def query(home, verb, *, params, timeout):
        calls.append((verb, params))
        return result
    monkeypatch.setattr(control_socket, 'query_gateway_control', query)
    with TestClient(web_server.app) as client:
        endpoint = '/api/profiles/demo/refresh-mcp'
        assert client.post(endpoint).status_code in (401, 403)
        assert not calls
        client.headers['Authorization'] = f'Bearer {web_server._SESSION_TOKEN}'
        response = client.post(endpoint)
        assert response.status_code == 200, response.text
        assert response.json() == {'ok': True, **result}
        assert calls == [('refresh-profile-mcp', {'name': 'demo'})]
        result = None
        assert client.post(endpoint).status_code == 503
        assert client.post('/api/profiles/missing/refresh-mcp').status_code == 404
