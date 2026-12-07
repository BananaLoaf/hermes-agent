"""Profile Docker ownership, mount validation and persistent reuse through the native backend."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import threading
from unittest.mock import create_autospec

import pytest

from hermes_constants import set_hermes_home_override, reset_hermes_home_override
from tools.terminal_scope import install_and_reset_profile_terminal_scope
from tools.environments import docker as docker_env
from tools.environments.docker_profile import profile_scope
from tools.environments.docker_profile_mounts import normalize_mounts, hidden_paths

@pytest.fixture
def profiles(tmp_path, monkeypatch):
    root = tmp_path / 'deployment'
    root.mkdir()
    monkeypatch.setenv('HERMES_HOME', str(root))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    homes = []
    for name in ('alice', 'bob'):
        home = root / 'profiles' / name
        home.mkdir(parents=True)
        (home / 'config.yaml').write_text(json.dumps({'terminal': {
            'backend': 'docker', 'isolation_scope': 'profile', 'docker_container_name': f'client-one-{name}-terminal',
            'docker_deployment_id': 'client-one',
            'cwd': '/workspace', 'container_persistent': True,
        }}))
        homes.append(home)
    return homes


@contextmanager
def selected(home):
    token = set_hermes_home_override(home)
    try:
        with install_and_reset_profile_terminal_scope(home):
            yield profile_scope()
    finally:
        reset_hermes_home_override(token)


class Daemon:
    def __init__(self):
        self.containers = {}
        self.networks = set()
        self.policies = {}
        self.security_options = ['name=apparmor']
        self.calls = []
        self.lock = threading.RLock()
        self.serial = 0

    def __call__(self, args, **kwargs):
        with self.lock:
            self.calls.append(args)
            verb = args[1]
            out, err, code = '', '', 0
            if verb == 'info':
                out = json.dumps(self.security_options)
            elif verb == 'run' and '--cap-add=MAC_ADMIN' in args:
                policy = kwargs['input']
                name = policy.split('profile ', 1)[1].split(' ', 1)[0]
                self.policies[name] = policy
            elif verb == 'network':
                name = args[-1]
                if args[2] == 'inspect' and name not in self.networks:
                    code, err = 1, 'network not found'
                elif args[2] == 'create':
                    self.networks.add(name)
                    out = name
            elif verb == 'inspect' and '--format' in args:
                value = next((v for v in self.containers.values() if args[-1] == v['Id']), None)
                template = args[args.index('--format') + 1]
                if value and '.AppArmorProfile' in template:
                    out = value.get('AppArmorProfile', 'docker-default')
                elif value and 'FinishedAt' in template:
                    out = '2000-01-01T00:00:00Z'
                elif value and 'hermes-terminal-scope' in template:
                    out = value['Config']['Labels'].get('hermes-terminal-scope', '')
                elif value and '.HostConfig' in template:
                    out = json.dumps(value['HostConfig'])
            elif verb == 'ps':
                out = '\n'.join(v['Id'] for v in self.containers.values() if not v['State']['Running'])
            elif verb == 'inspect' and '--format' not in args:
                value = self.containers.get(args[2])
                if value:
                    out = json.dumps([value])
                else:
                    code, err = 1, 'Error: No such object: ' + args[2]
            elif verb == 'create' or verb == 'run' and '-d' in args:
                name = args[args.index('--name') + 1]
                assert name not in self.containers, 'duplicate profile container creation'
                self.serial += 1
                labels = {args[i + 1].split('=', 1)[0]: args[i + 1].split('=', 1)[1]
                          for i, value in enumerate(args) if value == '--label'}
                caps = [args[i + 1] for i, arg in enumerate(args) if arg == '--cap-add']
                value = dict(Id=f'container-{self.serial}', Config=dict(Labels=labels), State=dict(Running=verb == 'run'),
                             HostConfig=dict(NetworkMode='terminal-network', Privileged=False, CapAdd=caps),
                             AppArmorProfile=next((arg.split('apparmor=', 1)[1] for arg in args if arg.startswith('--security-opt=apparmor=')), 'docker-default'))
                self.containers[name] = value
                out = value['Id']
            elif verb in ('start', 'stop', 'rm'):
                identity = args[-1]
                for name, value in list(self.containers.items()):
                    if identity in (name, value['Id']):
                        if verb == 'rm':
                            del self.containers[name]
                        else:
                            value['State']['Running'] = verb == 'start'
            result = subprocess.CompletedProcess(args, code, out, err)
            if code and kwargs.get('check'):
                raise subprocess.CalledProcessError(code, args, out, err)
            return result


@pytest.fixture
def daemon(monkeypatch):
    daemon = Daemon()
    from tools.environments import remote_common
    capture = create_autospec(remote_common.run_capture, side_effect=daemon)
    monkeypatch.setattr(remote_common, 'run_capture', capture)
    monkeypatch.setattr(docker_env, 'run_capture', capture)
    monkeypatch.setattr(docker_env, '_ensure_docker_available', lambda: None)
    monkeypatch.setattr(docker_env, '_image_uses_init_entrypoint', lambda *args: False)
    monkeypatch.setattr(docker_env, 'find_docker', lambda: 'docker')
    for name in ('strip_sandbox_privileges', 'reclaim_sandbox_files'):
        monkeypatch.setattr(docker_env, name, lambda *args: None)
    monkeypatch.setattr(docker_env.DockerEnvironment, 'init_session', lambda self: None)
    monkeypatch.setattr(docker_env.DockerEnvironment, '_image_available_locally', lambda self: True)
    monkeypatch.setattr(docker_env.subprocess, 'run', daemon)
    yield daemon
    assert docker_env.DockerEnvironment.wait_for_all_teardowns(timeout=5)


def environment(home, image='image-one', memory=0, extra_args=None, network_name=None):
    with selected(home) as scope:
        return docker_env.DockerEnvironment(image=image, cwd='/workspace', cpu=0, memory=memory, disk=0,
            task_id='same-session-id', profile_scope=scope, persistent_filesystem=True, extra_args=extra_args, network_name=network_name)


def test_profile_reuse_restart_configuration_and_foreign_ownership(profiles, daemon):
    alice, bob = profiles
    first, other = environment(alice), environment(bob)
    assert first._container_id != other._container_id
    assert environment(alice)._container_id == first._container_id
    replacement = environment(alice, image='image-two')
    assert replacement._container_id != first._container_id
    assert environment(bob)._container_id == other._container_id
    assert len(daemon.containers) == 2
    labels = replacement._labels
    assert replacement._profile_scope['name'] == 'client-one-alice-terminal'
    assert labels['hermes-profile'] == 'alice'
    assert labels['hermes-terminal-scope'] == 'profile'
    assert labels['hermes-terminal-deployment'] == 'client-one'
    scope_name = replacement._profile_scope['name']
    daemon.containers[scope_name]['State']['Running'] = False
    assert environment(alice, image='image-two')._container_id == replacement._container_id
    daemon.containers[scope_name]['Config']['Labels']['hermes-terminal-owner'] = 'foreign'
    with pytest.raises(RuntimeError, match='another owner'):
        environment(alice)
    assert scope_name in daemon.containers


def test_same_container_name_cannot_cross_deployments(profiles, daemon):
    profile = profiles[0]
    first = environment(profile)
    config_path = profile / 'config.yaml'
    config = json.loads(config_path.read_text())
    config['terminal']['docker_deployment_id'] = 'client-two'
    config_path.write_text(json.dumps(config))

    with pytest.raises(RuntimeError, match='another owner'):
        environment(profile, image='image-two')

    assert daemon.containers[first._profile_scope['name']]['Id'] == first._container_id
    assert not any(call[1] == 'rm' for call in daemon.calls)


def test_profile_restart_reports_docker_error(profiles, daemon, monkeypatch):
    from tools.environments import remote_common

    first = environment(profiles[0])
    name = first._profile_scope['name']
    daemon.containers[name]['State']['Running'] = False

    def failed_start(args, **kwargs):
        if args[1] == 'start':
            return subprocess.CompletedProcess(args, 1, '', 'network namespace is unavailable\n')
        return daemon(args, **kwargs)

    monkeypatch.setattr(remote_common, 'run_capture', failed_start)
    with pytest.raises(RuntimeError, match=f'{name}: network namespace is unavailable'):
        environment(profiles[0])
    assert daemon.containers[name]['Id'] == first._container_id


@pytest.mark.parametrize('entrypoint', [None, 'exec sleep 3600'])
def test_profile_firewall_is_required_before_session_init(profiles, daemon, monkeypatch, entrypoint):
    from tools import terminal_tool
    from tools.environments import docker_profile_firewall, remote_common
    from tools.terminal_tool_backends import _create_environment

    home = profiles[0]
    path = home / 'config.yaml'
    config = json.loads(path.read_text())
    config['terminal'].update(
        docker_firewall_image='test/nft', docker_denied_cidrs=['192.168.0.0/16'],
        docker_firewall_exceptions=[
            {'address': '192.168.1.1', 'protocol': protocol, 'port': 53}
            for protocol in ('tcp', 'udp')
        ],
    )
    if entrypoint is not None:
        config['terminal']['docker_entrypoint'] = entrypoint
    path.write_text(json.dumps(config))
    monkeypatch.setattr(docker_profile_firewall, 'run_capture', daemon)
    events = []
    firewall_ok = False

    def run(args, **kwargs):
        if 'test/nft' in args:
            assert '--cap-add=NET_ADMIN' in args
            assert args[args.index('--network') + 1].startswith('container:')
            lines = kwargs['input'].splitlines()
            deny = lines.index('        ip daddr { 192.168.0.0/16 } drop')
            for protocol in ('tcp', 'udp'):
                assert lines.index(f'        ip daddr 192.168.1.1 {protocol} dport 53 accept') < deny
            events.append('firewall')
            return subprocess.CompletedProcess(args, 0 if firewall_ok else 1, '', 'nft failed')
        return daemon(args, **kwargs)

    def capture(args, **kwargs):
        if args[1] == 'exec' and '--user=0:0' in args:
            events.append('release')
        return daemon(args, **kwargs)

    def create():
        with selected(home):
            resolved = terminal_tool._get_env_config()
            assert resolved['docker_entrypoint'] == (entrypoint or 'sleep infinity')
            return _create_environment('docker', image='image-one', cwd='/workspace', timeout=60,
                                       container_config=resolved)

    monkeypatch.setattr(remote_common, 'run_capture', capture)
    monkeypatch.setattr(docker_profile_firewall.subprocess, 'run', run)
    monkeypatch.setattr(docker_env.DockerEnvironment, 'init_session', lambda _: events.append('init'))
    with pytest.raises(RuntimeError, match='nft failed'):
        create()
    assert events == ['firewall']
    launch = next(call for call in daemon.calls if '-d' in call)
    if entrypoint:
        assert '--entrypoint=/bin/sh' in launch
        assert launch[-1] == entrypoint
    else:
        assert launch[-4:] == ['--entrypoint=/bin/sleep', '--no-healthcheck', 'image-one', 'infinity']
    assert 'NET_ADMIN' not in str(launch)

    firewall_ok = True
    live = create()
    activated = ['firewall', 'release', 'init'] if entrypoint else ['firewall', 'init']
    assert events == ['firewall', *activated]

    daemon.containers[live._profile_scope['name']]['State']['Running'] = False
    assert create()._container_id == live._container_id
    assert any(call[1] == 'start' for call in daemon.calls)
    assert events == ['firewall', *activated, *activated]


def test_simultaneous_first_use_creates_only_one_container(profiles, daemon):
    barrier = threading.Barrier(4)
    def create(_):
        barrier.wait(timeout=5)
        return environment(profiles[0])._container_id
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(create, range(4)))
    assert len(set(ids)) == 1
    assert len(daemon.containers) == 1


def test_sessions_subagents_and_profile_mounts_use_separate_keys(profiles):
    from tools import terminal_tool as terminal
    before = dict(terminal._task_env_overrides)
    try:
        keys = []
        for home in profiles:
            with selected(home):
                first = terminal._resolve_container_task_id('session-one')
                terminal.register_task_env_overrides('session-two', {'cwd': '/other', 'cwd_source': 'session'})
                assert terminal._resolve_container_task_id('session-two') == first
                terminal.register_container_alias('child', 'session-one')
                assert terminal._resolve_container_task_id('child') == first
                terminal.register_task_env_overrides('benchmark', {'docker_image': 'another-image'})
                with pytest.raises(ValueError, match='per-task'):
                    terminal._resolve_container_task_id('benchmark')
                keys.append(first)
        assert keys[0] != keys[1]
    finally:
        terminal._task_env_overrides.clear()
        terminal._task_env_overrides.update(before)


def test_mount_placeholders_and_explicit_sources(profiles):
    with selected(profiles[0]) as scope:
        own = dict(source='/host/client-one/profiles/{profile}/workspace', target='/workspace', read_only=False)
        assert normalize_mounts([own], scope)[0]['source'] == '/host/client-one/profiles/alice/workspace'
        for invalid in [own | {'source': '/host/{unknown}'}, own | {'target': '/workspace/../secret'}]:
            with pytest.raises(ValueError):
                normalize_mounts([invalid], scope)
        with pytest.raises(ValueError, match='unique'):
            normalize_mounts([own, own], scope)


def test_hidden_masks_are_ordered_and_cannot_have_unmasked_mount_aliases(profiles):
    with selected(profiles[0]) as scope:
        parent = dict(source='/host/profiles/alice', target='/profile')
        scope |= {'hidden_files': ['/profile/config.yaml']}
        mounts = normalize_mounts([parent], scope)
        assert len(mounts) == 1 and not mounts[0]['hidden']
        assert hidden_paths(scope) == ['/profile/config.yaml']
        with pytest.raises(ValueError, match='explicit directory mount'):
            normalize_mounts([], scope)
        with pytest.raises(ValueError, match='second mount'):
            normalize_mounts([parent, parent | {'target': '/alternate'}], scope)
        with pytest.raises(ValueError, match='Invalid structured'):
            normalize_mounts([parent | {'hidden': True}], scope)


def test_runtime_mask_paths_are_profile_scoped(profiles):
    for index, home in enumerate(profiles):
        config = json.loads((home / 'config.yaml').read_text())
        config['terminal']['docker_hidden_files'] = [f'/profile/secret-{index}']
        (home / 'config.yaml').write_text(json.dumps(config))
        with selected(home) as scope:
            parent = dict(source=f'/host/profiles/{home.name}', target='/profile', read_only=True)
            mounts = normalize_mounts([parent], scope)
            assert len(mounts) == 1
            assert hidden_paths(scope) == [f'/profile/secret-{index}']
            for entry in ({'target': '/data'},
                          {'target': '/data', 'source': ''}, {'target': '/data', 'source': None}):
                with pytest.raises(ValueError, match='explicit source'):
                    normalize_mounts([entry], scope | {'hidden_files': []})


def test_live_mount_change_evicts_only_own_native_environment(profiles, monkeypatch):
    from tools import terminal_tool as terminal
    from tools.registry import registry
    from tools import file_tools
    from tools.terminal_tool_backends import _ENV_BUILDERS
    from tools.environments.local import LocalEnvironment
    from tools.terminal_tool_lifecycle import cleanup_all_environments
    monkeypatch.setattr(terminal, '_terminal_config_bridge_attempted', True)
    class TestEnvironment(LocalEnvironment):
        def wait_for_cleanup(self):
            return True
    monkeypatch.setitem(_ENV_BUILDERS, 'docker', lambda **kw: TestEnvironment(cwd=kw['cwd'], timeout=kw['timeout']))
    monkeypatch.setattr(terminal, '_maybe_reap_docker_orphans', lambda config: None)
    monkeypatch.setattr(terminal, '_start_cleanup_thread', lambda: None)
    for home in profiles:
        workspace = home / 'workspace'
        workspace.mkdir()
        cfg = json.loads((home / 'config.yaml').read_text())
        cfg['terminal'].update(cwd=str(workspace), docker_volumes=[])
        (home / 'config.yaml').write_text(json.dumps(cfg))
    try:
        environments = []
        for home in profiles:
            with selected(home):
                result = json.loads(registry.dispatch('write_file', {'path': 'note.txt', 'content': home.name}, task_id='same-id'))
                assert 'error' not in result
                environments.append(terminal._active_environments[terminal._resolve_container_task_id('same-id')])
        cfg = json.loads((profiles[0] / 'config.yaml').read_text())
        cfg['terminal']['docker_volumes'] = [{'source': '/host/profiles/alice/workspace', 'target': '/new-workspace'}]
        (profiles[0] / 'config.yaml').write_text(json.dumps(cfg))
        with selected(profiles[0]):
            result = json.loads(registry.dispatch('read_file', {'path': 'note.txt'}, task_id='same-id'))
            assert 'alice' in str(result)
            current = terminal._active_environments[terminal._resolve_container_task_id('same-id')]
            assert current is not environments[0]
        with selected(profiles[1]):
            current = terminal._active_environments[terminal._resolve_container_task_id('same-id')]
            assert current is environments[1]
            assert 'bob' in json.loads(registry.dispatch('read_file', {'path': 'note.txt'}, task_id='same-id'))['content']
    finally:
        cleanup_all_environments()
        file_tools.clear_file_ops_cache()


def test_structured_mounts_keep_command_guard_host_access_checks():
    from tools.terminal_tool import _docker_has_host_access
    assert _docker_has_host_access({'env_type': 'docker', 'docker_volumes': [
        {'source': '/host/workspace', 'target': '/workspace', 'read_only': False}]})


def test_prompt_probe_and_idle_reaping_keep_the_profile_container(profiles, daemon):
    from tools import terminal_tool
    from tools.terminal_tool_backends import _create_environment
    from tools.terminal_tool_lifecycle import _cleanup_inactive_envs
    first = environment(profiles[0])
    identity = first._container_id
    with selected(profiles[0]) as scope:
        probe = _create_environment(env_type='docker', image='image-one', cwd='/workspace', timeout=30,
            container_config={'docker_profile_scope': scope, 'container_cpu': 0, 'container_memory': 0,
                              'container_disk': 0, 'container_persistent': True},
            task_id='prompt-backend-probe', probe_only=True)
        assert probe._container_id == identity
        probe.cleanup(force_remove=True)
        assert probe.wait_for_cleanup(timeout=5)
    assert len(daemon.containers) == 1
    terminal_tool._active_environments[first._task_id] = first
    terminal_tool._last_activity[first._task_id] = 0
    _cleanup_inactive_envs()
    assert first._task_id not in terminal_tool._active_environments
    assert next(iter(daemon.containers.values()))['State']['Running']
    assert not any(call[1] == 'stop' for call in daemon.calls)
    daemon(['docker', 'stop', identity])
    assert docker_env.reap_orphan_containers(max_age_seconds=0, docker_exe='docker') == 0
    assert environment(profiles[0])._container_id == identity


@pytest.mark.parametrize('explicit_home', [False, True])
def test_profile_uses_configured_mounts_only(profiles, daemon, explicit_home):
    home = '/opt/data/profiles/alice'
    workspace = f'{home}/workspace'
    with selected(profiles[0]) as scope:
        env = docker_env.DockerEnvironment(
            image='image-one', cwd=workspace, profile_scope=scope, persistent_filesystem=True,
            env={'HOME': home} if explicit_home else None,
            volumes=[dict(source='/host/profiles/alice/workspace', target=workspace)],
            extra_args=['--network=container:client-one-vpn'],
        )
    actual = next(args for args in daemon.calls if args[1] == 'run' and '-d' in args)
    if explicit_home:
        assert 'HOME' in actual
    assert env._home_dir is None
    assert not any('target=/root' in arg for arg in actual)
    assert env._workspace_dir is None
    assert f'type=bind,source=/host/profiles/alice/workspace,target={workspace}' in actual
    assert not any('target=/workspace' in arg for arg in actual)
    assert '--read-only' not in actual
    assert '--network=container:client-one-vpn' in actual
    assert '--network=none' not in actual


def test_profile_uses_only_configured_binds_and_masks(profiles, daemon, monkeypatch):
    from tools import credential_files

    profile = profiles[0]
    target = str(profile)
    mounts = [dict(source='/host/alice', target=target, read_only=True)]

    def unexpected_mounts():
        pytest.fail('Profile Docker uses explicit mounts')

    monkeypatch.setattr(docker_env, '_readonly_skill_mount_args', unexpected_mounts)
    with selected(profile) as scope:
        scope.update(hidden_files=[f'{target}/auth.json'])
        docker_env.DockerEnvironment(image='image-one', cwd=target, profile_scope=scope,
                                     persistent_filesystem=True, volumes=mounts)
        attachment = str(profile / 'attachments' / 'one.pdf')
        assert credential_files.to_agent_visible_cache_path(attachment) == attachment
        assert credential_files.from_agent_visible_cache_path(attachment) == attachment

    creates = [args for args in daemon.calls if args[1] == 'run' and '-d' in args and '--mount' in args]
    assert len(creates) == 1 and '-d' in creates[0]
    assert f'type=bind,source=/host/alice,target={target},readonly' in creates[0]
    assert not any('/admin/filler' in arg for arg in creates[0])
    name, policy = next(iter(daemon.policies.items()))
    assert f'--security-opt=apparmor={name}' in creates[0]
    assert f'deny \"{target}/auth.json\" mrwklx,' in policy
    loader = next(args for args in daemon.calls if '--cap-add=MAC_ADMIN' in args)
    assert daemon.calls.index(loader) < daemon.calls.index(creates[0])
    assert '--network=none' in loader and '--cap-add=SYS_CHROOT' in loader
    assert '--cap-add=MAC_ADMIN' not in creates[0] and '--cap-add=SYS_CHROOT' not in creates[0]


def test_resource_setting_change_replaces_only_its_profile(profiles, daemon, monkeypatch):
    monkeypatch.setattr(docker_env, '_cgroup_limits_available', lambda image: False)
    alice, bob = environment(profiles[0]), environment(profiles[1])
    changed = environment(profiles[0], memory=1024)
    assert changed._container_id != alice._container_id
    assert environment(profiles[1])._container_id == bob._container_id


@pytest.mark.parametrize('auto_remove', [False, True])
def test_auto_remove_config_controls_profile_container_stop_and_reuse(profiles, daemon, auto_remove):
    from tools import terminal_tool
    from tools.terminal_tool_backends import _create_environment

    home = profiles[0]
    path = home / 'config.yaml'
    config = json.loads(path.read_text())
    config['terminal']['docker_auto_remove'] = auto_remove
    path.write_text(json.dumps(config))

    def create():
        with selected(home):
            resolved = terminal_tool._get_env_config()
            assert resolved['docker_auto_remove'] is auto_remove
            return _create_environment('docker', image='image-one', cwd='/workspace', timeout=60,
                                       container_config=resolved)

    first = create()
    run = next(call for call in daemon.calls if call[1] == 'run' and '-d' in call)
    assert ('--rm' in run) is auto_remove
    assert create()._container_id == first._container_id
    name = first._profile_scope['name']
    daemon.containers[name]['State']['Running'] = False
    daemon.calls.clear()
    second = create()
    if auto_remove:
        assert second._container_id != first._container_id
        assert not any(call[1] == 'start' for call in daemon.calls)
    else:
        assert second._container_id == first._container_id
        assert any(call[1] == 'start' for call in daemon.calls)


def test_named_profile_network_is_created_before_first_container_and_shared(profiles, daemon):
    network = 'client-one-terminal'
    environment(profiles[0], network_name=network)
    environment(profiles[1], network_name=network)
    created = [call for call in daemon.calls if call[1:3] == ['network', 'create']]
    assert len(created) == 1
    assert '--driver=bridge' in created[0]
    assert '--ipv6=false' in created[0]
    assert 'com.docker.network.bridge.enable_icc=false' in created[0]
    first_run = next(call for call in daemon.calls if call[1] == 'run' and '-d' in call)
    assert daemon.calls.index(created[0]) < daemon.calls.index(first_run)
    assert daemon.networks == {network}


def test_network_creation_failure_prevents_profile_container_start(profiles, daemon, monkeypatch):
    from tools.environments import remote_common

    def fail_create(args, **kwargs):
        if args[1:3] == ['network', 'create']:
            return subprocess.CompletedProcess(args, 1, '', 'permission denied')
        return daemon(args, **kwargs)

    monkeypatch.setattr(remote_common, 'run_capture', fail_create)
    with pytest.raises(RuntimeError, match='Cannot create terminal Docker network.*permission denied'):
        environment(profiles[0], network_name='client-one-terminal')
    assert not any(call[1] == 'run' and '-d' in call for call in daemon.calls)


@pytest.mark.parametrize('name', [None, 'client-one-terminal'])
def test_network_name_config_reaches_docker_without_extra_arguments(profiles, daemon, name):
    from tools import terminal_tool
    from tools.terminal_tool_backends import _create_environment

    home = profiles[0]
    path = home / 'config.yaml'
    config = json.loads(path.read_text())
    config['terminal']['docker_network_name'] = name
    path.write_text(json.dumps(config))
    with selected(home):
        resolved = terminal_tool._get_env_config()
        assert resolved['docker_network_name'] == name
        assert resolved['docker_extra_args'] == []
        _create_environment('docker', image='image-one', cwd='/workspace', timeout=60,
                            container_config=resolved)
    run = next(call for call in daemon.calls if call[1] == 'run' and '-d' in call)
    assert [arg for arg in run if arg.startswith('--network=')] == (['--network=' + name] if name else [])
    assert daemon.networks == ({name} if name else set())



@pytest.mark.parametrize('failure', ['unsupported', 'load', 'unconfined'])
def test_apparmor_failure_never_initializes_unprotected_terminal(profiles, daemon, monkeypatch, failure):
    from tools.environments import remote_common

    def fail(args, **kwargs):
        if failure == 'load' and '--cap-add=MAC_ADMIN' in args:
            return subprocess.CompletedProcess(args, 1, '', 'policy load refused')
        if failure == 'unconfined' and '{{.AppArmorProfile}}' in args:
            return subprocess.CompletedProcess(args, 0, 'unconfined', '')
        return daemon(args, **kwargs)

    if failure == 'unsupported':
        daemon.security_options = ['name=seccomp']
    monkeypatch.setattr(remote_common, 'run_capture', fail)
    monkeypatch.setattr(docker_env.subprocess, 'run', fail)
    monkeypatch.setattr(docker_env.DockerEnvironment, 'init_session', lambda _: pytest.fail('Unprotected terminal must not initialize'))
    profile = profiles[0]
    with selected(profile) as scope:
        scope['hidden_files'] = [str(profile / '.env')]
        with pytest.raises(RuntimeError, match='AppArmor'):
            docker_env.DockerEnvironment(image='image-one', cwd='/workspace', profile_scope=scope,
                persistent_filesystem=True, volumes=[dict(source='/host/alice', target=str(profile), read_only=True)])
    assert not daemon.containers


@pytest.mark.parametrize('argument', ['--privileged', '--security-opt=apparmor=unconfined', '--security-opt=apparmor:unconfined'])
def test_hidden_paths_cannot_disable_apparmor(profiles, daemon, argument):
    profile = profiles[0]
    with selected(profile) as scope:
        scope['hidden_files'] = [str(profile / '.env')]
        with pytest.raises(ValueError, match='cannot override AppArmor'):
            docker_env.DockerEnvironment(image='image-one', cwd='/workspace', profile_scope=scope,
                persistent_filesystem=True, volumes=[dict(source='/host/alice', target=str(profile), read_only=True)],
                extra_args=[argument])
    assert not daemon.containers
