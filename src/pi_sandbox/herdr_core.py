"""The herdr-core terminal a launch starts in.

herdr-core brings a kept terminal back after its holder dies, running whatever argv a signed resume
report named; the key that signs reports is in `OSC7577_TOKEN`. A sandbox that read that key could
name an unsandboxed command, so the launcher drops the key from its own environment (cli.main) and
refuses to run in a kept terminal at all.
"""

import json
import socket
from collections.abc import Mapping
from typing import Any, cast

from pi_sandbox import Refusal

MAX_REPLY = 1 << 20


def call(path: str, method: str, params: dict[str, Any], timeout: float = 5) -> dict[str, Any]:
    """One plain-mode JSON-RPC call to herdr-core: the reply, with `result` or `error`."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
        stream.settimeout(timeout)
        stream.connect(path)
        request = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}
        stream.sendall((json.dumps(request) + '\n').encode())
        data = b''
        while not data.endswith(b'\n') and len(data) <= MAX_REPLY:
            chunk = stream.recv(65536)
            if not chunk:
                break
            data += chunk
    reply = json.loads(data or b'{}')
    return cast(dict[str, Any], reply) if isinstance(reply, dict) else {}


def refuse_kept(env: Mapping[str, str]) -> None:
    core, terminal = env.get('HC_TERMINAL_SOCKET'), env.get('HC_TERMINAL_ID')
    if not (core and terminal):
        return
    try:
        found = call(core, 'terminal.get', {'terminal': terminal}).get('result')
    except OSError, ValueError:
        # No core answers, so none can bring this terminal back now; the dropped key still keeps
        # a later resume from running anything the sandbox names.
        return
    if isinstance(found, dict) and cast(dict[str, Any], found).get('keep'):
        raise Refusal(
            f'refusing to run in kept herdr-core terminal {terminal}: hc could bring it back '
            'outside the sandbox. Start pi-sandbox with `hc run` without --keep'
        )
