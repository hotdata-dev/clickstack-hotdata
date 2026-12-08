"""Rewrites the bridge makes to ClickStack's SQL. Run: python -m pytest tests (or python tests/test_rewrites.py)."""
import os
import sys

os.environ.setdefault("HOTDATA_DATABASE_ID", "test")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bridge  # noqa: E402

F = "fromUnixTimestamp64Milli"


def test_bounds_move_to_whole_seconds():
    r = bridge.rewrite_timestamp_time
    # On a second: >= and < keep the bound, > and <= take the next second.
    assert r(f"TimestampTime >= {F}(5000)") == f"Timestamp >= {F}(5000)"
    assert r(f"TimestampTime < {F}(5000)") == f"Timestamp < {F}(5000)"
    assert r(f"TimestampTime > {F}(5000)") == f"Timestamp >= {F}(6000)"
    assert r(f"TimestampTime <= {F}(5000)") == f"Timestamp < {F}(6000)"
    # Inside a second.
    assert r(f"TimestampTime >= {F}(5001)") == f"Timestamp >= {F}(6000)"
    assert r(f"TimestampTime < {F}(5001)") == f"Timestamp < {F}(6000)"
    assert r(f"TimestampTime > {F}(5999)") == f"Timestamp >= {F}(6000)"
    assert r(f"TimestampTime <= {F}(5999)") == f"Timestamp < {F}(6000)"


def test_each_bound_keeps_the_same_rows():
    """Against the definition: TimestampTime is Timestamp cut to its second."""
    import re
    for bound in (4999, 5000, 5001, 5999, 6000):
        for op in (">=", ">", "<", "<="):
            new_op, at = re.match(rf"Timestamp (\S+) {F}\((\d+)\)", bridge.rewrite_timestamp_time(
                f"TimestampTime {op} {F}({bound})")).groups()
            for ts in range(3000, 8001, 7):  # a log's time in ms
                seconds = ts // 1000 * 1000
                before = {">=": seconds >= bound, ">": seconds > bound, "<": seconds < bound, "<=": seconds <= bound}[op]
                after = ts >= int(at) if new_op == ">=" else ts < int(at)
                assert before == after, (op, bound, ts)


def test_clickstack_histogram():
    sql = ("SELECT count(),SeverityText,toStartOfInterval(toDateTime(TimestampTime), INTERVAL 1 minute) AS `b` "
           f"FROM `default`.`otel_logs` WHERE (TimestampTime >= {F}(1794962953000) AND `TimestampTime` < {F}(1794965640000)) "
           "GROUP BY SeverityText,toStartOfInterval(toDateTime(TimestampTime), INTERVAL 1 minute) AS `b`")
    out = bridge.rewrite_timestamp_time(sql)
    assert "TimestampTime" not in out
    assert f"Timestamp >= {F}(1794962953000) AND Timestamp < {F}(1794965640000)" in out
    assert out.count("toDateTime(Timestamp)") == 2


def test_only_the_column_itself_outside_strings():
    r = bridge.rewrite_timestamp_time
    for sql in (f"SELECT 1 FROM t WHERE ObservedTimestampTime >= {F}(5001)",
                f"SELECT 1 FROM t WHERE x.TimestampTime >= {F}(5001)",
                f"SELECT 1 FROM t WHERE TimestampTimeUtc >= {F}(5001)",
                f"SELECT 1 FROM t WHERE Body = 'TimestampTime >= {F}(5001)'",
                "SELECT 1 FROM t WHERE Body = 'toDateTime(TimestampTime)'"):
        assert r(sql) == sql, sql
    mixed = f"SELECT 1 FROM t WHERE Body = 'TimestampTime' AND TimestampTime >= {F}(5001) AND s = 'it''s'"
    assert r(mixed) == f"SELECT 1 FROM t WHERE Body = 'TimestampTime' AND Timestamp >= {F}(6000) AND s = 'it''s'"


def test_only_a_query_on_one_table_that_has_both_columns_is_rewritten():
    import pyarrow as pa

    class Catalog:
        def get(self):
            both = pa.schema([("Timestamp", pa.timestamp("ns")), ("TimestampTime", pa.timestamp("s"))])
            only = pa.schema([("TimestampTime", pa.timestamp("s"))])
            return {("default", "otel_logs"): (both, 0), ("default", "legacy"): (only, 0), ("default", "otel_traces"): (both, 0)}

        known = get

    bridge.CATALOG = Catalog()
    one = f"SELECT count() FROM `default`.`otel_logs` WHERE TimestampTime >= {F}(5001)"
    assert bridge.rewrite(one) == f"SELECT count() FROM `default`.`otel_logs` WHERE Timestamp >= {F}(6000)"
    legacy = f"SELECT count() FROM default.legacy WHERE TimestampTime >= {F}(5001)"
    assert bridge.rewrite(legacy) == legacy
    # A CTE on one table and the main query on another: a bare name could be either's.
    two = (f"WITH a AS (SELECT 1 FROM default.otel_traces) SELECT count() FROM default.legacy "
           f"WHERE TimestampTime >= {F}(5001)")
    assert bridge.rewrite(two) == two
    joined = f"SELECT 1 FROM default.otel_logs l JOIN default.legacy g ON 1=1 WHERE TimestampTime >= {F}(5001)"
    assert bridge.rewrite(joined) == joined
    # A table named only inside a string does not count as a second table.
    quoted = f"SELECT count() FROM default.otel_logs WHERE Body = 'FROM default.legacy' AND TimestampTime >= {F}(5001)"
    assert f"Timestamp >= {F}(6000)" in bridge.rewrite(quoted)


def test_other_uses_are_left():
    sql = "SELECT Timestamp,TimestampTime FROM t WHERE TimestampTime >= now() ORDER BY (TimestampTime, Timestamp) DESC"
    assert bridge.rewrite_timestamp_time(sql) == sql


def test_snapping_widens_an_aggregates_range_to_whole_buckets():
    snap = bridge.snap_window
    sql = f"SELECT count() FROM t WHERE (Timestamp >= {F}(1794944953000) AND Timestamp <= {F}(1794966553000)) GROUP BY SpanName"
    out = snap(sql, 15)
    assert f"Timestamp >= {F}(1794944940000) AND Timestamp < {F}(1794966555000)" in out
    # Already on bucket edges: >= stays, < stays, <= takes the bucket that holds its instant.
    assert snap(f"SELECT 1 FROM t WHERE Timestamp >= {F}(30000) AND Timestamp < {F}(60000) GROUP BY a", 15) == \
        f"SELECT 1 FROM t WHERE Timestamp >= {F}(30000) AND Timestamp < {F}(60000) GROUP BY a"
    assert f"Timestamp < {F}(75000)" in snap(f"SELECT 1 FROM t WHERE Timestamp > {F}(30001) AND Timestamp <= {F}(60000) GROUP BY a", 15)
    assert f"Timestamp >= {F}(30000)" in snap(f"SELECT 1 FROM t WHERE Timestamp > {F}(30001) AND Timestamp <= {F}(60000) GROUP BY a", 15)


def test_snapping_leaves_rows_and_open_ranges():
    snap = bridge.snap_window
    rows = f"SELECT Timestamp,Body FROM t WHERE Timestamp >= {F}(1001) AND Timestamp <= {F}(9001) ORDER BY Timestamp LIMIT 200"
    assert snap(rows, 15) == rows
    open_ended = f"SELECT count() FROM t WHERE Timestamp >= {F}(1001) GROUP BY a"
    assert snap(open_ended, 15) == open_ended
    other = f"SELECT count() FROM t WHERE TimestampTime >= {F}(1001) AND s.Timestamp < {F}(9001) GROUP BY a"
    assert snap(other, 15) == other


def test_clickstacks_word_search_becomes_has_tokens():
    r = bridge.rewrite_has_token
    assert r("SELECT 1 FROM t WHERE ((hasToken(lower(Body), lower('checkout'))))") == \
        "SELECT 1 FROM t WHERE ((has_tokens(Body, 'checkout')))"
    assert r("WHERE hasToken(lower(`Body`), lower('Timeout')) AND hasToken(lower(l.Body), 'x9')") == \
        "WHERE has_tokens(`Body`, 'timeout') AND has_tokens(l.Body, 'x9')"
    assert r("WHERE hasTokenCaseInsensitive(Body, 'Error')") == "WHERE has_tokens(Body, 'error')"
    # Left as they are: a case-sensitive test, a phrase, a word that is not plain ASCII, a column expression.
    for sql in ("WHERE hasToken(Body, 'Checkout')", "WHERE hasToken(lower(Body), lower('check out'))",
                "WHERE hasToken(lower(Body), lower('caf\u00e9'))", "WHERE hasToken(lower(Body), 'Mixed')",
                "WHERE hasToken(lower(concat(a, b)), lower('x'))", "WHERE hasToken(lower(Body), lower(word))"):
        assert r(sql) == sql, sql


def test_a_columns_values_are_listed_from_its_groups():
    r = bridge.rewrite_uniq_values
    where = f"WHERE (Timestamp >= {F}(1000) AND Timestamp <= {F}(9000))"
    assert r(f"SELECT groupUniqArray(10000)(ServiceName) AS param0 FROM `default`.`otel_traces` {where} ") == (
        f"SELECT groupUniqArray(10000)(ServiceName) AS param0 FROM "
        f"(SELECT ServiceName, count() AS bridge_rows FROM `default`.`otel_traces` {where} GROUP BY ServiceName)")
    # A word of SQL inside a string is not a clause.
    quoted = "SELECT groupUniqArray(5)(SpanName) AS v FROM default.otel_traces WHERE ServiceName = 'limit order by'"
    assert "GROUP BY SpanName" in r(quoted)
    # Anything else is left: two columns, a sample, a clause after the WHERE, no WHERE, a map value.
    for sql in (
        f"SELECT groupUniqArray(20)(a) AS a, groupUniqArray(20)(b) AS b FROM default.t {where}",
        "SELECT groupUniqArray(20)(param0) AS param0 FROM `sampledData`",
        f"SELECT groupUniqArray(20)(a) AS a FROM default.t {where} LIMIT 5",
        f"SELECT groupUniqArray(20)(a) AS a FROM default.t {where} GROUP BY b",
        "SELECT groupUniqArray(20)(a) AS a FROM default.t WHERE x IN (SELECT x FROM default.u)",
        "SELECT groupUniqArray(20)(a) AS a FROM default.t",
        f"SELECT groupUniqArray(20)(m['k']) AS a FROM default.t {where}",
    ):
        assert r(sql) == sql, sql


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
