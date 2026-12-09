"""The herdr-core terminal a launch starts in.

herdr-core brings a kept terminal back after its holder dies, running whatever argv a signed resume
report named; the key that signs reports is in `OSC7577_TOKEN`. A sandbox that read that key could
name an unsandboxed command, so the launcher drops the key from its own environment (cli.main)
before anything starts. Without it the core brings a kept terminal back as a plain login shell, so
a launch runs in a kept terminal as in any other.
"""

import json
import socket
from collections.abc import Mapping
from typing import Any, cast

MAX_REPLY = 16 << 20


def call(
    path: str, method: str, params: dict[str, Any], timeout: float | None = 5
) -> dict[str, Any]:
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


def terminal(env: Mapping[str, str]) -> tuple[str, str] | None:
    """The core and address of the terminal this launch runs in, when its core knows it.

    With no core answering, or a core that does not know the terminal, the launch runs as outside
    herdr-core.
    """
    core, address = env.get('HC_TERMINAL_SOCKET'), env.get('HC_TERMINAL_ID')
    if not (core and address):
        return None
    try:
        found = call(core, 'terminal.get', {'terminal': address}).get('result')
    except OSError, ValueError:
        return None
    if not isinstance(found, dict):
        return None
    return core, address
