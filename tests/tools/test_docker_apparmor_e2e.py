"""Opt-in Linux test against a real Docker daemon and host AppArmor policy loader."""
import os
from pathlib import Path
import subprocess
import uuid

import pytest

from tools.environments.docker import DockerEnvironment
from tools.environments.docker_apparmor import loader_command, profile_policy


@pytest.mark.platforms('linux')
@pytest.mark.skipif(os.environ.get('HERMES_TEST_APPARMOR') != '1',
                    reason='Requires explicit opt-in on a Linux Docker host with AppArmor')
def test_secret_paths_stay_denied_after_creation_and_atomic_replacement(tmp_path, monkeypatch):
    monkeypatch.setenv('HERMES_HOME', str(tmp_path / 'home'))
    (tmp_path / 'home').mkdir()
    directory = tmp_path / 'profile'
    directory.mkdir()
    existing = directory / '.env'
    later = directory / 'auth.json'
    existing.write_text('initial-secret')
    (directory / 'special*NAME').write_text('literal-secret')
    (directory / 'specialXNAME').write_text('public-neighbor')
    (directory / 'public.txt').write_text('public')
    identity = uuid.uuid4().hex
    scope = dict(profile='apparmor-test', profile_home=str(tmp_path / 'home'), identity=identity,
                 deployment='apparmor-e2e', name='hermes-apparmor-test-' + identity,
                 hidden_files=['/profile/.env', '/profile/auth.json', '/profile/special*NAME'])
    _, policy = profile_policy(scope, scope['hidden_files'])
    environment = None
    try:
        environment = DockerEnvironment(image='docker.io/library/bash:5.2', cwd='/profile',
            cpu=0, memory=0, disk=0, persistent_filesystem=True, profile_scope=scope,
            volumes=[dict(source=str(directory), target='/profile', read_only=True)], auto_remove=True)
        assert environment.execute('cat /profile/public.txt')['output'].strip() == 'public'

        def denied():
            for path in scope['hidden_files']:
                result = environment.execute('cat ' + path)
                assert result['returncode'] != 0
                assert 'secret' not in result['output']
                if (directory / Path(path).name).exists():
                    assert 'Permission denied' in result['output']

        denied()
        assert environment.execute('cat /profile/specialXNAME')['output'].strip() == 'public-neighbor'
        later.write_text('new-secret')
        denied()
        for path in (existing, later):
            replacement = directory / 'replacement'
            replacement.write_text('replaced-secret')
            os.replace(replacement, path)
        denied()
        for path in (existing, later):
            path.unlink()
            path.write_text('recreated-secret')
        denied()
        assert environment.execute('cat /profile/public.txt')['output'].strip() == 'public'
    finally:
        if environment is not None:
            environment.cleanup(force_remove=True)
            environment.wait_for_cleanup()
        subprocess.run(loader_command('docker', '--remove'), input=policy, text=True,
                       capture_output=True, timeout=120, check=False)
