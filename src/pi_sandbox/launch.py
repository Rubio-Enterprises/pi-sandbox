import os
import secrets
import shutil
import signal
import stat
import string
import subprocess
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Any, cast

from pi_sandbox import (
    Refusal,
    credentials,
    environment,
    gateway,
    herdr_core,
    hooks,
    integrations,
    linux,
    pack,
    profile,
    seatbelt,
    wrapper,
)
from pi_sandbox.cli import Arguments, message, workdir
from pi_sandbox.config import Config, resolve
from pi_sandbox.git import Git, identity, query
from pi_sandbox.integrations import Grants
from pi_sandbox.paths import Paths, atomic_json, private_dir, temporary_dir
from pi_sandbox.platform import Platform


class InterruptedError(Exception):
    def __init__(self, signum: int) -> None:
        self.signum = signum


@dataclass
class Plan:
    workdir: Path
    git: Git | None
    rw: list[str]
    ro: list[str]
    runtime: list[str]
    create: list[Path]
    rules: list[str]


def tool(name: str) -> str:
    found = shutil.which(name)
    if not found:
        raise Refusal(f'{name} is not installed' if name == 'pi' else f'{name} is required')
    path = Path(found).absolute()
    return resolve_pi(path) if name == 'pi' else str(path)


def mise_shim(path: Path) -> bool:
    return path.is_symlink() and path.resolve().name == 'mise'


def resolve_pi(path: Path) -> str:
    if not mise_shim(path):
        return str(path)
    try:
        result = subprocess.run(
            [str(path.resolve()), 'which', 'pi'],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        candidate = Path(result.stdout.strip())
        if (
            result.returncode == 0
            and candidate.is_absolute()
            and shutil.which(str(candidate))
            and not mise_shim(candidate)
            and candidate.resolve() != path.resolve()
        ):
            return str(candidate)
    except OSError, subprocess.TimeoutExpired:
        pass
    for directory in os.get_exec_path():
        found = shutil.which('pi', path=directory)
        if found and not mise_shim(Path(found)):
            return str(Path(found).absolute())
    raise Refusal(
        'pi resolves to a mise shim with no executable target; '
        'activate a Pi version in mise or put a non-shim pi on PATH'
    )


def extra_path(value: str, home: Path) -> Path:
    if value == '~' or value.startswith('~/'):
        value = str(home) + value[1:]
    path = Path(value)
    return path.absolute() if path.is_symlink() and not path.exists() else path.resolve()


WORKDIR_ID_LENGTH = 6
WORKDIR_ID_ATTEMPTS = 8


def workdir_id() -> str:
    alphabet = string.ascii_lowercase + string.digits
    return ''.join(secrets.choice(alphabet) for _ in range(WORKDIR_ID_LENGTH))


def select_workdir(
    config: Config, args: Arguments, home: Path, new_id: Callable[[], str] = workdir_id
) -> str:
    """The workdir as given, or, under workspace.workdir_root, one of its folders or a new one."""
    workspace = config.block('workspace')
    root_value = cast(str | None, workspace.get('workdir_root'))
    if not root_value:
        if args.workdir_name:
            raise Refusal(
                '--workdir-name requires workspace.workdir_root in a Sandbox Profile sidecar'
            )
        return args.workdir
    root = Path(root_value)
    current = extra_path(args.workdir, home)
    real_root = root.resolve()
    if current.parent == real_root and current.is_dir():
        if args.workdir_name:
            raise Refusal(f'--workdir-name starts a new workdir, but {current} already is one')
        return str(current)
    if args.workdir_given:
        raise Refusal(f'--workdir must be an existing folder directly in {root} for this profile')
    if current != real_root and current.is_relative_to(real_root):
        raise Refusal(
            f'start in a folder directly in {root}, or outside it for a new one, not in {current}'
        )
    stem = cast(str, workspace.get('workdir_prefix', '')) + (
        args.workdir_name + '-' if args.workdir_name else ''
    )
    return str(new_workdir(root, stem, new_id))


def new_workdir(root: Path, stem: str, new_id: Callable[[], str]) -> Path:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    for _ in range(WORKDIR_ID_ATTEMPTS):
        path = root / (stem + new_id())
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            continue
        message(f'new workdir {path}')
        return path.resolve()
    raise Refusal(f'could not create a new workdir in {root}: every name tried exists')


def plan(config: Config, platform: Platform, args: Arguments) -> Plan:
    paths = config.paths
    directory = workdir(args.workdir, paths.home)
    git = Git.discover(directory)
    rw = [str(directory), *(str(extra_path(p, paths.home)) for p in args.rw)]
    ro = [str(extra_path(p, paths.home)) for p in args.ro]
    if platform.os == 'linux':
        linux.preflight(git, platform)
        linux.validate_grants([Path(p) for p in [*rw, *ro]], config, git, platform)
    create: list[Path] = []
    root = config.block('workspace').get('worktree_root')
    if root and git and git.common.name == '.git':
        create.append(Path(root.replace('{repo}', git.common.parent.name)))
    if args.scratch:
        root = config.block('workspace').get('scratch_root')
        if not root:
            raise Refusal('--scratch requires workspace.scratch_root in a Sandbox Profile sidecar')
        create.append(Path(root) / args.scratch)
    runtime = list(config.entries('grants', 'runtime_dirs'))
    origin = query(directory, 'remote', 'get-url', 'origin').removesuffix('.git')
    runtime += [
        str(paths.state / p)
        for p in config.block('grants').get('project_state_dirs', {}).get(origin, [])
    ]
    create += [Path(p) for p in runtime]
    if platform.os == 'linux':
        linux.validate_grants([Path(p) for p in rw], config, git, platform)
        linux.validate_grants(create, config, git, platform, must_exist=False)
    rw += [str(p) for p in create]
    if (
        platform.os == 'macos'
        and (paths.state / 'mise').resolve() != (paths.home / '.local/state/mise').resolve()
    ):
        create.append(paths.state / 'mise')
        rw.append(str(paths.state / 'mise'))
    ro += [
        p
        for p in [
            *config.entries('grants', 'protected_checkouts'),
            str(paths.data / 'agent-browser/skills'),
            str(paths.config / 'worktrunk'),
        ]
        if Path(p).exists()
    ]
    rules = seatbelt.git_rules(directory, git) if platform.os == 'macos' else []
    return Plan(directory, git, rw, ro, runtime, create, rules)


def grants(config: Config, platform: Platform, plan: Plan, *, github: bool, create: bool) -> Grants:
    result = integrations.grants(config, platform, github=github)
    result.rw = [*plan.rw, *result.rw]
    result.ro = [*plan.ro, *result.ro]
    if platform.os == 'linux':
        rw, ro = linux.git_grants(plan.git, create=create)
        result.rw += rw
        result.ro += ro
    if (socket := config.block('docker').get('socket')) and Path(socket).is_socket():
        result.bypass.append(socket)
    return result


def owned_directory(parent: int, name: str) -> int:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise OSError(f'refusing cleanup of unowned or aliased directory: {name}')
    os.chmod(name, stat.S_IMODE(info.st_mode) | 0o700, dir_fd=parent, follow_symlinks=False)
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)


def open_private_root(root: Path) -> int:
    parent = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        return owned_directory(parent, root.name)
    finally:
        os.close(parent)


def remove_entry(parent: int, name: str) -> None:
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if stat.S_ISDIR(info.st_mode):
        fd = owned_directory(parent, name)
        try:
            for child_name in os.listdir(fd):
                remove_entry(fd, child_name)
        finally:
            os.close(fd)
        os.rmdir(name, dir_fd=parent)
    else:
        os.unlink(name, dir_fd=parent)


def remove_private_tree(root: Path | None) -> None:
    if root is None:
        return
    try:
        fd = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            remove_entry(fd, root.name)
        finally:
            os.close(fd)
    except FileNotFoundError:
        pass


def cleanup_step(action: Callable[[Path | None], None], root: Path | None) -> None:
    try:
        action(root)
    except Exception as error:
        message(f'cleanup failed for {root}: {error}')


def cleanup_tmux(root: Path | None) -> None:
    if root is None:
        return
    try:
        fd = open_private_root(root)
        try:
            try:
                directory = owned_directory(fd, f'tmux-{os.getuid()}')
            except FileNotFoundError:
                return
            try:
                names = sorted(os.listdir(directory))
                if shutil.which('tmux'):
                    for name in names:
                        try:
                            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                            if stat.S_ISSOCK(info.st_mode) and info.st_nlink == 1:
                                subprocess.run(
                                    [
                                        'tmux',
                                        '-S',
                                        str(root / f'tmux-{os.getuid()}' / name),
                                        'kill-server',
                                    ],
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL,
                                    check=False,
                                    timeout=10,
                                )
                        except (OSError, subprocess.TimeoutExpired) as error:
                            message(f'tmux cleanup failed: {error}')
            finally:
                os.close(directory)
        finally:
            os.close(fd)
    except OSError as error:
        message(f'cannot enumerate private tmux sockets: {error}')
    finally:
        remove_private_tree(root)


def cleanup_browser(root: Path | None) -> None:
    if root is None:
        return
    try:
        fd = open_private_root(root)
        os.close(fd)
        sockets = [*root.glob('*.sock'), *root.glob('namespaces/*/run/*.sock')]
        if sockets and shutil.which('agent-browser'):
            env = dict(os.environ, AGENT_BROWSER_SOCKET_DIR=str(root))
            env.pop('AGENT_BROWSER_NAMESPACE', None)
            namespaces = [
                None,
                *sorted(p.name for p in (root / 'namespaces').glob('*') if p.is_dir()),
            ]
            for namespace in namespaces:
                if namespace is not None:
                    env['AGENT_BROWSER_NAMESPACE'] = namespace
                try:
                    subprocess.run(
                        ['agent-browser', 'close', '--all'],
                        env=env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                        timeout=15,
                    )
                except (OSError, subprocess.TimeoutExpired) as error:
                    message(f'browser cleanup failed: {error}')
    except OSError as error:
        message(f'cannot enumerate private browser sockets: {error}')
    finally:
        remove_private_tree(root)


@contextmanager
def signals() -> Generator[None]:
    def interrupted(signum: int, _frame: FrameType | None) -> None:
        raise InterruptedError(signum)

    saved = {
        sig: signal.signal(sig, interrupted)
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
    }
    try:
        yield
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)


def child(argv: list[str], env: dict[str, str], directory: Path) -> int:
    process: subprocess.Popen[bytes] | None = None
    received = 0

    def forward(signum: int, _frame: FrameType | None) -> None:
        nonlocal received
        received = signum
        if process is not None:
            try:
                process.send_signal(signum)
            except ProcessLookupError:
                pass

    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, forward)
    signal.signal(signal.SIGTERM, forward)

    def reset_sigint() -> None:
        signal.signal(signal.SIGINT, signal.SIG_DFL)

    process = subprocess.Popen(argv, env=env, cwd=directory, preexec_fn=reset_sigint)
    if received:
        process.send_signal(received)
    status = process.wait()
    return 128 + received if received else 128 - status if status < 0 else status


def launch(args: Arguments, platform: Platform) -> int:
    # On macOS, helpers of a session in a herdr-core terminal run as its nested terminals, through
    # this launch's gateway; elsewhere they stay on the private tmux server.
    host = herdr_core.terminal(os.environ)
    if platform.os != 'macos':
        host = None
    pi = tool('pi')
    nono = tool('nono')
    tool('git')
    paths = Paths.from_env(os.environ)
    config = resolve(paths, platform.os, selected=args.profile)
    pack.version()
    pack.require(paths)
    pi_extensions(config)
    args.workdir = select_workdir(config, args, paths.home)
    workdir(args.workdir, paths.home)
    planned = plan(config, platform, args)
    ident = identity(planned.workdir)
    if not all(ident):
        message(
            'Git user.name/user.email unresolved for workdir; '
            'launching anyway (commits will fail until set)'
        )
    launch_dir: Path | None = None
    browser: Path | None = None
    tmux: Path | None = None
    server: gateway.Server | None = None
    pins: list[int] = []
    with signals():
        try:
            launch_dir = temporary_dir(paths.launch_state, 'launch.')
            script = render_wrapper(config, platform, args, pi, launch_dir)
            pins = profile.sync(config, pin=True)
            atomic_json(launch_dir / 'engine.json', prefix(config, planned))
            if platform.os == 'linux' and config.selected:
                selected = paths.nono / 'profiles' / (profile.chain(config)[-1] + '.json')
                native_rw = profile.native_writable_grants(
                    selected, planned.workdir, launch_dir / 'native-grants.json'
                )
                linux.validate_grants(
                    [Path(p) for p in native_rw], config, planned.git, platform, must_exist=False
                )
            artifacts = temporary_dir(paths.state / 'agent-sandbox/artifacts', 'run.')
            private_dir(artifacts / 'screenshots')
            private_dir(paths.private_cache)
            for path in planned.create:
                private_dir(path)
            browser = temporary_dir(Path('/tmp'), 'sab.')
            tmux = temporary_dir(Path('/tmp'), 'pst.')
            private_rw = [
                str(launch_dir / 'gh'),
                str(launch_dir / 'docker'),
                str(paths.private_cache),
                str(browser),
                str(tmux),
                str(artifacts),
            ]
            candidate = grants(config, platform, planned, github=True, create=True)
            candidate.rw += private_rw
            candidate.ro.append(str(launch_dir))
            check_path = launch_dir / 'hook-profile.json'
            atomic_json(
                check_path,
                profile.assemble(
                    config, platform, candidate, environment.Environment({}, [], {}), []
                ),
            )
            try:
                writable = [*candidate.rw, *profile.writable_grants(check_path, planned.workdir)]
            finally:
                check_path.unlink(missing_ok=True)
            if platform.os == 'macos' and planned.git is not None:
                writable.append(str(planned.git.common))
            extra_rules, extra_notices = hooks.run(
                config, platform, planned.workdir, launch_dir, writable=writable
            )
            creds = credentials.load(config)
            for line in creds.messages:
                message(line)
            current = grants(config, platform, planned, github=bool(creds.github), create=False)
            current.rw += private_rw
            current.ro.append(str(launch_dir))
            credentials.write_files(
                launch_dir, creds, platform.os, config.default_credential_build_repositories
            )
            env = environment.build(
                config,
                platform,
                os.environ,
                launch_dir,
                browser,
                tmux,
                artifacts,
                creds,
                ident,
                planned.workdir,
                tmux / 'hc.sock' if host else None,
            )
            rules = []
            if platform.os == 'macos':
                rules = [
                    *extra_rules,
                    *seatbelt.host_rules(config, launch_dir),
                    *seatbelt.static_rules(paths, config.entries('grants', 'protected_checkouts')),
                ]
            (launch_dir / 'notice.md').write_text(
                wrapper.notice(
                    config,
                    platform,
                    current,
                    planned.runtime,
                    artifacts,
                    [*creds.notices, *extra_notices],
                    hc=host is not None,
                )
            )
            wrapper.write(launch_dir, script)
            profile_path = launch_dir / 'profile.json'
            atomic_json(profile_path, profile.assemble(config, platform, current, env, rules))
            if platform.os == 'macos' and not creds.github:
                profile.keychain_preflight(profile_path, planned.workdir, paths)
            if host is not None:
                core, terminal = host
                roots = [*current.rw, *([str(planned.git.common)] if planned.git else [])]
                helper = gateway.write_helper(launch_dir, env.inherited, nono)
                server = gateway.Server(
                    tmux / 'hc.sock',
                    gateway.Gate(
                        core, terminal, launch_dir.name, helper, roots, str(planned.workdir)
                    ),
                )
            argv = ['nono', 'wrap'] if platform.os == 'macos' else ['nono', 'run', '--silent']
            argv += ['--profile', str(profile_path), '--allow-cwd']
            for name in (['GH_TOKEN'] if creds.github else []) + list(creds.env):
                argv += ['--env-credential-map', 'env://' + name, name]
            if platform.os == 'linux':
                argv += [
                    '--suppress-save-prompt',
                    str(launch_dir),
                    '--suppress-save-prompt',
                    str(paths.private_cache),
                    *integrations.credential_args(config, platform),
                ]
            return child([*argv, '--', 'pi', *args.rest], env.inherited, planned.workdir)
        finally:
            for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, signal.SIG_IGN)
            try:
                if server is not None:
                    try:
                        server.close()
                    except Exception as error:
                        message(f'cleanup of herdr-core helpers failed: {error}')
                cleanup_step(cleanup_tmux, tmux)
            finally:
                try:
                    cleanup_step(cleanup_browser, browser)
                finally:
                    try:
                        cleanup_step(remove_private_tree, launch_dir)
                    finally:
                        profile.release(pins)


def pi_extensions(config: Config) -> list[str]:
    entries = config.entries('pi', 'extensions')
    for entry in entries:
        try:
            info = os.stat(entry)
        except OSError as error:
            raise Refusal(f'pi.extensions: cannot read {entry}: {error.strerror}') from error
        if not stat.S_ISREG(info.st_mode) or not os.access(entry, os.R_OK):
            raise Refusal(f'pi.extensions: not a readable regular file: {entry}')
    return entries


def render_wrapper(
    config: Config, platform: Platform, args: Arguments, pi: str, launch: Path
) -> str:
    return wrapper.render(
        pi,
        launch,
        [*config.excluded_tools, *args.patterns],
        pack.skills(
            [pack.directory(config.paths), *(Path(p) for p in config.entries('pi', 'skill_packs'))]
        ),
        extensions=pi_extensions(config),
        op=platform.os == 'linux' and 'onepassword' in config.integrations,
    )


def prefix(config: Config, planned: Plan) -> dict[str, Any]:
    return {
        'meta': {'name': 'pi-sandbox-engine'},
        'extends': profile.chain(config)[:1],
        'unsafe_macos_seatbelt_rules': planned.rules,
    }


def preview(config: Config, platform: Platform, args: Arguments) -> dict[str, Any]:
    planned = plan(config, platform, args)
    current = grants(config, platform, planned, github=False, create=False)
    paths = config.paths
    launch = paths.launch_state / 'launch.preview'
    artifacts = paths.state / 'agent-sandbox/artifacts/run.preview'
    current.ro.append(str(launch))
    current.rw += [
        str(launch / 'gh'),
        str(launch / 'docker'),
        str(paths.private_cache),
        '/tmp/sab.preview',
        '/tmp/pst.preview',
        str(artifacts),
    ]
    env = environment.build(
        config,
        platform,
        os.environ,
        launch,
        Path('/tmp/sab.preview'),
        Path('/tmp/pst.preview'),
        artifacts,
        credentials.Credentials(),
        ('', ''),
        planned.workdir,
    )
    rules = [
        *seatbelt.host_rules(config, launch),
        *seatbelt.static_rules(paths, config.entries('grants', 'protected_checkouts')),
    ]
    return profile.assemble(config, platform, current, env, rules)
