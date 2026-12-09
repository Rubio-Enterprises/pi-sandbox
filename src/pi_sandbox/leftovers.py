"""What a killed launch leaves behind, removed at a later start.

A launcher removes its launch directory, its `/tmp` roots and its helper terminals as it ends. A
launcher killed outright (`hc kill` ends with SIGKILL) cannot, so each launch marks its launch
directory: `owner.lock`, locked while the launcher runs, and `owner.json`, naming the launcher's
process group, its `/tmp` roots and the herdr-core core of its helpers. At start, a launch takes the
lock of each earlier launch directory it can. A launch whose lock it gets has ended; when no process
of its group is left, no process names one of its folders in its arguments or environment, and each
helper terminal labelled with it has finished, the start removes those terminals, the roots and the
launch directory. A directory without the mark (an older pi-sandbox's, or one still being made)
stays.
"""

import fcntl
import json
import os
import re
import stat
import subprocess
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from pi_sandbox.cli import message
from pi_sandbox.gateway import LABEL, obj
from pi_sandbox.herdr_core import call
from pi_sandbox.paths import atomic_json, open_private_root, remove_entry, remove_private_tree

LOCK = 'owner.lock'
OWNER = 'owner.json'
LAUNCH = re.compile(r'launch\.[A-Za-z0-9]{8}')
ROOT = re.compile(r'(?:pst|sab)\.[A-Za-z0-9]{8}')


def own(launch: Path) -> int:
    """Mark `launch` as this launcher's. The returned descriptor holds the lock until it is closed;
    the lock file appears already locked, so no other start can take it in between."""
    fd, name = tempfile.mkstemp(prefix='.owner.', dir=launch)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        atomic_json(launch / OWNER, {'group': os.getpgrp()})
        os.rename(name, launch / LOCK)
    except BaseException:
        os.close(fd)
        Path(name).unlink(missing_ok=True)
        raise
    return fd


def record(launch: Path, roots: Iterable[Path], core: str | None) -> None:
    """Name the launch's `/tmp` roots and its helpers' core, for a start after it is killed."""
    atomic_json(
        launch / OWNER, {'group': os.getpgrp(), 'roots': [str(r) for r in roots], 'core': core}
    )


@dataclass
class Ended:
    """An earlier launch whose launcher is gone; `fd` holds its lock."""

    launch: Path
    fd: int
    group: int | None
    roots: list[Path]
    core: str | None

    def user(self, processes: list[tuple[int, bytes]]) -> str | None:
        """What still uses this launch's folders or terminals, if anything."""
        if self.group and self.group > 1 and self.group != os.getpgrp():
            try:
                os.killpg(self.group, 0)
                return f'its process group {self.group} is still running'
            except ProcessLookupError:
                pass
            except PermissionError:
                return f'process group {self.group} exists'
        names = [self.launch.name, *(root.name for root in self.roots)]
        pattern = re.compile(
            b'(?:' + b'|'.join(re.escape(n.encode()) for n in names) + b')(?![A-Za-z0-9])'
        )
        for pid, text in processes:
            if pattern.search(text):
                return f'process {pid} still uses it'
        return None

    def helpers(self) -> list[dict[str, Any]]:
        """The launch's helper terminals; none when its core is gone."""
        if not self.core:
            return []
        try:
            listed = call(
                self.core, 'terminal.list', {'all': True, 'labels': {LABEL: self.launch.name}}
            )
        except FileNotFoundError, ConnectionRefusedError:
            return []
        result = listed.get('result')
        if not isinstance(result, dict):
            raise OSError(f'herdr-core did not list the helpers of {self.launch.name}')
        found = cast(dict[str, Any], result).get('terminals')
        return [obj(t) for t in cast(list[Any], found if isinstance(found, list) else [])]

    def clear(self, processes: list[tuple[int, bytes]]) -> None:
        if reason := self.user(processes):
            message(f'keeping {self.launch} from an ended launch: {reason}')
            return
        helpers = self.helpers()
        if live := [t.get('address') for t in helpers if t.get('state') != 'finished']:
            message(f'keeping {self.launch} from an ended launch: helper {live[0]} is still live')
            return
        for terminal in helpers:
            reply = call(cast(str, self.core), 'terminal.rm', {'terminal': terminal.get('address')})
            if 'result' not in reply:
                raise OSError(f'herdr-core did not remove helper {terminal.get("address")}')
        for root in self.roots:
            remove_private_tree(root)
        # The lock goes last, so a start interrupted here finds the launch still marked.
        fd = open_private_root(self.launch)
        try:
            for name in os.listdir(fd):
                if name != LOCK:
                    remove_entry(fd, name)
        finally:
            os.close(fd)
        remove_private_tree(self.launch)
        message(f'removed what a killed launch left behind: {self.launch.name}')


def claim(launch: Path, tmp: Path) -> Ended | None:
    """The ended launch at `launch`, holding its lock; None while its launcher runs, or unmarked."""
    try:
        info = os.lstat(launch)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            return None
        fd = os.open(launch / LOCK, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    try:
        owner = obj(json.loads((launch / OWNER).read_text()))
    except OSError, ValueError:
        owner = {}
    group, core = owner.get('group'), owner.get('core')
    base = tmp.resolve()
    roots = [
        Path(r)
        for r in cast(list[Any], owner.get('roots') if isinstance(owner.get('roots'), list) else [])
        if isinstance(r, str) and Path(r).parent == base and ROOT.fullmatch(Path(r).name)
    ]
    return Ended(
        launch,
        fd,
        group if isinstance(group, int) else None,
        roots,
        core if isinstance(core, str) and core else None,
    )


def processes() -> list[tuple[int, bytes]]:
    """Every other process, with its arguments and environment as far as they can be read."""
    found: list[tuple[int, bytes]] = []
    if Path('/proc/self/environ').exists():
        for entry in os.scandir('/proc'):
            if not entry.name.isdigit() or int(entry.name) == os.getpid():
                continue
            text = b''
            for part in ('cmdline', 'environ'):
                try:
                    text += Path(entry.path, part).read_bytes() + b'\0'
                except OSError:
                    pass
            found.append((int(entry.name), text))
        return found
    # macOS: `ps -E` adds the environment of each process it may read.
    listing = subprocess.run(
        ['/bin/ps', '-axww', '-E', '-o', 'pid=,command='],
        capture_output=True,
        check=True,
        timeout=20,
    ).stdout
    for line in listing.splitlines():
        pid, _, text = line.strip().partition(b' ')
        if pid.isdigit() and int(pid) != os.getpid():
            found.append((int(pid), text))
    return found


def sweep(state: Path, tmp: Path = Path('/tmp')) -> None:
    """Remove what killed launches under `state` left behind. Never fails the launch."""
    ended: list[Ended] = []
    try:
        for launch in sorted(state.glob('launch.*')):
            if LAUNCH.fullmatch(launch.name) and (found := claim(launch, tmp)):
                ended.append(found)
        if ended:
            seen = processes()
            for launch in ended:
                try:
                    launch.clear(seen)
                except Exception as error:
                    message(f'cannot remove what a killed launch left in {launch.launch}: {error}')
    except Exception as error:
        message(f'cannot look for what killed launches left behind: {error}')
    finally:
        for launch in ended:
            os.close(launch.fd)
