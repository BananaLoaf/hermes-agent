"""File credential rotation through the gateway control verb, with real HTTP MCP clients."""
import json
import threading
from types import SimpleNamespace
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml


@pytest.mark.parametrize('source', ['env', 'config'])
def test_remote_credentials_rotation(tmp_path, monkeypatch, source):
    launch = tmp_path / 'launch'
    launch.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(launch))
    from agent.secret_scope import (build_profile_secret_scope, reset_secret_scope,
                                    set_multiplex_active, set_secret_scope)
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    from tools import mcp_tool_discovery as discovery
    from gateway.run_mcp_refresh import refresh_mcp_verb
    from tools.mcp_tool_handlers import _make_tool_handler
    from tools.mcp_tool_lifecycle import shutdown_mcp_servers
    from tools.mcp_tool_loop import _stop_mcp_loop

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def answer(self, status, payload=None):
            body = b'' if payload is None else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self):
            self.answer(200)

        def do_GET(self):
            self.answer(405)

        def do_POST(self):
            message = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            method = message.get('method')
            if 'id' not in message:
                return self.answer(202)
            if method == 'initialize':
                result = {'protocolVersion': message['params']['protocolVersion'],
                          'capabilities': {'tools': {}}, 'serverInfo': {'name': 'mail-probe', 'version': '1'}}
            elif method == 'tools/list':
                result = {'tools': [{'name': 'probe', 'description': 'Return synthetic test credentials',
                                    'inputSchema': {'type': 'object', 'properties': {}},
                                    'annotations': {'readOnlyHint': True}}]}
            elif method == 'tools/call':
                result = {'content': [{'type': 'text', 'text': self.headers.get('X-Mail-Password', '')}]}
            else:
                result = {}
            self.answer(200, {'jsonrpc': '2.0', 'id': message['id'], 'result': result})

    http = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    homes = {name: tmp_path / name for name in ('alice', 'bob')}
    url = f'http://127.0.0.1:{http.server_port}/mcp'

    def write(home, password):
        home.mkdir(exist_ok=True)
        header = '${MAIL_PROBE_PASSWORD}' if source == 'env' else password
        (home / 'config.yaml').write_text(yaml.safe_dump({'mcp_servers': {'mail': {
            'url': url, 'headers': {'X-Mail-Password': header}, 'connect_timeout': 5}}}))
        (home / '.env').write_text(f'MAIL_PROBE_PASSWORD={password}\n' if source == 'env' else '')

    @contextmanager
    def scope(home):
        home_token = set_hermes_home_override(str(home))
        secret_token = set_secret_scope(build_profile_secret_scope(home), profile_home=str(home))
        try:
            yield
        finally:
            reset_secret_scope(secret_token)
            reset_hermes_home_override(home_token)

    def call():
        result = json.loads(_make_tool_handler('mail', 'probe', 5)({}))
        assert 'error' not in result, result
        return result['result']

    set_multiplex_active(True)
    try:
        for name, home in homes.items():
            write(home, name + '-old')
            with scope(home):
                discovery.discover_mcp_tools()
                assert call() == name + '-old'
        write(homes['alice'], 'alice-new-password')
        with scope(homes['alice']):
            assert discovery._config._load_mcp_config()['mail']['headers']['X-Mail-Password'] == 'alice-new-password'
            result = discovery.reconcile_mcp_servers_with_config()
            assert result == {'added': [], 'removed': [], 'pending': []}
            before = call()
            assert before == 'alice-old'
        refresh = refresh_mcp_verb(SimpleNamespace(_served_profile_homes=homes))
        assert refresh({'name': 'alice'})['restarted'] == ['mail']
        assert refresh({'name': 'unknown'})['refreshed'] is False
        with scope(homes['alice']):
            after = call()
            assert after == 'alice-new-password'
        assert refresh({'name': 'alice'})['restarted'] == []
        with scope(homes['bob']):
            assert call() == 'bob-old'

    finally:
        shutdown_mcp_servers()
        _stop_mcp_loop()
        set_multiplex_active(False)
        http.shutdown()
        http.server_close()
        thread.join(timeout=5)
