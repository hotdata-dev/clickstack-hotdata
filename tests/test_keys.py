"""Listing a map column's keys from the kept list."""
import os
import sys

os.environ.setdefault("HOTDATA_DATABASE_ID", "test")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pyarrow as pa  # noqa: E402

import bridge  # noqa: E402

SQL = ("WITH sampledKeys as ( SELECT getSubcolumn(`LogAttributes`, 'keys') AS keys FROM `default`.`otel_logs` "
       "WHERE (TimestampTime >= fromUnixTimestamp64Milli(1794962953000) AND TimestampTime <= fromUnixTimestamp64Milli({end})) "
       "LIMIT 3000000 ) SELECT groupUniqArrayArray(1000)(keys) as keysArr FROM sampledKeys")
MAP = pa.map_(pa.string(), pa.string())


class Catalog:
    def __init__(self, names):
        fields = [pa.field("LogAttributes", MAP), pa.field("Body", pa.string())] + [pa.field(n, pa.string()) for n in names]
        self.tables = {("default", "otel_logs"): (pa.schema(fields), 0)}

    def get(self):
        return self.tables

    known = get


def answer_of(keys):
    return lambda: pa.table({"keysArr": pa.array([keys], pa.list_(pa.string()))})


def setup(names):
    bridge.CATALOG = Catalog(names)
    bridge._KEYS.clear()
    bridge.LAST.how = None


def test_the_tables_key_columns_and_the_sample_are_one_list():
    setup(["LogAttributes.op", "LogAttributes.user.id", "ResourceAttributes.host.name"])
    out = bridge.map_keys(SQL.format(end=1794966553000), answer_of(["user.id", "late.key"]))
    assert out.column_names == ["keysArr"]
    assert out.column(0)[0].as_py() == ["op", "user.id", "late.key"]


def test_the_list_is_served_for_a_range_no_longer_until_it_expires():
    setup(["LogAttributes.op"])
    runs = []

    def run():
        runs.append(1)
        return answer_of(["x"])()

    start = 1794962953000
    first = bridge.map_keys(SQL.format(end=start + 3_600_000), run)
    again = bridge.map_keys(SQL.format(end=start + 600_000), run)  # shorter: served
    assert first == again and len(runs) == 1 and bridge.LAST.how == "keys"
    key = next(iter(bridge._KEYS))
    bridge._KEYS[key] = (0,) + bridge._KEYS[key][1:]
    bridge.map_keys(SQL.format(end=start + 3_600_000), run)
    assert len(runs) == 2


def test_a_longer_range_is_scanned_and_adds_its_keys():
    setup([])
    start = 1794962953000
    short = bridge.map_keys(SQL.format(end=start + 900_000), answer_of(["a"]))
    day = bridge.map_keys(SQL.format(end=start + 86_400_000), answer_of(["b"]))
    assert short.column(0)[0].as_py() == ["a"] and day.column(0)[0].as_py() == ["a", "b"]
    # And the day's list now answers the short range.
    assert bridge.map_keys(SQL.format(end=start + 900_000), None).column(0)[0].as_py() == ["a", "b"]


def test_an_empty_scan_is_a_list_not_null_and_is_not_kept():
    setup([])
    empty = lambda: pa.table({"keysArr": pa.array([None], pa.list_(pa.string()))})  # noqa: E731
    out = bridge.map_keys(SQL.format(end=1794962953001), empty)
    assert out.column(0)[0].as_py() == [] and not bridge._KEYS
    # The next asker scans, and finds what the empty range could not.
    assert bridge.map_keys(SQL.format(end=1794962953001), answer_of(["late"])).column(0)[0].as_py() == ["late"]


def test_a_query_with_another_filter_or_limit_is_not_answered_from_the_list():
    setup([])
    plain = SQL.format(end=1794966553000)
    bridge.map_keys(plain, answer_of(["a", "b", "c"]))
    filtered = plain.replace(" LIMIT 3000000", " AND ServiceName = 'x' LIMIT 3000000")
    assert bridge.map_keys(filtered, None) is None, "runs as it is"
    # Another limit is another list: two keys kept for limit 2 do not cap a limit of 1000.
    two = plain.replace("groupUniqArrayArray(1000)", "groupUniqArrayArray(2)")
    assert bridge.map_keys(two, answer_of(["a", "b"])).column(0)[0].as_py() == ["a", "b"]
    assert bridge.map_keys(plain, None).column(0)[0].as_py() == ["a", "b", "c"]


def test_scans_of_one_list_run_one_at_a_time():
    import threading
    import time
    setup([])
    runs, gate = [], threading.Event()

    def run():
        runs.append(1)
        gate.wait()
        return answer_of(["k"])()

    threads = [threading.Thread(target=bridge.map_keys, args=(SQL.format(end=1794966553000), run)) for _ in range(6)]
    for t in threads:
        t.start()
    time.sleep(0.2)
    gate.set()
    for t in threads:
        t.join()
    assert len(runs) == 1


def test_other_queries_are_not_touched():
    setup([])
    assert bridge.map_keys("SELECT count() FROM `default`.`otel_logs`", None) is None
    bridge.KEYS_SECS, kept = 0, bridge.KEYS_SECS
    try:
        assert bridge.map_keys(SQL.format(end=1794962953001), None) is None
    finally:
        bridge.KEYS_SECS = kept


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
