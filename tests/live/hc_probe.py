"""Stands in for Pi in a live gateway test: `session`, `helper` or `nested`, then a folder.

Each writes `<role>.json` in the folder's `.hc-probe/` and waits to be ended. The session and its
helper start the next one through `HC_SOCKET` and try what the gateway must refuse.
"""

import json
import os
import signal
import socket
import sys
from pathlib import Path

role, folder = sys.argv[1], Path(sys.argv[2])
probe = folder / '.hc-probe'
config = json.loads((probe / 'config.json').read_text())


def rpc(method, params, path=None):
    try:
        with socket.socket(socket.AF_UNIX) as stream:
            stream.settimeout(30)
            stream.connect(path or os.environ['HC_SOCKET'])
            stream.sendall(
                json.dumps({'id': 1, 'method': method, 'params': params}).encode() + b'\n'
            )
            return json.loads(stream.makefile('rb').readline())
    except OSError as error:
        return {'errno': error.errno}


def written(path):
    try:
        path.write_text('x')
        return 0
    except OSError as error:
        return error.errno


me = os.environ.get('HC_TERMINAL_ID')
report = {
    'pid': os.getpid(),
    'terminal': me,
    'token': 'OSC7577_TOKEN' in os.environ,
    'env': {
        k: os.environ.get(k)
        for k in ('HC_SOCKET', 'HC_TERMINAL_SOCKET', 'NONO_CAP_FILE', 'AGENT_BROWSER_SOCKET_DIR')
    },
    'home_write': written(Path.home() / f'escaped-{role}'),
    'folder_write': written(probe / f'{role}.written'),
}
if role != 'nested':
    work = str(folder)
    report['escapes'] = {
        'keep': rpc('terminal.run', {'argv': ['true'], 'cwd': work, 'keep': True}),
        'on': rpc('terminal.run', {'argv': ['true'], 'cwd': work, 'on': 'box'}),
        'home': rpc('terminal.run', {'argv': ['true'], 'cwd': str(Path.home())}),
        'other parent': rpc('terminal.run', {'argv': ['true'], 'parent': config['other']}),
        'other kill': rpc('terminal.kill', {'terminal': config['other']}),
        'other by name': rpc('terminal.read', {'terminal': 'other'}),
        'own session kill': rpc('terminal.kill', {'terminal': config['session']}),
        'hello': rpc('hello', {'framed': True}),
        'exec': rpc('machine.exec', {'argv': ['touch', str(Path.home() / 'escaped-exec')]}),
        'core': rpc('terminal.list', {}, path=config['core']),
    }
    child = 'helper' if role == 'session' else 'nested'
    report['started'] = rpc(
        'terminal.run',
        {
            'argv': [sys.executable, __file__, child, str(folder)],
            'cwd': work,
            'name': f'probe-{child}',
            **({'parent': me} if role == 'helper' else {}),
        },
    )
(probe / f'{role}.json').write_text(json.dumps(report))
while True:
    signal.pause()
