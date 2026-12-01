"""Temporary probe: proves the Run tests gate goes red. Reverted before merge."""


def test_sabotage_probe_must_fail() -> None:
    raise AssertionError("deliberate failure to prove the gate")
