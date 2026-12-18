"""Navigation source lifecycle."""
import pytest

from backend.nav_listener import NavManager


@pytest.mark.parametrize("mode", ["real", "sim"])
def test_source_can_be_restarted_and_stopped(mode):
    """The source thread must not shadow threading.Thread internals: join()
    raised TypeError on Python 3.11, which aborted the app shutdown before
    the recording was closed."""
    nav = NavManager(lambda m: None, lambda fix: None)
    assert nav.start(mode=mode, protocol="udp", host="127.0.0.1", port=0)["ok"]
    first = nav._source
    assert nav.start(mode=mode)["ok"]          # change of settings while running
    assert not first.is_alive()
    second = nav._source
    nav.stop()
    assert not second.is_alive() and nav._source is None
