"""Declaring ClickStack's rollups."""
import json
import os
import sys
from datetime import datetime, timezone

os.environ.setdefault("HOTDATA_DATABASE_ID", "test")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import hotdata  # noqa: E402
import pyarrow as pa  # noqa: E402

import bridge  # noqa: E402

S = pa.string()
LOGS = pa.schema([("Timestamp", pa.timestamp("ns")), ("SeverityText", S), ("ServiceName", S), ("Body", S)])
TRACES = pa.schema([("Timestamp", pa.timestamp("ns")), ("SpanName", S), ("SpanKind", S), ("StatusCode", S),
                    ("ServiceName", S), ("Duration", pa.int64())])
OTHER = pa.schema([("Timestamp", pa.timestamp("ns")), ("Value", pa.float64())])


class Catalog:
    def get(self):
        return {("default", "otel_logs"): (LOGS, 0), ("default", "otel_traces"): (TRACES, 0),
                ("default", "otel_metrics_gauge"): (OTHER, 0)}


def test_each_clickstack_table_gets_its_shape_at_each_width():
    wanted = bridge.rollups_wanted(Catalog().get(), [15, 60])
    assert [(w["table_name"], w["bucket_width_secs"]) for w in wanted] == [
        ("otel_logs", 15), ("otel_logs", 60), ("otel_traces", 15), ("otel_traces", 60)]
    traces = wanted[2]
    assert traces["dimensions"] == ["ServiceName", "SpanName", "SpanKind", "StatusCode"]
    assert {m["kind"] for m in traces["measures"]} == {"count", "numeric", "approx_percentile"}
    assert traces["time_column"] == "Timestamp" and traces["schema_name"] == "default"


def test_declared_ones_are_left_and_a_held_table_is_retried():
    bridge.CATALOG, bridge.ROLLUP_SECS = Catalog(), [15]
    calls, waits = [], []
    held = iter([409, 409, 202])

    def call(method, path, body=None):
        calls.append((method, path, body and body["table_name"]))
        if method == "GET":
            assert path == "/v1/databases/test/rollups"
            return 200, {"rollups": [{"schema_name": "default", "table_name": "otel_logs", "bucket_width_secs": 15}]}
        assert path == "/v1/databases/test/rollups" and "database_id" not in body, "unknown fields are refused"
        return next(held), {"error": {"message": "another operation is already running"}}

    out = bridge.declare_rollups(call, sleep=waits.append)
    assert out == [("otel_logs", 15, "already declared"), ("otel_traces", 15, "declared")]
    assert [c[0] for c in calls] == ["GET", "POST", "POST", "POST"] and waits == [5, 10]


def test_no_permission_is_said_plainly():
    bridge.CATALOG = Catalog()
    out = bridge.declare_rollups(lambda *a: (403, {"error": {"message": "forbidden"}}))
    assert len(out) == 1 and "access to the database" in out[0][2]
    old = bridge.declare_rollups(lambda *a: (404, {"error": {"message": "not found"}}))
    assert "no rollup routes" in old[0][2]


def test_waiting_ends_when_every_wanted_rollup_is_ready_or_one_failed():
    bridge.CATALOG, bridge.ROLLUP_SECS = Catalog(), [15]
    row = lambda table, status: {"schema_name": "default", "table_name": table, "bucket_width_secs": 15, "status": status}  # noqa: E731
    answers = iter([[row("otel_logs", "ready"), row("otel_traces", "building")],
                    [row("otel_logs", "ready"), row("otel_traces", "ready"), row("other", "building")]])
    waits = []
    out = bridge.wait_for_rollups(lambda *a: (200, {"rollups": next(answers)}), sleep=waits.append)
    assert out == [("otel_logs", 15, "ready"), ("otel_traces", 15, "ready")] and len(waits) == 1
    failed = bridge.wait_for_rollups(lambda *a: (200, {"rollups": [row("otel_logs", "build_failed")]}), sleep=waits.append)
    assert ("otel_logs", 15, "build_failed") in failed and ("otel_traces", 15, "not declared") in failed
    # A refused listing is asked for again: it does not mean nothing is declared.
    answers = iter([(429, {"error": {"message": "busy"}}), (200, {"rollups": [row("otel_logs", "ready"), row("otel_traces", "ready")]})])
    waits = []
    out = bridge.wait_for_rollups(lambda *a: next(answers), sleep=waits.append)
    assert out == [("otel_logs", 15, "ready"), ("otel_traces", 15, "ready")] and len(waits) == 1


def test_rollups_from_hotdata_come_out_as_plain_json():
    when = datetime(2026, 11, 18, 1, 49, 13, tzinfo=timezone.utc)
    rollup = hotdata.Rollup.from_dict({
        "id": "r1", "database_id": "test", "schema_name": "default", "table_name": "otel_logs",
        "bucket_width_secs": 15, "time_column": "Timestamp", "dimensions": ["ServiceName"],
        "measures": [{"kind": "count"}], "status": "ready", "created_at": when, "updated_at": when})
    assert isinstance(rollup.created_at, datetime) and rollup.status is hotdata.RollupStatus.READY

    class Rollups:
        def list_rollups(self, database_id, **kw):
            return hotdata.ListRollupsResponse(rollups=[rollup])

        def declare_rollup(self, database_id, request, **kw):
            return hotdata.RollupBuildResponse(rollup=rollup, job_id="j1")

    bridge._ROLLUPS = Rollups()
    status, listing = bridge._hotdata_json("GET", "/v1/databases/test/rollups")
    assert status == 200
    status, declared = bridge._hotdata_json("POST", "/v1/databases/test/rollups", {
        "schema_name": "default", "table_name": "otel_logs", "bucket_width_secs": 15,
        "time_column": "Timestamp", "dimensions": [], "measures": [{"kind": "count"}]})
    assert status == 201
    for got in (listing["rollups"][0], declared["rollup"]):
        json.dumps(got)
        assert got["status"] == "ready" and type(got["status"]) is str
        assert (got["schema_name"], got["table_name"], got["bucket_width_secs"]) == ("default", "otel_logs", 15)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
