"""herdr-core for the helpers of one launch, through a narrow gateway (macOS).

In a herdr-core terminal the launcher serves this gateway on a private socket, and inside the
sandbox `HC_SOCKET` and `HC_TERMINAL_SOCKET` name it instead of herdr-core. Through it the sandbox
starts terminals only as this launch's helpers: each runs `hc-helper`, which enters the launch's
own nono profile with a clean environment, nested under the session's terminal or one of its
helpers, in one of the launch's read-write folders, on this machine, never kept, and ending with
its parent. It can read, wait on, type into and end those terminals, and read and wait on its own.
Every other method, `hello` included, is refused, so a method herdr-core adds later stays shut.
"""

import json
import os
import shlex
import socketserver
import threading
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from pi_sandbox.environment import BASE_VARS
from pi_sandbox.herdr_core import call

LABEL = 'pi-sandbox.launch'
MAX_LINE = 1 << 20
READ = frozenset({'terminal.get', 'terminal.read', 'terminal.wait'})
OWN = frozenset(
    {'terminal.kill', 'terminal.rm', 'terminal.send', 'terminal.keys', 'terminal.interrupt'}
)
RUN_FIELDS = ('name', 'no_notify', 'rm', 'size', 'display', 'wait', 'timeout')
# herdr-core sets these for each helper's own terminal; the rest of its environment is the launch's.
TERMINAL_VARS = ('HC_TERMINAL_ID', 'TERM', 'COLORTERM', 'TERM_PROGRAM', 'TERM_PROGRAM_VERSION')


def obj(value: Any) -> dict[str, Any]:
    """A JSON object as a dict; anything else as an empty one."""
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


class RefusedError(Exception):
    def __init__(self, message: str, kind: str = 'refused') -> None:
        super().__init__(message)
        self.kind = kind


@dataclass
class Gate:
    core: str
    terminal: str
    launch: str
    helper: str
    roots: list[str]
    workdir: str
    closed: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        self.roots = [os.path.realpath(root) for root in self.roots]

    def resolve(self, ref: Any, *, session: bool) -> str:
        """The address `ref` names when it is one of this launch's helpers, or the session's own
        terminal when `session` allows it."""
        if isinstance(ref, str) and ref and '/' not in ref:
            reply = call(self.core, 'terminal.get', {'terminal': ref})
            found = obj(reply.get('result'))
            address = found.get('address')
            if isinstance(address, str) and (
                obj(found.get('labels')).get(LABEL) == self.launch
                or (session and address == self.terminal)
            ):
                return address
            if not found and obj(obj(reply.get('error')).get('data')).get('kind') != 'not_found':
                raise RefusedError('herdr-core did not answer', 'unavailable')
        raise RefusedError(f"{ref} is not one of this sandboxed session's terminals", 'not_found')

    def caller(self, params: dict[str, Any]) -> str:
        try:
            return self.resolve(params['caller'], session=True)
        except KeyError, RefusedError:
            return self.terminal

    def run(self, params: dict[str, Any]) -> dict[str, Any]:
        if params.get('on'):
            raise RefusedError('a sandboxed session runs helpers on this machine only')
        if params.get('keep'):
            raise RefusedError(
                'a kept terminal can come back outside the sandbox; run it without --keep'
            )
        argv: Any = params.get('argv') or []
        if params.get('line') is not None:
            argv = ['/bin/sh', '-c', params['line']]
        if not isinstance(argv, list) or not all(isinstance(w, str) for w in cast(list[Any], argv)):
            raise RefusedError('argv must be a list of strings', 'invalid_params')
        argv = cast(list[str], argv)
        cwd = params.get('cwd') or self.workdir
        if not isinstance(cwd, str):
            raise RefusedError('cwd must be a string', 'invalid_params')
        cwd = os.path.realpath(cwd)
        if not any(Path(cwd).is_relative_to(root) for root in self.roots):
            raise RefusedError(
                f"{cwd} is outside this sandbox's read-write folders; start helpers in one of them"
            )
        caller = self.caller(params)
        parent = self.resolve(params.get('parent') or caller, session=True)
        labels = {
            key: value
            for key, value in obj(params.get('labels')).items()
            if isinstance(value, str) and not key.startswith(('pi-sandbox.', 'herdr.'))
        }
        labels[LABEL] = self.launch
        forwarded = {key: params[key] for key in RUN_FIELDS if key in params}
        forwarded.update(
            argv=[self.helper, *(argv or [os.environ.get('SHELL') or '/bin/sh', '-l'])],
            cwd=cwd,
            parent=parent,
            labels=labels,
            caller=caller,
            # herdr-core ends a helper with its parent, so helpers end with the session's terminal
            # even when the launcher is killed before it can end them itself.
            outlive_parent=False,
        )
        return call(self.core, 'terminal.run', forwarded, timeout=None)

    def handle(self, method: Any, params: dict[str, Any]) -> dict[str, Any]:
        if self.closed:
            raise RefusedError('this sandboxed session is ending', 'unavailable')
        if method == 'terminal.run':
            return self.run(params)
        if method == 'terminal.list':
            labels = {**obj(params.get('labels')), LABEL: self.launch}
            return call(self.core, method, {'all': bool(params.get('all')), 'labels': labels})
        if method in READ or method in OWN:
            forwarded = dict(params)
            if method != 'terminal.wait' or params.get('terminal'):
                forwarded['terminal'] = self.resolve(params.get('terminal'), session=method in READ)
            if method != 'terminal.interrupt':
                forwarded['caller'] = self.caller(params)
            return call(self.core, method, forwarded, timeout=None)
        raise RefusedError(
            f'{method} is not available inside the sandbox: hc here starts and manages only '
            "this session's own helpers"
        )

    def answer(self, line: bytes) -> bytes:
        ident: Any = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise RefusedError('expected a JSON-RPC request', 'invalid_request')
            request = cast(dict[str, Any], request)
            ident = request.get('id')
            params = request.get('params', {})
            if not isinstance(params, dict):
                raise RefusedError('params must be an object', 'invalid_params')
            reply = self.handle(request.get('method'), cast(dict[str, Any], params))
        except RefusedError as error:
            reply = {'error': {'code': -32000, 'message': str(error), 'data': {'kind': error.kind}}}
        except (OSError, ValueError) as error:
            message = f'gateway: {error}'
            reply = {'error': {'code': -32000, 'message': message, 'data': {'kind': 'unavailable'}}}
        return (json.dumps({**reply, 'jsonrpc': '2.0', 'id': ident}) + '\n').encode()


class Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        gate = cast(Server, self.server).gate
        while line := self.rfile.readline(MAX_LINE + 1):
            if len(line) > MAX_LINE:
                return
            if line.strip():
                self.wfile.write(gate.answer(line))
                self.wfile.flush()


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path: Path, gate: Gate) -> None:
        self.gate = gate
        super().__init__(str(path), Handler)
        os.chmod(path, 0o600)
        threading.Thread(target=self.serve_forever, name='hc-gateway', daemon=True).start()

    def close(self) -> None:
        """Refuse every request from now on, then end and remove every helper of the launch."""
        self.gate.closed = True
        self.shutdown()
        self.server_close()
        end_helpers(self.gate.core, self.gate.launch)


def end_helpers(core: str, launch: str) -> None:
    listed = call(core, 'terminal.list', {'all': True, 'labels': {LABEL: launch}})
    terminals = [obj(t) for t in cast(list[Any], obj(listed.get('result')).get('terminals') or [])]

    def kill(terminal: dict[str, Any]) -> None:
        if terminal.get('state') == 'live':
            call(core, 'terminal.kill', {'terminal': terminal.get('address')}, timeout=20)

    # herdr-core waits up to 3 s for each program to end; end them together.
    with ThreadPoolExecutor() as pool:
        list(pool.map(kill, terminals))
    for terminal in terminals:
        call(core, 'terminal.rm', {'terminal': terminal.get('address')})


def write_helper(launch: Path, env: Mapping[str, str], nono: str) -> str:
    """The program of each helper terminal: this launch's nono profile around the helper's argv,
    with no environment from herdr-core but the terminal's identity, so no resume key either."""
    names = [name for name in BASE_VARS if name not in (*TERMINAL_VARS, 'PWD') and env.get(name)]
    pairs = [f'{name}={env[name]}' for name in names]
    own = ' '.join(f'${{{name}:+"{name}=${name}"}}' for name in TERMINAL_VARS)
    path = launch / 'hc-helper'
    path.write_text(
        '#!/bin/sh\n'
        '# Written by pi-sandbox: the program of every helper terminal of this launch.\n'
        f'exec {shlex.join(["/usr/bin/env", "-i", *pairs])} {own} '
        f'{shlex.join([nono, "wrap", "--profile", str(launch / "profile.json"), "--"])} "$@"\n'
    )
    path.chmod(0o755)
    return str(path)
