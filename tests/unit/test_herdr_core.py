import os
import subprocess
import sys

import pytest

from pi_sandbox import Refusal
from pi_sandbox.herdr_core import refuse_kept
from tests.support import REPO, fake_core


def terminal(core, address='t1'):
    return {'HC_TERMINAL_SOCKET': core, 'HC_TERMINAL_ID': address}


def test_refuses_a_kept_terminal():
    with fake_core({'jsonrpc': '2.0', 'id': 1, 'result': {'address': 't1', 'keep': True}}) as (
        core,
        requests,
    ):
        with pytest.raises(Refusal, match=r'kept herdr-core terminal t1: .* without --keep'):
            refuse_kept(terminal(core))
    assert [(r['method'], r['params']) for r in requests] == [('terminal.get', {'terminal': 't1'})]


@pytest.mark.parametrize(
    'reply',
    [
        {'jsonrpc': '2.0', 'id': 1, 'result': {'address': 't1', 'keep': False}},
        {'jsonrpc': '2.0', 'id': 1, 'error': {'code': -32000, 'message': 'no terminal "t1"'}},
    ],
)
def test_a_terminal_that_is_not_kept_or_not_known_launches(reply):
    with fake_core(reply) as (core, requests):
        refuse_kept(terminal(core))
    assert len(requests) == 1


def test_outside_herdr_core_or_without_a_core_launches(tmp_path):
    refuse_kept({})
    refuse_kept({'HC_TERMINAL_ID': 't1'})
    refuse_kept(terminal(str(tmp_path / 'gone.sock')))


def test_the_command_runs_itself_again_without_the_resume_key():
    # The first run sees the key and runs itself again; the second, the same argv, does not
    code = (
        'import os, sys\n'
        "print(os.environ.get('OSC7577_TOKEN', 'none'), os.environ['KEPT'], flush=True)\n"
        "if 'OSC7577_TOKEN' not in os.environ:\n"
        '    raise SystemExit(0)\n'
        'from pi_sandbox.cli import main\n'
        'raise SystemExit(main())\n'
    )
    result = subprocess.run(
        [sys.executable, '-c', code],
        env={**os.environ, 'OSC7577_TOKEN': 'key', 'KEPT': 'kept'},
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.stdout.splitlines() == ['key kept', 'none kept'], result.stderr
