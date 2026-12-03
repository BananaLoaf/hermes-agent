"""Refresh changed MCP connection inputs without restarting a served profile."""

from pathlib import Path


def refresh_mcp_verb(runner):
    """Runs on the control socket executor, with freshly loaded profile secrets."""
    def refresh(params=None):
        from hermes_constants import get_process_hermes_home
        from gateway.run import _profile_runtime_scope
        from tools import mcp_tool_config, mcp_tool_discovery

        name = (params or {}).get('name')
        homes = getattr(runner, '_served_profile_homes', None) or {}
        home = homes.get(name) if isinstance(name, str) else None
        primary = getattr(runner, '_primary_profile_name', None) or 'default'
        if home is None and name == primary:
            home = get_process_hermes_home()
        if home is None:
            return {'refreshed': False, 'error': 'profile is not served by this gateway'}
        with _profile_runtime_scope(Path(home)):
            names = set(mcp_tool_config._load_mcp_config())
            restarted = mcp_tool_discovery.restart_mcp_servers_with_new_inputs(names)
            reconciled = mcp_tool_discovery.reconcile_mcp_servers_with_config()
        return {'refreshed': True, 'profile': name, 'restarted': restarted,
                'reconciled': reconciled}

    return refresh
