import pytest

from tests.support import fake_core


def reply(keep):
    return {'jsonrpc': '2.0', 'id': 1, 'result': {'address': 't7', 'keep': keep}}


@pytest.mark.parametrize('os_name', ['macos', 'linux'])
def test_a_kept_terminal_refuses_before_anything_is_made(fixture, os_name):
    with fake_core(reply(True)) as (core, _):
        result = fixture.run(os_name, extra={'HC_TERMINAL_SOCKET': core, 'HC_TERMINAL_ID': 't7'})
    assert result.returncode == 2
    assert 'refusing to run in kept herdr-core terminal t7' in result.stderr
    assert not (fixture.out / 'capture.json').exists()
    assert not fixture.paths.launch_state.exists() or not any(fixture.paths.launch_state.iterdir())


def test_a_terminal_that_is_not_kept_launches_without_the_resume_key(fixture):
    with fake_core(reply(False)) as (core, requests):
        result = fixture.run(
            extra={'HC_TERMINAL_SOCKET': core, 'HC_TERMINAL_ID': 't7', 'OSC7577_TOKEN': 'key'}
        )
    assert result.returncode == 0, result.stderr
    assert [r['method'] for r in requests] == ['terminal.get']
    assert 'OSC7577_TOKEN' not in fixture.capture()['env']
