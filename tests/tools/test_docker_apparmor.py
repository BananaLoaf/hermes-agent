"""AppArmor loading must exercise the real subprocess/stdin contract."""
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

from tools.environments.docker_apparmor import configure


@pytest.mark.platforms('posix')
def test_policy_is_sent_to_loader_stdin_with_real_process(tmp_path):
    docker = tmp_path / 'docker'
    policy_file = tmp_path / 'loaded-policy'
    docker.write_text(f'''#!{sys.executable}
import json
import sys
from pathlib import Path
if sys.argv[1] == 'info':
    print(json.dumps(['name=apparmor']))
elif sys.argv[1] == 'run':
    assert '--cap-add=MAC_ADMIN' in sys.argv
    assert '--network=none' in sys.argv
    policy = sys.stdin.read()
    assert policy and policy not in sys.argv
    Path({str(policy_file)!r}).write_text(policy)
else:
    raise SystemExit(1)
''')
    docker.chmod(0o755)
    environment = SimpleNamespace(_docker_exe=str(docker), _hidden_paths=['/profile/.env', '/profile/auth.json'],
                                  _profile_scope={'identity': 'test-deployment'}, _apparmor_profile='')
    flags = configure(environment, [])
    policy = policy_file.read_text()
    assert 'deny "/profile/.env" mrwklx,' in policy
    assert 'deny "/profile/auth.json" mrwklx,' in policy
    assert flags == ['--security-opt=apparmor=' + environment._apparmor_profile]
    assert f'profile {environment._apparmor_profile} ' in policy
