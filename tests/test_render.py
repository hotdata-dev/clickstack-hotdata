"""A column rendered at once gives what each value rendered alone gives."""
import datetime as dt
import decimal
import json
import os
import sys

os.environ.setdefault("HOTDATA_DATABASE_ID", "test")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pyarrow as pa  # noqa: E402

import bridge  # noqa: E402

T0 = dt.datetime(2026, 11, 18, 1, 2, 3, 456789)


def table():
    cols = {
        "i64": pa.array([1, None, -(2**62)], pa.int64()),
        "u64": pa.array([2**63, 0, None], pa.uint64()),
        "i32": pa.array([1, None, -5], pa.int32()),
        "f64": pa.array([1.5, float("nan"), None], pa.float64()),
        "inf": pa.array([float("inf"), -float("inf"), 2.0], pa.float64()),
        "allnull": pa.array([None, None, None], pa.float64()),
        "s": pa.array(["a", None, "ü"], pa.string()),
        "sv": pa.array(["a", None, "longer than twelve bytes"], pa.string_view()),
        "b": pa.array([True, False, None], pa.bool_()),
        "ts_s": pa.array([T0, None, T0], pa.timestamp("s")),
        "ts_ms": pa.array([T0, None, T0], pa.timestamp("ms")),
        "ts_us": pa.array([T0, None, T0], pa.timestamp("us")),
        "ts_ns": pa.array([T0, None, T0], pa.timestamp("ns")),
        "ts_utc": pa.array([T0, None, T0], pa.timestamp("ns", "UTC")),
        "d": pa.array([dt.date(2026, 1, 2), None, dt.date(1970, 1, 1)], pa.date32()),
        "dec": pa.array([decimal.Decimal("1.50"), None, decimal.Decimal("-2.25")], pa.decimal128(10, 2)),
        "list": pa.array([[1, 2], None, []], pa.list_(pa.int64())),
        "map": pa.array([[("k", "v")], None, []], pa.map_(pa.string(), pa.string())),
        "bin": pa.array([b"x", None, b"\xff"], pa.binary()),
    }
    return pa.table(cols)


def test_each_column_matches_its_values_one_by_one():
    t = table()
    for iso in (False, True):
        bridge.ISO.on = iso
        for quote64 in (True, False):
            for i, field in enumerate(t.schema):
                col = t.column(i)
                one_by_one = [bridge.json_value(v, field.type, quote64) for v in col.to_pylist()]
                at_once = bridge.json_column(col, field.type, quote64)
                assert json.dumps(at_once) == json.dumps(one_by_one), (field.name, iso, quote64, at_once, one_by_one)


def test_formats_carry_every_row():
    t = table()
    for fmt, key in (("JSON", "data"), ("JSONCompact", "data")):
        body = json.loads(bridge.render(t, fmt, {}, 0.0)[1])
        assert body["rows"] == 3 and len(body[key]) == 3
        assert [m["name"] for m in body["meta"]] == t.column_names
    assert json.loads(bridge.render(t, "JSON", {}, 0.0)[1])["data"][0]["i64"] == "1"
    lines = bridge.render(t, "JSONEachRow", {}, 0.0)[1].decode().splitlines()
    assert len(lines) == 3 and json.loads(lines[2])["s"] == "ü"
    lines = bridge.render(t, "JSONCompactEachRowWithNamesAndTypes", {}, 0.0)[1].decode().splitlines()
    assert len(lines) == 5 and json.loads(lines[0]) == t.column_names
    empty = json.loads(bridge.render(t.slice(0, 0), "JSON", {}, 0.0)[1])
    assert empty["data"] == [] and empty["rows"] == 0


def test_a_tuple_without_names_is_an_array():
    """hotdata's tuple(a, b) has fields c0, c1; ClickHouse's has none and is written as an array."""
    unnamed = pa.struct([("c0", pa.int64()), ("c1", pa.string())])
    named = pa.struct([("n", pa.int32()), ("s", pa.string())])
    t = pa.table({
        "t": pa.array([{"c0": 1, "c1": "a"}, None], unnamed),
        "named": pa.array([{"n": 1, "s": "a"}, None], named),
        "arr": pa.array([[{"c0": 2, "c1": "it's"}], []], pa.list_(unnamed)),
    })
    body = json.loads(bridge.render(t, "JSON", {"output_format_json_quote_64bit_integers": "0"}, 0.0)[1])
    assert [m["type"] for m in body["meta"]] == [
        "Tuple(Int64, String)", "Tuple(n Int32, s String)", "Array(Tuple(Int64, String))"]
    assert body["data"][0] == {"t": [1, "a"], "named": {"n": 1, "s": "a"}, "arr": [[2, "it's"]]}
    assert body["data"][1] == {"t": None, "named": None, "arr": []}
    # In text, a tuple is written in parentheses, named or not.
    first = bridge.render(t, "TabSeparated", {}, 0.0)[1].decode().splitlines()[0]
    assert first == "(1,'a')\t(1,'a')\t[(2,'it\\'s')]", first
    # A NULL inside a tuple or an array is written NULL.
    holes = pa.table({"t": pa.array([{"c0": 1, "c1": None}], unnamed), "a": pa.array([[1, None]], pa.list_(pa.int64()))})
    assert bridge.render(holes, "TabSeparated", {}, 0.0)[1].decode().splitlines()[0] == "(1,NULL)\t[1,NULL]"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
