import json
import re
from pathlib import Path

import pytest

from pi_sandbox import Refusal
from pi_sandbox.config import resolve
from pi_sandbox.git import Git
from pi_sandbox.hooks import run
from pi_sandbox.integrations import Grants, grants
from pi_sandbox.linux import native_paths, validate_grants
from pi_sandbox.paths import Paths
from pi_sandbox.platform import Platform
from pi_sandbox.profile import keychain_safe
from pi_sandbox.seatbelt import (
    CHROME_RULE,
    PI_DIRS,
    PI_FILES,
    PS_RULE,
    git_rules,
    host_rules,
    host_socket_rules,
    quote,
    static_rules,
)
from pi_sandbox.wrapper import notice, render


@pytest.mark.parametrize('os_name', ['macos', 'linux'])
def test_agent_mcp_does_not_grant_related_service_credentials(config, os_name):
    config.values['integrations'] = ['agent-mcp']
    directory = config.paths.config / 'agent-mcp'
    directory.mkdir(parents=True)
    result = grants(config, Platform(os_name), github=False)
    assert str(directory) in result.ro
    assert result.read_file == []


def test_seatbelt_quoting():
    assert quote('a\\b"c') == '"a\\\\b\\"c"'


def test_static_rule_text_order_and_selectors(paths):
    rules = static_rules(paths, ['/protected'])
    assert (
        rules[1] == '(deny file-write* (require-all (subpath "/protected") '
        '(require-not (subpath "/protected/.git"))))'
    )
    assert rules[2:5] == [
        '(deny device-microphone)',
        '(deny process-exec (literal "/usr/bin/open") (literal "/usr/bin/osascript"))',
        PS_RULE,
    ]
    assert rules[-2:] == host_socket_rules(paths) and rules[-4] == CHROME_RULE
    assert all(str(paths.home / directory) in rules[0] for directory in PI_DIRS)
    assert all(str(paths.home / '.pi/agent' / name) in rules[0] for name in PI_FILES)
    assert r'(regex #"/\.git/hooks(/|$)")' in rules[0]
    assert (
        r'(regex #"/\.git/(config(\.worktree)?|worktrees/[^/]+/config\.worktree)(\.lock)?$")'
        in rules[0]
    )
    assert not [r for r in rules if r.startswith('(allow') and 'Keychains' in r]


def test_host_socket_rules_cover_herdr_folders(paths):
    read, write = host_socket_rules(paths)
    assert read.startswith('(deny file-read-data file-write* network-outbound (regex')
    assert r'#"^/private/tmp/(tmux|piab|herdr|zellij|betterwright)-[^/]*(/|$)"' in read
    assert r'T/' r'(herdr|zellij|betterwright|vscode-git|ssh-askpass)-[^/]*(/|$)"' in read
    for relative in (
        '.config/herdr-core',
        '.config/herdr-app',
        '.local/state/herdr',
        '.local/state/herdr-core',
    ):
        assert f'(subpath {quote(paths.home / relative)})' in read
    tui = paths.home / '.config/herdr'
    assert (
        f'(require-all (subpath {quote(tui)}) (require-not (literal {quote(tui / "config.toml")})))'
    ) in read
    assert write == f'(deny file-write* network-outbound (literal {quote(tui / "config.toml")}))'


def test_host_socket_rules_cover_zellij_folders(paths):
    read, write = host_socket_rules(paths)
    for relative in (
        'Library/Caches/org.Zellij-Contributors.Zellij',
        'Library/Application Support/org.Zellij-Contributors.Zellij',
    ):
        assert f'(subpath {quote(paths.home / relative)})' in read
    assert 'zellij' not in write.lower()


def test_host_socket_rules_follow_zellij_socket_dir(paths, tmp_path):
    real = tmp_path / 'real'
    real.mkdir()
    (tmp_path / 'link').symlink_to(real)
    env = {'HOME': str(paths.home), 'XDG_CACHE_HOME': '/xdg/cache', 'XDG_DATA_HOME': '/xdg/data'}
    read = host_socket_rules(Paths.from_env(env | {'ZELLIJ_SOCKET_DIR': str(tmp_path / 'link')}))[0]
    assert f'(subpath {quote(tmp_path / "link")})' in read
    assert f'(subpath {quote(real.resolve())})' in read
    # Zellij on macOS keeps its cache and data under ~/Library whatever XDG says
    assert '/xdg/' not in read
    assert str(real) not in host_socket_rules(Paths.from_env(env))[0]


def test_host_socket_rules_cover_collie_folders(paths):
    read, write = host_socket_rules(paths)
    for relative in ('.local/state/collie', '.config/collie', '.collie'):
        assert f'(subpath {quote(paths.home / relative)})' in read
    # Another instance's state folder: under ~/.local/state, named collie-<name>
    state = paths.home / '.local/state'
    (instances,) = re.findall(
        rf'\(require-all \(subpath {re.escape(quote(state))}\) \(regex #"([^"]*)"\)\)', read
    )
    regex = re.compile(instances)
    assert regex.search(f'{state}/collie-next/walky/sock')
    assert regex.search(f'{state}/collie-next')
    assert not regex.search(f'{state}/collier/sock')
    assert not regex.search(f'{state}/collie/walky/sock')
    assert 'collie' not in write


def test_host_socket_rules_follow_collie_variables(paths, tmp_path):
    real = tmp_path / 'real'
    real.mkdir()
    (tmp_path / 'link').symlink_to(real)
    env = {
        'HOME': str(paths.home),
        'XDG_STATE_HOME': '/xdg/state',
        'XDG_CONFIG_HOME': '/xdg/config',
    }
    moved = Paths.from_env(
        env | {'COLLIE_STATE_DIR': str(tmp_path / 'link'), 'HERDR_PLUGIN_CONFIG_DIR': '/plugin'}
    )
    read = host_socket_rules(moved)[0]
    assert f'(subpath {quote(tmp_path / "link")})' in read
    assert f'(subpath {quote(real.resolve())})' in read
    assert '(subpath "/plugin")' in read
    # Collie keeps its folders under home whatever XDG says
    assert '/xdg/state/collie' not in read and '/xdg/config/collie' not in read
    assert str(real) not in host_socket_rules(Paths.from_env(env))[0]


def test_host_socket_rules_cover_betterwright(paths, tmp_path):
    read = host_socket_rules(paths)[0]
    assert f'(subpath {quote(paths.home / ".betterwright")})' in read
    # The daemon's fallback socket folder, os.tmpdir()/betterwright-<uid>
    (regexes,) = re.findall(r'^\(deny [^(]*\(regex((?: #"[^"]*")+)\)', read)
    patterns = [re.compile(p) for p in re.findall(r'#"([^"]*)"', regexes)]
    for path in (
        '/private/tmp/betterwright-501/0123456789abcdef.sock',
        '/private/var/folders/r_/h75j/T/betterwright-501',
    ):
        assert any(p.search(path) for p in patterns), path
    assert not any(p.search('/private/tmp/betterwrighter/s') for p in patterns)
    real = tmp_path / 'real'
    real.mkdir()
    (tmp_path / 'link').symlink_to(real)
    env = {'HOME': str(paths.home)}
    moved = host_socket_rules(Paths.from_env(env | {'BETTERWRIGHT_HOME': str(tmp_path / 'link')}))
    assert f'(subpath {quote(tmp_path / "link")})' in moved[0]
    assert f'(subpath {quote(real.resolve())})' in moved[0]
    assert str(real) not in host_socket_rules(Paths.from_env(env | {'BETTERWRIGHT_HOME': ' '}))[0]


def test_host_socket_rules_follow_xdg_roots(paths):
    moved = Paths.from_env(
        {
            'HOME': str(paths.home),
            'XDG_CONFIG_HOME': '/xdg/config',
            'XDG_STATE_HOME': '/xdg/state',
            'XDG_RUNTIME_DIR': '/xdg/run',
        }
    )
    read, write = host_socket_rules(moved)
    for root in (paths.home / '.config', Path('/xdg/config')):
        for name in ('herdr-core', 'herdr-app'):
            assert f'(subpath {quote(root / name)})' in read
        assert f'(literal {quote(root / "herdr/config.toml")})' in write
    for root in (paths.home / '.local/state', Path('/xdg/state')):
        for name in ('herdr', 'herdr-core'):
            assert f'(subpath {quote(root / name)})' in read
    assert '(subpath "/xdg/run/herdr-core")' in read
    assert '/xdg/run' not in host_socket_rules(paths)[0]


def test_the_herdr_core_runtime_folder_is_denied_by_its_real_path_too(paths, tmp_path):
    # /tmp is /private/tmp on macOS, and Seatbelt matches real paths
    (tmp_path / 'real').mkdir()
    (tmp_path / 'run').symlink_to(tmp_path / 'real')
    env = {'HOME': str(paths.home), 'XDG_RUNTIME_DIR': str(tmp_path / 'run')}
    read = host_socket_rules(Paths.from_env(env))[0]
    assert f'(subpath {quote(tmp_path / "run/herdr-core")})' in read
    assert f'(subpath {quote((tmp_path / "real").resolve() / "herdr-core")})' in read


@pytest.mark.parametrize(
    'mode', ['missing-user', 'missing-system', 'bypass', 'raw', 'malformed', 'safe']
)
def test_keychain_predicate(paths, mode):
    manifest = {
        'filesystem': {
            'deny': [
                {'path': str(paths.home / 'Library/Keychains')},
                {'path': '/Library/Keychains'},
            ]
        }
    }
    resolved = {'filesystem': {'bypass_protection': []}, 'unsafe_macos_seatbelt_rules': []}
    if mode == 'missing-user':
        manifest['filesystem']['deny'].pop(0)
    elif mode == 'missing-system':
        manifest['filesystem']['deny'].pop()
    elif mode == 'bypass':
        resolved['filesystem']['bypass_protection'] = ['$HOME/Library/Keychains']
    elif mode == 'raw':
        resolved['unsafe_macos_seatbelt_rules'] = [
            '(allow mach-lookup (global-name "com.apple.security.agent"))'
        ]
    elif mode == 'malformed':
        manifest = {}
    assert keychain_safe(manifest, resolved, paths) == (mode == 'safe')


def test_git_config_realpaths_locks_and_hooks(fixture):
    git = Git.discover(fixture.linked)
    rules = git_rules(fixture.linked, git)
    assert len(rules) == 8
    assert all('.lock' in r for r in rules[:6])
    fixture.git('config', 'core.hooksPath', str(fixture.repo))
    with pytest.raises(Refusal, match='covers the workdir'):
        git_rules(fixture.repo, Git.discover(fixture.repo))


@pytest.mark.parametrize(
    'relative',
    [
        '.config',
        '.config/nono',
        '.config/zsh',
        '.config/pi-sandbox/credentials',
        '.config/nono/profiles',
    ],
)
def test_linux_overlap_both_directions(config, relative):
    with pytest.raises(Refusal, match='protected policy'):
        validate_grants([config.paths.home / relative], config, None, Platform('linux'))


@pytest.mark.parametrize('path', ['/mnt/c/project', '/mnt/D/context', '/mnt/c'])
def test_wsl_native_paths(path):
    with pytest.raises(Refusal, match='Windows drive'):
        native_paths([Path(path)], Platform('linux', '6.12', True))
    native_paths([Path(path)], Platform('linux', '6.12', False))


def test_host_rules_and_wrapper(config):
    rules = host_rules(config, Path('/launch'))
    assert str(config.paths.root) in rules[0]
    assert rules[-1].startswith('(deny file-write* (require-all')
    wrapper = render('/pi with space', Path('/launch'), ['one', 'one', 'two'], ['/skills'], op=True)
    assert "'/pi with space' --exclude-tools one,two --skill /skills" in wrapper
    assert 'unset PI_SANDBOX_OP_SERVICE_ACCOUNT_TOKEN' in wrapper
    assert '"$@"' in wrapper
    text = notice(
        config,
        Platform('linux'),
        Grants(rw=['/rw'], ro=['/ro']),
        ['/runtime'],
        Path('/artifacts'),
        ['- Hook'],
    )
    for fragment in [
        'Operation not permitted',
        'wider launch',
        'NOT isolated',
        "- Subagents are allowed: `subagent_spawn` starts workers in this launch's private "
        'tmux server (`$TMUX_TMPDIR`) inside the sandbox. They inherit these grants, limits '
        "and removed tools. Never place workers in Herdr or the host's tmux.",
        '/rw',
        '/ro',
        '/runtime',
        '/artifacts/screenshots',
        '- Hook',
        'not configured',
    ]:
        assert fragment in text
    assert 'mcp__' not in text


@pytest.mark.parametrize(
    'output,os,ok',
    [
        ('', 'macos', True),
        ('{}', 'linux', True),
        ('{"notice":["- hook"]}', 'linux', True),
        ('{"seatbelt_rules":["(deny test)"]}', 'macos', True),
        ('{"seatbelt_rules":["(deny test)"]}', 'linux', False),
        ('{"seatbelt_rules":["not a rule"]}', 'macos', False),
        ('[]', 'macos', False),
        ('{"notice":"not a list"}', 'macos', False),
        ('invalid', 'macos', False),
        ('{"unknown":[]}', 'macos', False),
    ],
)
def test_hook_output_protocol(fixture, output, os, ok):
    from tests.support import executable

    command = executable(
        fixture.bins / 'hook', f'#!{__import__("sys").executable}\nprint({output!r})\n'
    )
    config = resolve(fixture.paths, os)
    config.values['hooks'] = [{'name': 'fixture', 'command': [str(command)]}]
    if ok:
        rules, notices = run(config, Platform(os), fixture.repo, fixture.out, writable=[])
        if output.strip():
            assert rules == json.loads(output).get('seatbelt_rules', [])
            assert notices == json.loads(output).get('notice', [])
    else:
        with pytest.raises(Refusal, match='hook fixture refused'):
            run(config, Platform(os), fixture.repo, fixture.out, writable=[])


def test_hook_input_exit_and_stderr(fixture):
    from tests.support import executable

    command = executable(
        fixture.bins / 'hook', '#!/bin/sh\ncat > input.json\necho specific-reason >&2\nexit 2\n'
    )
    config = resolve(fixture.paths, 'macos')
    config.values['hooks'] = [{'name': 'fixture', 'command': [str(command)]}]
    with pytest.raises(Refusal, match='specific-reason'):
        run(config, Platform('macos'), fixture.repo, fixture.out, writable=[])
    assert json.loads((fixture.repo / 'input.json').read_text()) == {
        'schema': 1,
        'os': 'macos',
        'home': str(fixture.paths.home),
        'workdir': str(fixture.repo),
        'launch_dir': str(fixture.out),
    }
