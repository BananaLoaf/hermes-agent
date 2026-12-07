"""Docker adapter seams for profile-scoped ownership and structured mount validation."""
import hashlib
import json
import logging
from .docker_profile_mounts import bind_spec, normalize_mounts, hidden_paths

logger = logging.getLogger(__name__)


def prepare_mounts(environment, volumes, extra_args):
    scope = environment._profile_scope
    structured = any(isinstance(m, dict) for m in volumes or [])
    if not scope and not structured:
        return volumes
    if scope is None:
        raise ValueError('Structured mounts require terminal.isolation_scope: profile')
    for arg in extra_args or []:
        if arg in {'--mount', '--volume', '--volumes-from', '--name', '--label', '-l'} or arg.startswith(
                ('--mount=', '--volume=', '--volumes-from=', '--name=', '--label=', '-v')):
            raise ValueError('Use docker_volumes instead of Docker mount/name/label extra arguments in profile mode')
    if environment._persistent is not True or environment._persist_across_processes is not True:
        raise ValueError('Profile Docker scope requires persistent filesystem and cross-process reuse')
    mounts = normalize_mounts(volumes or [], scope)
    environment._profile_mounts = mounts
    environment._hidden_paths = hidden_paths(scope)
    return mounts


def append_mount_arg(args: list[str], mount) -> None:
    if isinstance(mount, dict):
        args.extend(['--mount', bind_spec(mount)])
    elif isinstance(mount, str) and ':' in mount and mount.strip():
        args.extend(['-v', mount.strip()])
    else:
        logger.warning('Ignoring invalid Docker volume entry: %r', mount)


def apply_profile_labels(environment, image, resources, user_args, extra, *, requested):
    scope = environment._profile_scope
    if not scope:
        return
    material = dict(image=image, requested=requested, auto_remove=environment._auto_remove, apparmor_profile=environment._apparmor_profile, mounts=environment._profile_mounts, resources=resources,
                    user=user_args, extra=extra, env=environment._env,
                    forward_env=environment._forward_env,
                    automatic_mounts=environment._labels.get('hermes-environment', ''),
                    egress=environment._labels.get('hermes-egress', ''), cwd=environment.cwd)
    if 'firewall' in scope:
        material['firewall'] = scope['firewall']
    if environment._entrypoint:
        material['entrypoint'] = environment._entrypoint
    digest = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
    environment._labels.update({
        'hermes-profile': scope['profile'],
        'hermes-terminal-deployment': scope['deployment'],
        'hermes-terminal-scope': 'profile', 'hermes-terminal-owner': scope['identity'],
        'hermes-terminal-config-hash': digest,
    })


def claims_target(args: list[str], target: str) -> bool:
    from .docker import _split_volume_spec
    for index, arg in enumerate(args[:-1]):
        value = args[index + 1]
        if arg == '-v' and (parts := _split_volume_spec(value)) and parts[1] == target:
            return True
        if arg == '--mount' and f'target={target}' in value.split(','):
            return True
    return False


def ensure_network(environment) -> None:
    """Create the explicitly selected profile bridge before its first container starts."""
    from tools.environments.remote_common import run_capture

    name = environment._network_name
    if not name or name in {'bridge', 'host', 'none'} or name.startswith('container:'):
        return
    inspect = [environment._docker_exe, 'network', 'inspect', name]
    if run_capture(inspect, timeout=15).returncode == 0:
        return
    created = run_capture(
        [environment._docker_exe, 'network', 'create', '--driver=bridge', '--ipv6=false',
         '--opt', 'com.docker.network.bridge.enable_icc=false', name], timeout=30,
    )
    # Another profile may have created the same deployment network concurrently.
    if created.returncode and run_capture(inspect, timeout=15).returncode:
        raise RuntimeError(f'Cannot create terminal Docker network {name}: ' + created.stderr.strip())
