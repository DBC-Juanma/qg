"""How many workers of an RC run at once comes from QG_MAX_WORKERS, 6 when it is not set."""

import pytest

from qg import rc


def test_the_cap_is_six_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QG_MAX_WORKERS", raising=False)
    assert rc.max_workers() == 6


def test_the_cap_follows_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("QG_MAX_WORKERS", "10")
    assert rc.max_workers() == 10


@pytest.mark.parametrize("value", ["0", "-2", "six", ""])
def test_a_cap_that_is_not_a_positive_whole_number_stops_qg(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("QG_MAX_WORKERS", value)
    with pytest.raises(SystemExit) as stopped:
        rc.max_workers()
    assert str(stopped.value) == (
        f"qg: QG_MAX_WORKERS is {value!r}: it must be a whole number of at least 1"
    )
