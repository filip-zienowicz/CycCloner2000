"""Deployment contract using fake executables; Docker/systemd/network are never called."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

REPO = Path(__file__).resolve().parents[2]
FILES = ['docker-compose.yml', '.env.example', 'deploy/cyccloner-update.sh',
         'deploy/cyccloner-update.service', 'deploy/cyccloner-update.timer', 'deploy/install-server.sh']

FAKE = r'''#!/usr/bin/env python3
import json, os, pathlib, shutil, sys
name = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
root = pathlib.Path(os.environ['FAKE_ROOT'])
with (root / 'calls').open('a') as log:
    log.write(json.dumps([name, *args]) + '\n')
if name == 'docker':
    if args[0] == 'inspect':
        print(os.environ.get('AFTER_IMAGE', 'sha256:new') if (root / 'up').exists() else 'sha256:old')
    elif 'version' in args:
        print('Docker Compose fixture')
    elif 'config' in args:
        text = pathlib.Path(args[args.index('-f') + 1]).read_text()
        sys.exit(1 if 'invalid-fixture' in text else 0)
    elif 'ps' in args:
        if os.environ.get('STOPPED') != '1' or (root / 'up').exists():
            print('container-fixture')
    elif 'exec' in args:
        assert '-T' in args and 'cyccloner' in args
        assert 'http://127.0.0.1:8080/api/busy' in args[-1]
        if os.environ.get('BUSY') == '1' or os.environ.get('UNRESPONSIVE') == '1' or (
            os.environ.get('BUSY_AFTER_PULL') == '1' and (root / 'pulled').exists()):
            sys.exit(1)
        print('idle')
    elif 'pull' in args:
        (root / 'pulled').touch()
        sys.exit(int(os.environ.get('FAIL_PULL', '0')))
    elif 'up' in args:
        assert '--no-build' in args
        (root / 'up').touch()
    else:
        raise AssertionError(args)
elif name == 'curl':
    url = next(a for a in args if a.startswith('https://'))
    assert 'raw.githubusercontent.com/filip-zienowicz/CycCloner2000/main/' in url
    source = pathlib.Path(os.environ['FAKE_DOWNLOAD']) / url.split('/main/', 1)[1]
    shutil.copyfile(source, args[args.index('-o') + 1])
elif name == 'install':
    if '-d' in args:
        for path in args[args.index('755') + 1:]:
            pathlib.Path(path).mkdir(parents=True, exist_ok=True)
    else:
        assert args[-1] == '/etc/systemd/system/'  # simulated, never touch /etc
elif name == 'id':
    print('0')
elif name in {'logger', 'systemctl', 'apt-get'}:
    pass
else:
    raise AssertionError(name)
'''


@pytest.fixture
def deployment(tmp_path):
    root, download, binaries = (tmp_path / name for name in ('station', 'download', 'bin'))
    for directory in (root, download, binaries):
        directory.mkdir()
    for file in FILES:
        for directory in (root, download):
            (directory / file).parent.mkdir(exist_ok=True)
            shutil.copyfile(REPO / file, directory / file)
    (root / '.env').write_text("CYC_PASSWORD='fixture'\nCYC_SECRET=original-secret\n")
    for name in ('docker', 'curl', 'logger', 'systemctl', 'install', 'apt-get', 'id'):
        path = binaries / name
        path.write_text(FAKE)
        path.chmod(0o755)
    env = dict(os.environ, PATH=str(binaries) + os.pathsep + os.environ['PATH'],
               CYC_DIR=str(root), FAKE_ROOT=str(root), FAKE_DOWNLOAD=str(download))
    def run(script='cyccloner-update.sh', **updates):
        result = subprocess.run(['bash', str(root / 'deploy' / script)], env=dict(env, **updates),
                                capture_output=True, text=True, timeout=15)
        calls = [json.loads(line) for line in (root / 'calls').read_text().splitlines()]
        return result, calls
    return root, download, run


@pytest.mark.parametrize('mode', ['BUSY', 'UNRESPONSIVE'])
def test_update_skips_running_busy_or_unreachable_station(deployment, mode):
    root, download, run = deployment
    result, calls = run(**{mode: '1'})
    assert result.returncode == 0, result.stderr
    assert not (root / 'up').exists() and not (root / 'pulled').exists()
    assert not any(c[0] == 'curl' for c in calls)
    assert any(c[0] == 'logger' for c in calls)


@pytest.mark.parametrize('stopped', ['0', '1'])
def test_update_compares_actual_container_image_ids(deployment, stopped):
    root, download, run = deployment
    result, calls = run(STOPPED=stopped)
    assert result.returncode == 0, result.stderr
    assert (root / 'up').exists() and (root / 'pulled').exists()
    assert 'zaktualizowano obraz' in result.stdout
    assert 'sha256:new' in result.stdout
    assert sum(c[:2] == ['docker', 'inspect'] for c in calls) == (1 if stopped == '1' else 2)
    assert any('config' in c for c in calls)
    assert len([c for c in calls if c[0] == 'curl']) == len(FILES)


def test_identical_image_is_logged_without_false_update(deployment):
    root, download, run = deployment
    result, _ = run(AFTER_IMAGE='sha256:old')
    assert result.returncode == 0, result.stderr
    assert 'obraz CycCloner2000 bez zmian' in result.stdout


@pytest.mark.parametrize('corrupt', ['docker-compose.yml', 'deploy/cyccloner-update.sh', 'deploy/install-server.sh'])
def test_bad_download_never_replaces_files(deployment, corrupt):
    root, download, run = deployment
    (download / corrupt).write_text('invalid-fixture' if corrupt.endswith('yml') else 'if broken bash')
    before = {name: (root / name).read_bytes() for name in FILES}
    result, _ = run()
    assert result.returncode != 0
    assert {name: (root / name).read_bytes() for name in FILES} == before
    assert not (root / 'pulled').exists() and not (root / 'up').exists()


def test_file_refresh_preserves_secrets_and_unchanged_files(deployment):
    root, download, run = deployment
    (download / 'docker-compose.yml').write_text((download / 'docker-compose.yml').read_text() + '\n# changed\n')
    env_before = (root / '.env').read_bytes()
    inode_before = (root / 'deploy/cyccloner-update.sh').stat().st_ino
    result, _ = run()
    assert result.returncode == 0, result.stderr
    assert (root / 'docker-compose.yml').read_text().endswith('# changed\n')
    assert (root / '.env').read_bytes() == env_before
    assert (root / 'deploy/cyccloner-update.sh').stat().st_ino == inode_before
    assert not any(path.is_dir() for path in root.glob('.update.*'))


def test_job_starting_during_pull_defers_restart(deployment):
    root, download, run = deployment
    result, _ = run(BUSY_AFTER_PULL='1')
    assert result.returncode == 0, result.stderr
    assert (root / 'pulled').exists() and not (root / 'up').exists()


def test_pull_failure_does_not_restart(deployment):
    root, download, run = deployment
    result, _ = run(FAIL_PULL='1')
    assert result.returncode != 0
    assert not (root / 'up').exists()


def test_install_generates_private_env_and_is_idempotent(deployment):
    root, download, run = deployment
    (root / '.env').unlink()
    password = "a$literal'quote\\backslash\"end\\"
    result, calls = run('install-server.sh', STOPPED='1', CYC_PASSWORD=password, SENTRY_DSN='https://public@example.invalid/1', CYC_STATION='fixture-host')
    assert result.returncode == 0, result.stderr
    text = (root / '.env').read_text()
    assert 'CYC_PASSWORD="a$$literal\'quote\\\\backslash\\"end\\\\"' in text
    assert 'CYC_STATION="fixture-host"' in text
    assert 'SENTRY_DSN="https://public@example.invalid/1"' in text
    assert len(next(line.split('=', 1)[1] for line in text.splitlines() if line.startswith('CYC_SECRET=') and len(line) > 11)) == 64
    assert (root / '.env').stat().st_mode & 0o777 == 0o600
    assert any(c[0] == 'systemctl' and 'cyccloner-update.timer' in c for c in calls)
    env_before = (root / '.env').read_bytes()
    result, calls = run('install-server.sh', CYC_PASSWORD='do-not-overwrite')
    assert result.returncode == 0, result.stderr
    assert (root / '.env').read_bytes() == env_before
    assert len([c for c in calls if c[0] == 'docker' and 'up' in c]) == 1


def test_changed_systemd_units_are_installed_and_reloaded(deployment):
    root, download, run = deployment
    timer = download / 'deploy/cyccloner-update.timer'
    timer.write_text(timer.read_text() + '\n# changed\n')
    result, calls = run()
    assert result.returncode == 0, result.stderr
    assert any(c[0] == 'install' and c[-1] == '/etc/systemd/system/' for c in calls)
    assert ['systemctl', 'daemon-reload'] in calls
    assert ['systemctl', 'enable', '--now', 'cyccloner-update.timer'] in calls
