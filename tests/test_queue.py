"""BRIDGE_MAX_CONCURRENT and BRIDGE_REFUSED_QUEUE: refusals turned into waiting, in order, within a budget."""
import contextlib
import json
import os
import subprocess
import sys
import threading
import time

os.environ.setdefault("HOTDATA_DATABASE_ID", "test")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pyarrow as pa  # noqa: E402

import bridge  # noqa: E402

import hotdata  # noqa: E402
from hotdata.query import ArrowQueryResult, ServerOverloadedError  # noqa: E402

REFUSAL = json.dumps({"error": {"code": "OVERLOADED", "message": "server is under memory pressure; retry shortly"}})
ANSWER = ArrowQueryResult(table=pa.table({"n": [1]}))


def refusal(retry_after):
    e = hotdata.ApiException(status=429, reason="refused")
    e.body, e.headers = REFUSAL, {"Retry-After": str(retry_after)}
    return ServerOverloadedError(attempts=1, reason="refused", last_exc=e)


def unavailable(code, retry_after=None):
    """What the engine answers with 503: an ApiException the SDK does not retry."""
    e = hotdata.ApiException(status=503, reason="unavailable")
    e.body = json.dumps({"error": {"code": code, "message": "server is under memory pressure; retry shortly"}})
    e.headers = {} if retry_after is None else {"Retry-After": str(retry_after)}
    return e


@contextlib.contextmanager
def configured(slots=None, line=False, wait=120.0):
    """The bridge's settings as BRIDGE_MAX_CONCURRENT, BRIDGE_REFUSED_QUEUE and BRIDGE_OVERLOAD_WAIT_SECS would make them."""
    saved = bridge._SLOTS, bridge._LINE, bridge.OVERLOAD_WAIT_SECS, bridge._QUERIES
    bridge._SLOTS = bridge.Turnstile(slots) if slots else None
    bridge._LINE = bridge.Turnstile(1) if line else None
    bridge.OVERLOAD_WAIT_SECS = wait
    try:
        yield
    finally:
        bridge._SLOTS, bridge._LINE, bridge.OVERLOAD_WAIT_SECS, bridge._QUERIES = saved


def engine(call):
    """Replace the SDK with `call(sql)`, which returns a result or raises."""
    class Queries:
        def query_arrow(self, request, **kwargs):
            return call(request.sql)
    bridge._QUERIES = Queries()


def start(sql, results, **kwargs):
    def run():
        try:
            results[sql] = bridge.hotdata_query(sql, **kwargs)
        except Exception as e:  # noqa: BLE001 - the test looks at it
            results[sql] = e
    t = threading.Thread(target=run, name=sql)
    t.start()
    return t


def until(done):
    end = time.monotonic() + 3
    while not done():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.001)


def test_at_most_max_concurrent_calls_are_in_flight_and_the_rest_go_in_arrival_order():
    lock, go = threading.Lock(), threading.Event()
    entered, flying, most = [], [0], [0]

    def call(sql):
        with lock:
            entered.append(sql)
            flying[0] += 1
            most[0] = max(most[0], flying[0])
        go.wait(3)
        with lock:
            flying[0] -= 1
        return ANSWER

    with configured(slots=2):
        engine(call)
        results, threads = {}, []
        for i in range(8):
            threads.append(start(f"q{i}", results))
            # the ones the engine has taken, plus the ones waiting, are all that have arrived
            until(lambda: len(entered) + len(bridge._SLOTS.line) == i + 1)
        assert entered == ["q0", "q1"]
        go.set()
        for t in threads:
            t.join(3)
        assert bridge._SLOTS.held == 0 and not bridge._SLOTS.line
    assert entered == [f"q{i}" for i in range(8)]
    assert most[0] == 2
    assert all(r.num_rows == 1 for r in results.values()) and len(results) == 8


def test_refused_queries_retry_one_at_a_time_in_the_order_refused_and_others_do_not_wait():
    lock = threading.Lock()
    refusals = {"A": 2, "B": 1, "C": 0}
    told = {"A": 1, "B": 2}
    calls, slept, busy, overlaps = [], [], set(), []
    a_sleeping, b_refused, release = threading.Event(), threading.Event(), threading.Event()

    def call(sql):
        with lock:
            calls.append(sql)
            retrying = calls.count(sql) > 1
            if retrying:
                overlaps.extend(busy - {sql})  # anyone else sleeping or retrying now
                busy.add(sql)
            left = refusals[sql]
            refusals[sql] = max(0, left - 1)
        try:
            if left:
                if sql == "B":
                    b_refused.set()
                raise refusal(told[sql])
            return ANSWER
        finally:
            if retrying:
                with lock:
                    busy.discard(sql)

    def sleep(delay):
        name = threading.current_thread().name
        with lock:
            overlaps.extend(busy - {name})
            busy.add(name)
            slept.append((name, delay))
            first = name == "A" and len([s for s in slept if s[0] == "A"]) == 1
        if first:
            a_sleeping.set()
            release.wait(3)
        time.sleep(0.005)
        with lock:
            busy.discard(name)

    with configured(line=True):
        engine(call)
        results = {}
        ta = start("A", results, sleep=sleep)
        assert a_sleeping.wait(3)
        tb = start("B", results, sleep=sleep)
        assert b_refused.wait(3)
        until(lambda: len(bridge._LINE.line) == 1)  # B is in the line behind A
        tc = start("C", results, sleep=sleep)
        tc.join(3)
        assert results["C"].num_rows == 1 and calls.count("C") == 1  # not refused, not held up
        assert "A" not in results and "B" not in results
        release.set()
        ta.join(3), tb.join(3)
        assert bridge._LINE.held == 0 and not bridge._LINE.line
    assert results["A"].num_rows == 1 and results["B"].num_rows == 1
    assert [c for c in calls if c in "AB"][2:] == ["A", "A", "B"]  # after the first tries: A until answered, then B
    assert [s[0] for s in slept] == ["A", "A", "B"]
    for name, delay in slept:
        assert told[name] <= delay <= told[name] * 1.1 + 1e-9
    assert overlaps == []


def test_a_query_out_of_time_is_the_overload_error_and_the_line_is_free_for_the_next():
    now = [0.0]
    clock = lambda: now[0]  # noqa: E731
    sleeps = []

    def sleep(delay):
        sleeps.append(delay)
        now[0] += delay

    refused_always = [True]

    def call(sql):
        if refused_always[0]:
            raise refusal(3)
        return ANSWER

    with configured(line=True, wait=10):
        engine(call)
        try:
            bridge.hotdata_query("SELECT 1", sleep=sleep, clock=clock)
            raise AssertionError("answered")
        except bridge.Overloaded as e:
            assert (e.status, e.name, e.retry_after) == (503, "TOO_MANY_SIMULTANEOUS_QUERIES", 3.0)
        assert 2 <= len(sleeps) <= 3 and sum(sleeps) <= 10
        assert bridge._LINE.held == 0 and not bridge._LINE.line
        refused_always[0] = False
        now[0] = 100.0
        assert bridge.hotdata_query("SELECT 2", sleep=sleep, clock=clock).num_rows == 1


def test_waiting_for_a_slot_counts_against_the_budget():
    hold, held = threading.Event(), threading.Event()

    def call(sql):
        if sql == "slow":
            held.set()
            hold.wait(3)
        return ANSWER

    with configured(slots=1, wait=0.05):
        engine(call)
        results = {}
        slow = start("slow", results)
        assert held.wait(3)
        try:
            bridge.hotdata_query("SELECT 1")
            raise AssertionError("answered")
        except bridge.Overloaded as e:
            assert (e.status, e.name) == (503, "TOO_MANY_SIMULTANEOUS_QUERIES")
        assert not bridge._SLOTS.line  # the one that gave up left the line
        hold.set()
        slow.join(3)
        assert bridge._SLOTS.held == 0
        bridge.OVERLOAD_WAIT_SECS = 3
        assert bridge.hotdata_query("SELECT 2").num_rows == 1


def test_an_error_in_the_engine_call_frees_the_slot_and_the_line():
    def boom(sql):
        raise RuntimeError("boom")

    with configured(slots=1):
        engine(boom)
        try:
            bridge.hotdata_query("SELECT 1")
            raise AssertionError("answered")
        except RuntimeError:
            pass
        assert bridge._SLOTS.held == 0 and not bridge._SLOTS.line
        engine(lambda sql: ANSWER)
        assert bridge.hotdata_query("SELECT 2").num_rows == 1

    tries = []

    def refused_then_boom(sql):
        tries.append(sql)
        raise refusal(1) if len(tries) == 1 else RuntimeError("boom")

    with configured(slots=1, line=True):
        engine(refused_then_boom)
        try:
            bridge.hotdata_query("SELECT 1", sleep=lambda d: None)
            raise AssertionError("answered")
        except RuntimeError:
            pass
        assert len(tries) == 2
        assert bridge._LINE.held == 0 and not bridge._LINE.line
        assert bridge._SLOTS.held == 0 and not bridge._SLOTS.line


def test_a_refused_query_holds_no_slot_while_it_waits():
    slots_held_asleep = []

    def call(sql):
        raise refusal(1) if not slots_held_asleep else RuntimeError("stop")

    def sleep(delay):
        slots_held_asleep.append(bridge._SLOTS.held)

    with configured(slots=1, line=True):
        engine(call)
        try:
            bridge.hotdata_query("SELECT 1", sleep=sleep)
        except RuntimeError:
            pass
    assert slots_held_asleep == [0]


def test_the_defaults_are_a_cap_of_2_the_queue_on_and_600_seconds():
    env = {k: v for k, v in os.environ.items() if not k.startswith("BRIDGE_")}
    code = "import bridge; print(bridge.MAX_CONCURRENT, bridge.REFUSED_QUEUE, bridge.OVERLOAD_WAIT_SECS)"
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = subprocess.run([sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True, check=True)
    assert out.stdout.split() == ["2", "True", "600.0"], out.stdout + out.stderr


def test_with_neither_setting_a_refusal_is_reported_once():
    calls = []

    def call(sql):
        calls.append(sql)
        raise refusal(3)

    with configured():
        engine(call)
        try:
            bridge.hotdata_query("SELECT 1", sleep=lambda d: calls.append("slept"))
            raise AssertionError("answered")
        except bridge.Overloaded as e:
            assert (e.status, e.retry_after) == (503, 3.0)
    assert calls == ["SELECT 1"]


def test_the_request_log_can_say_how_long_a_query_waited_and_how_often_it_was_refused():
    tries = []

    def call(sql):
        tries.append(sql)
        if len(tries) < 3:
            raise refusal(1)
        return ANSWER

    with configured(slots=1, line=True):
        engine(call)
        bridge.LAST.queued = bridge.LAST.refused = 0
        bridge.hotdata_query("SELECT 1", sleep=lambda d: None)
    assert bridge.LAST.refused == 2 and bridge.LAST.queued >= 0


def test_a_503_overloaded_is_queued_like_a_429_and_waits_its_retry_after():
    for told, least in ((3, 3.0), (None, 1.0)):  # no Retry-After: one second
        tries, slept = [], []

        def call(sql):
            tries.append(sql)
            if len(tries) < 2:
                raise unavailable("OVERLOADED", told)
            return ANSWER

        with configured(line=True):
            engine(call)
            bridge.LAST.queued = bridge.LAST.refused = 0
            assert bridge.hotdata_query("SELECT 1", sleep=slept.append).num_rows == 1
        assert len(tries) == 2 and len(slept) == 1 and slept[0] >= least, (tries, slept)
        assert bridge.LAST.refused == 1


def test_a_503_with_another_code_is_not_retried_and_is_reported_as_before():
    tries = []

    def call(sql):
        tries.append(sql)
        raise unavailable("RESOURCE_EXHAUSTED", 2)

    with configured(line=True):
        engine(call)
        try:
            bridge.hotdata_query("SELECT 1", sleep=lambda d: tries.append("slept"))
            raise AssertionError("answered")
        except bridge.Overloaded as e:  # as for any 503 today
            assert (e.status, e.retry_after) == (503, 2.0)
    assert tries == ["SELECT 1"]


def test_with_the_line_off_a_503_overloaded_is_reported_at_once():
    tries = []

    def call(sql):
        tries.append(sql)
        raise unavailable("OVERLOADED", 2)

    with configured():
        engine(call)
        try:
            bridge.hotdata_query("SELECT 1", sleep=lambda d: tries.append("slept"))
            raise AssertionError("answered")
        except bridge.Overloaded as e:
            assert (e.status, e.retry_after) == (503, 2.0)
    assert tries == ["SELECT 1"]


if __name__ == "__main__":
    failed = 0
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            try:
                fn()
                print("ok", name)
            except Exception as e:  # noqa: BLE001
                failed += 1
                print("FAIL", name, repr(e))
    sys.exit(1 if failed else 0)
