"""Value-suggestion queries: one sample is served for a short while."""
import os
import sys

os.environ.setdefault("HOTDATA_DATABASE_ID", "test")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pyarrow as pa  # noqa: E402

import bridge  # noqa: E402

HOUR = 3_600_000
END = 1794966553000
SQL = ("WITH sampledData AS (SELECT {col} as param0, ResourceAttributes['service.name'] as param1 "
       "FROM `default`.`{table}` WHERE (Timestamp >= fromUnixTimestamp64Milli({lo}) AND "
       "Timestamp <= fromUnixTimestamp64Milli({hi})) LIMIT {limit}) "
       "SELECT groupUniqArray(20)(param0) AS param0, groupUniqArray(20)(param1) AS param1 FROM `sampledData`")


def q(col="SpanAttributes['http.method']", table="otel_traces", lo=END - HOUR, hi=END, limit=3000000):
    return SQL.format(col=col, table=table, lo=lo, hi=hi, limit=limit)


class Engine:
    def __init__(self, values=("GET",)):
        self.runs, self.values = 0, values

    def __call__(self):
        self.runs += 1
        lst = pa.list_(pa.string())
        return pa.table({"param0": pa.array([list(self.values)], lst), "param1": pa.array([["svc"]], lst)})


def setup(secs=60.0):
    bridge.SAMPLE_CACHE_SECS = secs
    bridge._SAMPLES.clear()
    bridge._samples_bytes = 0
    bridge.LAST.how = None


def test_the_same_query_is_served_from_the_kept_answer():
    setup()
    e = Engine()
    first = bridge.sample_values(q(), e, now=1000)
    again = bridge.sample_values(q(), e, now=1030)
    assert e.runs == 1 and first == again and bridge.LAST.how == "sample"


def test_a_window_that_moved_within_the_period_is_served():
    setup()
    e = Engine()
    start = END // 60000 * 60000  # the start of a period, so +30 s stays in it
    bridge.sample_values(q(lo=start - HOUR, hi=start), e, now=1000)
    bridge.sample_values(q(lo=start - HOUR + 30000, hi=start + 30000), e, now=1010)
    assert e.runs == 1


def test_another_period_window_length_table_column_or_limit_is_another_answer():
    setup()
    e = Engine()
    start = END // 60000 * 60000
    base = dict(lo=start - HOUR, hi=start)
    bridge.sample_values(q(**base), e, now=1000)
    for other in (dict(lo=start - HOUR + 60000, hi=start + 60000),     # the next period
                  dict(lo=start - 2 * HOUR),                            # a longer window
                  dict(table="otel_logs"),
                  dict(col="SpanAttributes['db.statement']"),
                  dict(limit=1000)):
        before = e.runs
        bridge.sample_values(q(**{**base, **other}), e, now=1001)
        assert e.runs == before + 1, other
    assert e.runs == 6


def test_an_answer_expires():
    setup(60)
    e = Engine()
    bridge.sample_values(q(), e, now=1000)
    bridge.sample_values(q(), e, now=1059)
    assert e.runs == 1
    bridge.sample_values(q(), e, now=1061)
    assert e.runs == 2


def test_zero_turns_it_off():
    setup(0)
    e = Engine()
    assert bridge.sample_values(q(), e, now=1000) is None
    assert e.runs == 0 and not bridge._SAMPLES


def test_a_short_window_is_not_kept():
    setup(60)
    e = Engine()
    assert bridge.sample_values(q(lo=END - 300000), e, now=1000) is None  # 5 min < 10 periods: the caller runs it
    assert e.runs == 0 and not bridge._SAMPLES


def test_only_the_shape_clickstack_writes_is_matched():
    setup()
    e = Engine()
    extra = q().replace("LIMIT 3000000)", "AND ServiceName = 'a' LIMIT 3000000)")
    assert bridge.sample_values(extra, e) is None
    assert bridge.sample_values("SELECT count() FROM `default`.`otel_traces`", e) is None
    assert bridge.sample_values(q(col="lower(Body)"), e) is None
    assert e.runs == 0 and not bridge._SAMPLES


def test_an_empty_sample_and_an_error_are_not_kept():
    setup()
    lst = pa.list_(pa.string())
    empty = pa.table({"param0": pa.array([[]], lst), "param1": pa.array([[]], lst)})
    assert bridge.sample_values(q(), lambda: empty, now=1000) is empty
    assert not bridge._SAMPLES
    no_rows = pa.table({"param0": pa.array([], lst)})
    assert bridge.sample_values(q(), lambda: no_rows, now=1001) is no_rows
    assert not bridge._SAMPLES

    def boom():
        raise bridge.CHError("no")
    try:
        bridge.sample_values(q(), boom, now=1002)
        raise AssertionError("the error was swallowed")
    except bridge.CHError:
        pass
    assert not bridge._SAMPLES


def test_memory_is_bounded_and_the_oldest_is_dropped():
    setup()
    e = Engine()
    one = e().nbytes
    old, bridge.SAMPLE_CACHE_BYTES = bridge.SAMPLE_CACHE_BYTES, one * 8 * 3  # an answer may take an eighth: room for 24
    try:
        for n in range(30):
            bridge.sample_values(q(limit=1000 + n), e, now=1000 + n)
        assert len(bridge._SAMPLES) == 24 and bridge._samples_bytes <= bridge.SAMPLE_CACHE_BYTES
        assert [k[0].split("LIMIT ")[1].split(")")[0] for k in bridge._SAMPLES] == [str(1000 + n) for n in range(6, 30)]
    finally:
        bridge.SAMPLE_CACHE_BYTES = old


def test_answer_goes_through_the_cache():
    setup()
    e, calls = Engine(), []
    saved = bridge.hotdata_query, bridge.CATALOG, bridge.ANSWERS
    bridge.hotdata_query = lambda sql, **kw: (calls.append(sql), e())[1]
    bridge.CATALOG = type("C", (), {"known": lambda self: {}, "get": lambda self: {}})()
    bridge.ANSWERS = bridge.Answers()
    try:
        bridge.answer(q(), {})
        bridge.answer(q(), {})
        assert len(calls) == 1 and bridge.LAST.how == "sample"
    finally:
        bridge.hotdata_query, bridge.CATALOG, bridge.ANSWERS = saved


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
