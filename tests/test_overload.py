"""hotdata through its SDK: the query sent, a refusal as ClickHouse's overload error, and a catalog that survives it."""
import json
import os
import sys

os.environ.setdefault("HOTDATA_DATABASE_ID", "test")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pyarrow as pa  # noqa: E402

import bridge  # noqa: E402

import hotdata  # noqa: E402
from hotdata.models.rollup_usage import RollupUsage  # noqa: E402
from hotdata.query import ArrowQueryResult, ResultFailedError, ResultTooLargeError, ServerOverloadedError  # noqa: E402

bridge._SLOTS = bridge._LINE = None  # these tests do not queue; test_queue.py covers that

REFUSAL = json.dumps({"error": {"code": "OVERLOADED", "message": "server is under memory pressure; retry shortly"}})


def serve(answer):
    """hotdata's SDK answering every query with `answer`: a result, or an exception to raise."""
    asked = []

    class Queries:
        def query_arrow(self, request, **kwargs):
            asked.append(request)
            if isinstance(answer, Exception):
                raise answer
            return answer

    bridge._QUERIES = Queries()
    return asked


def refused(status, body, retry_after=None):
    e = hotdata.ApiException(status=status, reason="refused")
    e.body, e.headers = body, {} if retry_after is None else {"Retry-After": str(retry_after)}
    return e


def failure(sql="SELECT 1"):
    """The error `hotdata_query` raises for `sql`."""
    try:
        bridge.hotdata_query(sql)
    except bridge.CHError as e:
        return e
    raise AssertionError("no error")


def test_a_query_is_sent_in_clickhouses_dialect_to_the_database():
    asked = serve(ArrowQueryResult(table=pa.table({"n": [1]})))
    assert bridge.hotdata_query("SELECT 1").column(0)[0].as_py() == 1
    assert (asked[0].sql, asked[0].dialect, asked[0].database_id, asked[0].default_schema) == ("SELECT 1", "clickhouse", "test", "default")
    bridge.hotdata_query("SELECT 2", dialect=None, default_schema="s")
    assert "dialect" not in asked[1].to_dict() and asked[1].default_schema == "s"


def test_the_rollup_outcome_travels_with_the_answer():
    serve(ArrowQueryResult(table=pa.table({"n": [1]}), rollup=RollupUsage.USED))
    assert bridge.hotdata_query("SELECT 1").schema.metadata[b"hotdata.rollup"] == b"used"
    serve(ArrowQueryResult(table=pa.table({"n": [1]})))
    assert not (bridge.hotdata_query("SELECT 1").schema.metadata or {}).get(b"hotdata.rollup")


def test_a_query_still_refused_is_clickhouses_overload_error():
    """The SDK has come back as often as it was allowed, and says so."""
    serve(ServerOverloadedError(attempts=6, reason="retries exhausted", last_exc=refused(429, REFUSAL, 3.0)))
    e = failure()
    assert isinstance(e, bridge.Overloaded), "not refused"
    assert (e.status, e.code, e.name) == (503, 202, "TOO_MANY_SIMULTANEOUS_QUERIES")
    assert e.retry_after == 3.0 and "memory pressure" in str(e)


def test_an_answer_over_the_limit_names_the_setting_to_raise():
    for kind, observed, limit, setting, size in (("rows", 2_000_000, 1_000_000, "BRIDGE_RESULT_MAX_ROWS", "2000000 rows"),
                                                 ("bytes", 200 * 2**20, 64 * 2**20, "BRIDGE_RESULT_MAX_MB", "~200.0 MB")):
        serve(ResultTooLargeError(result_id="r", kind=kind, observed=observed, limit=limit))
        e = failure()
        assert (e.name, e.code, e.status) == ("TOO_MANY_ROWS_OR_BYTES", 396, 500), (e.name, e.code, e.status)
        assert setting in str(e) and size in str(e), str(e)
        assert "stream_result_arrow" not in str(e) and "max_auto_rows" not in str(e), str(e)


def test_other_errors_are_reported_as_they_are():
    serve(refused(400, json.dumps({"error": {"message": "table 'x' not found"}})))
    e = failure()
    assert not isinstance(e, bridge.Overloaded) and e.name == "UNKNOWN_IDENTIFIER" and "table 'x'" in str(e)
    for broken, name in ((refused(0, None), "NETWORK_ERROR"), (ConnectionRefusedError("refused"), "NETWORK_ERROR"),
                         (ResultFailedError(result_id="r", error_message="boom"), "UNKNOWN_EXCEPTION")):
        serve(broken)
        assert failure().name == name, (broken, failure().name)


def test_a_failed_refresh_keeps_the_listing_it_had():
    catalog = bridge.Catalog()
    tables = {("default", "t"): (pa.schema([("a", pa.int64())]), 1)}
    loads = []

    def load():
        loads.append(1)
        if len(loads) > 1:
            raise bridge.Overloaded("busy", 1.0)
        return tables

    catalog.load = load
    assert catalog.get() == tables
    catalog.loaded_at -= 60           # stale: the next get refreshes, and the refresh is refused
    assert catalog.get() == tables
    assert catalog.get() == tables and len(loads) == 2, "not retried on every request"


def test_a_first_load_that_fails_is_not_repeated_on_every_request():
    catalog = bridge.Catalog()
    loads = []

    def load():
        loads.append(1)
        raise bridge.Overloaded("busy", 1.0)

    catalog.load = load
    for _ in range(5):
        try:
            catalog.get()
            raise AssertionError("no listing was ever loaded")
        except bridge.Overloaded:
            pass
    assert len(loads) == 1, "asked once, then told the same for a few seconds"
    assert catalog.known() == {}
    catalog.retry_at = 0           # the wait is over, and hotdata has room again
    tables = {("default", "t"): (pa.schema([("a", pa.int64())]), 1)}
    catalog.load = lambda: tables
    assert catalog.get() == tables and catalog.known() == tables


def test_without_a_listing_the_query_runs_as_it_was_written():
    class Down:
        def known(self):
            return {}

    bridge.CATALOG = Down()
    sql = "SELECT count() FROM `default`.`otel_logs` WHERE TimestampTime >= fromUnixTimestamp64Milli(5001)"
    assert bridge.rewrite(sql) == sql
    assert bridge.schema_keys("default", "otel_logs", "LogAttributes") == []


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
