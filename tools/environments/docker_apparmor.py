"""Kernel-enforced, profile-scoped denial of terminal secret file paths."""
import hashlib
import json
import subprocess

_LOADER_IMAGE = 'docker.io/nicolaka/netshoot:v0.16'

# Docker's default profile rules, extended with per-profile file denies.
# Source: moby/moby v28.1.1, profiles/apparmor/template.go (Apache-2.0).
_BASE = '''#include <tunables/global>
profile NAME flags=(attach_disconnected,mediate_deleted) {
  #include <abstractions/base>
  network,
  capability,
  file,
  umount,
  signal (receive) peer=unconfined,
  signal (receive) peer=runc,
  signal (receive) peer=crun,
  signal (send,receive) peer=NAME,
  deny @{PROC}/* w,
  deny @{PROC}/{[^1-9],[^1-9][^0-9],[^1-9s][^0-9y][^0-9s],[^1-9][^0-9][^0-9][^0-9/]*}/** w,
  deny @{PROC}/sys/[^k]** w,
  deny @{PROC}/sys/kernel/{?,??,[^s][^h][^m]**} w,
  deny @{PROC}/sysrq-trigger rwklx,
  deny @{PROC}/kcore rwklx,
  deny mount,
  deny /sys/[^f]*/** wklx,
  deny /sys/f[^s]*/** wklx,
  deny /sys/fs/[^c]*/** wklx,
  deny /sys/fs/c[^g]*/** wklx,
  deny /sys/fs/cg[^r]*/** wklx,
  deny /sys/firmware/** rwklx,
  deny /sys/devices/virtual/powercap/** rwklx,
  deny /sys/kernel/security/** rwklx,
  ptrace (trace,read,tracedby,readby) peer=NAME,
DENIES
}
'''


def profile_policy(scope, paths):
    rules = []
    for path in sorted(set(paths)):
        # Quoting alone does not disable AppArmor's path glob syntax.
        escaped = ''.join('\\' + char if char in '\\"*?[]{}@' else char for char in path)
        rules.append(f'  deny "{escaped}" mrwklx,')
    source = _BASE.replace('DENIES', '\n'.join(rules))
    digest = hashlib.sha256((scope['identity'] + '\0' + source).encode()).hexdigest()[:24]
    name = 'hermes-terminal-' + digest
    return name, _BASE.replace('NAME', name).replace('DENIES', '\n'.join(rules))


def configure(environment, extra_args):
    from .remote_common import run_capture

    paths = environment._hidden_paths
    if not paths:
        return []
    for index, arg in enumerate(extra_args):
        value = ''
        if arg == '--security-opt' and index + 1 < len(extra_args):
            value = extra_args[index + 1]
        elif arg.startswith('--security-opt='):
            value = arg.split('=', 1)[1]
        privileged = arg == '--privileged' or arg.startswith('--privileged=') and arg != '--privileged=false'
        if privileged or value.startswith(('apparmor=', 'apparmor:')):
            raise ValueError('docker_hidden_files cannot override AppArmor or enable privileged containers')
    options = run_capture([environment._docker_exe, 'info', '--format', '{{json .SecurityOptions}}'],
                          timeout=15, check=True)
    if not any(option.split(',')[0] == 'name=apparmor' for option in json.loads(options.stdout)):
        raise RuntimeError('docker_hidden_files requires AppArmor enabled on the Docker host')
    name, policy = profile_policy(environment._profile_scope, paths)
    result = subprocess.run(loader_command(environment._docker_exe), input=policy,
                            capture_output=True, text=True, encoding='utf-8', errors='replace',
                            timeout=120, check=False)
    if result.returncode:
        raise RuntimeError('Cannot load terminal AppArmor profile: ' + result.stderr.strip())
    environment._apparmor_profile = name
    return ['--security-opt=apparmor=' + name]


def verify(environment):
    from .remote_common import run_capture

    expected = environment._apparmor_profile
    if not expected:
        return
    result = run_capture([environment._docker_exe, 'inspect', '--format', '{{.AppArmorProfile}}',
                          environment._container_id], timeout=15, check=True)
    if result.stdout.strip() != expected:
        run_capture([environment._docker_exe, 'rm', '-f', environment._container_id], timeout=30, check=True)
        environment._container_id = None
        raise RuntimeError('Terminal container is not confined by the required AppArmor profile; container removed')


def loader_command(docker, operation='--replace'):
    return [docker, 'run', '--rm', '-i', '--network=none', '--user=0:0',
            '--cap-drop=ALL', '--cap-add=MAC_ADMIN', '--cap-add=SYS_CHROOT',
            '--security-opt=apparmor=unconfined', '--security-opt=no-new-privileges',
            '--mount', 'type=bind,source=/,target=/host,readonly',
            '--mount', 'type=bind,source=/sys/kernel/security,target=/host/sys/kernel/security',
            '--entrypoint=/bin/sh', _LOADER_IMAGE, '-c',
            'exec chroot /host /usr/sbin/apparmor_parser ' + operation + ' --skip-cache']
