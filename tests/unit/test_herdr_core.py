import os
import subprocess
import sys

import pytest

from pi_sandbox import Refusal
from pi_sandbox.herdr_core import terminal
from tests.support import REPO, fake_core


def env(core, address='t1'):
    return {'HC_TERMINAL_SOCKET': core, 'HC_TERMINAL_ID': address}


def test_refuses_a_kept_terminal():
    with fake_core({'result': {'address': 't1', 'keep': True}}) as (core, requests, _):
        with pytest.raises(Refusal, match=r'kept herdr-core terminal t1: .* without --keep'):
            terminal(env(core))
    assert [(r['method'], r['params']) for r in requests] == [('terminal.get', {'terminal': 't1'})]


def test_a_terminal_that_is_not_kept_is_the_launch_s():
    with fake_core({'result': {'address': 't1', 'keep': False}}) as (core, requests, _):
        assert terminal(env(core)) == (core, 't1')
    assert len(requests) == 1


def test_a_terminal_the_core_does_not_know_launches_as_outside():
    with fake_core({'error': {'code': -32000, 'message': 'no terminal "t1"'}}) as (core, _, _):
        assert terminal(env(core)) is None


def test_outside_herdr_core_or_without_a_core_launches(tmp_path):
    assert terminal({}) is None
    assert terminal({'HC_TERMINAL_ID': 't1'}) is None
    assert terminal(env(str(tmp_path / 'gone.sock'))) is None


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
