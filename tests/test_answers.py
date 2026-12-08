"""Sharing a running query's answer, and keeping a past window's."""
import os
import sys
import threading
import time

os.environ.setdefault("HOTDATA_DATABASE_ID", "test")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pyarrow as pa  # noqa: E402

import bridge  # noqa: E402

F = "fromUnixTimestamp64Milli"
NOW = 1_800_000_000


def test_a_window_is_past_only_when_all_of_it_is():
    past = bridge.window_is_past
    old, recent = (NOW - 7200) * 1000, (NOW - 10) * 1000
    assert past(f"SELECT 1 WHERE t >= {F}({old}) AND t < {F}({old + 60000})", NOW)
    assert not past(f"SELECT 1 WHERE t >= {F}({old}) AND t < {F}({recent})", NOW)
    assert not past(f"SELECT 1 WHERE t >= {F}({old}) AND t < now()", NOW)
    assert not past("SELECT count() FROM t", NOW), "no time range at all"
    assert past(f"SELECT 1 WHERE t < toDateTime({NOW - 7200})", NOW)
    # No upper bound: the range reaches now, however old its start.
    assert not past(f"SELECT 1 WHERE t >= {F}({old})", NOW)
    assert not past(f"SELECT 1 WHERE t >= {F}({old}) AND t <= '2099-01-01 00:00:00'", NOW)
    # A number inside a string is not a bound.
    assert not past(f"SELECT 1 WHERE t >= {F}({old}) AND s = '< {F}({old})'", NOW)


def test_queries_in_flight_share_one_run():
    answers, runs, gate = bridge.Answers(), [], threading.Event()

    def run():
        runs.append(1)
        gate.wait()
        return pa.table({"n": [len(runs)]})

    got = []
    threads = [threading.Thread(target=lambda: got.append(answers.get("k", "SELECT now()", run))) for _ in range(8)]
    for t in threads:
        t.start()
    time.sleep(0.2)
    gate.set()
    for t in threads:
        t.join()
    assert len(runs) == 1
    assert sorted(how or "ran" for _, how in got) == ["ran"] + ["shared"] * 7
    # Not kept: the query reads the clock. The next asker runs it again.
    answers.get("k", "SELECT now()", run)
    assert len(runs) == 2


def test_an_error_reaches_every_waiter_and_is_not_kept():
    answers, gate, runs = bridge.Answers(), threading.Event(), []

    def run():
        runs.append(1)
        gate.wait()
        raise bridge.CHError("boom")

    errors = []

    def ask():
        try:
            answers.get("k", "q", run)
        except bridge.CHError as e:
            errors.append(str(e))

    threads = [threading.Thread(target=ask) for _ in range(4)]
    for t in threads:
        t.start()
    time.sleep(0.2)
    gate.set()
    for t in threads:
        t.join()
    assert errors == ["boom"] * 4 and len(runs) == 1


def test_a_past_window_is_kept_until_it_expires():
    answers, runs = bridge.Answers(), []
    sql = f"SELECT 1 WHERE t < {F}({int((time.time() - 7200) * 1000)})"

    def run():
        runs.append(1)
        return pa.table({"n": [1]})

    saved = bridge.CACHE_SECS
    try:
        bridge.CACHE_SECS = 60  # off unless asked for
        assert answers.get("k", sql, run)[1] is None
        assert answers.get("k", sql, run)[1] == "hit"
        assert len(runs) == 1
        answers.kept["k"] = (time.time() - 1, answers.kept["k"][1])  # expired
        assert answers.get("k", sql, run)[1] is None
        assert len(runs) == 2
        bridge.CACHE_SECS = 0
        assert bridge.Answers().get("k", sql, run)[1] is None and bridge.Answers().kept == {}
    finally:
        bridge.CACHE_SECS = saved


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
