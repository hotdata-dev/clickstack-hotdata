"""ClickStack's queries on system.*, answered from the catalog."""
import os
import sys

os.environ.setdefault("HOTDATA_DATABASE_ID", "test")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pyarrow as pa  # noqa: E402

import bridge  # noqa: E402

S = pa.string()
TABLES = {("default", "otel_logs"): (pa.schema([("Timestamp", pa.timestamp("ns", "UTC")), ("ServiceName", S), ("Body", S)]), 1000),
          ("default", "otel_traces"): (pa.schema([("Timestamp", pa.timestamp("ns", "UTC")), ("ServiceName", S)]), 2500),
          ("other", "events"): (pa.schema([("id", pa.int64()), ("name", S)]), 5)}


class Catalog:
    def get(self):
        return TABLES

    known = get


def ask(sql):
    bridge.CATALOG = Catalog()
    return bridge.answer(sql, {})


def rows(sql):
    return ask(sql).to_pylist()


def refused(sql):
    try:
        ask(sql)
    except bridge.CHError as e:
        return e
    raise AssertionError(f"answered: {sql}")


def test_settings_and_engines():
    t = ask("SELECT name, value FROM system.settings")
    assert t.schema.names == ["name", "value"] and t.num_rows == 7
    assert rows("SELECT name, value FROM system.settings WHERE name = 'max_execution_time'") == [
        {"name": "max_execution_time", "value": "0"}]
    assert rows("SELECT name, value FROM system.settings WHERE name = 'enable_full_text_index'") == []
    assert len(rows("SELECT name, value FROM system.settings LIMIT 2")) == 2
    assert rows("SELECT name, value FROM system.merge_tree_settings") == []
    t = ask("SELECT count() > 0 AS is_cloud FROM system.table_engines WHERE name = 'SharedMergeTree'")
    assert t.schema.types == [pa.bool_()] and t.to_pylist() == [{"is_cloud": False}]
    assert rows("SELECT count() > 0 AS is_cloud FROM system.table_engines WHERE name = 'MergeTree'") == [{"is_cloud": True}]


def test_a_table_row():
    t = ask("SELECT * FROM system.tables WHERE database = 'default' AND name = 'otel_traces' LIMIT 1")
    assert t.schema.names[:5] == ["database", "name", "table", "uuid", "engine"] and t.num_columns == 25
    (r,) = t.to_pylist()
    assert (r["database"], r["name"], r["engine"], r["total_rows"]) == ("default", "otel_traces", "MergeTree", 2500)
    assert r["sorting_key"] == "ServiceName, Timestamp"
    assert r["create_table_query"] == ("CREATE TABLE default.otel_traces (`Timestamp` DateTime64(9), `ServiceName` String) "
                                       "ENGINE = MergeTree ORDER BY (ServiceName, Timestamp)")
    assert rows("SELECT * FROM system.tables WHERE database = 'other' AND name = 'events' LIMIT 1")[0]["total_rows"] == 5
    assert rows("SELECT * FROM system.tables WHERE database = 'system' AND name = 'tables' LIMIT 1") == []
    assert rows("SELECT * FROM system.tables WHERE database = 'default' AND name = 'nope' LIMIT 1") == []


def test_data_skipping_indices_are_aliased_and_empty():
    t = ask("SELECT name, type, type_full as typeFull, expr as expression, granularity "
            "FROM system.data_skipping_indices WHERE database = 'default' AND table = 'otel_logs'")
    assert t.schema.names == ["name", "type", "typeFull", "expression", "granularity"]
    assert t.schema.types == [S, S, S, S, pa.uint64()] and t.num_rows == 0


def test_total_rows_of_several_tables():
    t = ask("SELECT sum(total_rows) as total_rows FROM `system`.`tables` WHERE ((table = 'otel_logs' AND database = 'default') "
            "OR (table = 'otel_traces' AND database = 'default') OR (table = '' AND database = 'default'))")
    assert t.schema.names == ["total_rows"] and t.schema.types == [pa.decimal128(20, 0)]
    assert str(t.column(0)[0]) == "3500"
    # No table matches: ClickHouse's sum is 0, not NULL.
    assert str(ask("SELECT sum(total_rows) as n FROM system.tables WHERE (table = 'x' AND database = 'default')").column(0)[0]) == "0"


def test_show():
    assert rows("SHOW DATABASES") == [{"name": "default"}, {"name": "other"}, {"name": "system"}]
    assert rows("SHOW TABLES FROM default") == [{"name": "otel_logs"}, {"name": "otel_traces"}]
    assert rows("SHOW TABLES") == rows("SHOW TABLES FROM default")
    assert rows("SHOW TABLES FROM other") == [{"name": "events"}]
    assert rows("SHOW TABLES FROM nope") == []
    assert rows("SELECT name FROM system.tables WHERE database='default'") == rows("SHOW TABLES")


def test_columns_and_other_filters():
    assert rows("SELECT name, type FROM system.columns WHERE database = 'other' AND table = 'events'") == [
        {"name": "id", "type": "Int64"}, {"name": "name", "type": "String"}]
    assert [r["name"] for r in rows("SELECT * FROM system.columns WHERE table = 'otel_traces'")] == ["Timestamp", "ServiceName"]


def test_quoting_whitespace_and_cluster_make_no_difference():
    want = rows("SELECT * FROM system.tables WHERE database = 'default' AND name = 'otel_logs' LIMIT 1")
    assert len(want) == 1
    for sql in ("SELECT * FROM `system`.`tables` WHERE `database` = 'default' AND `name` = 'otel_logs' LIMIT 1",
                'SELECT * FROM "system"."tables" WHERE "database" = \'default\' AND "name" = \'otel_logs\' LIMIT 1',
                "select  *\n  from system . tables\nwhere database='default'  and name = 'otel_logs'  limit 1",
                "SELECT * FROM cluster('default', system.tables) WHERE database = 'default' AND name = 'otel_logs' LIMIT 1",
                "SELECT * FROM cluster( 'c' , `system`.`tables` ) WHERE database = 'default' AND name = 'otel_logs' LIMIT 1;"):
        got = rows(sql)
        assert got and got[0]["uuid"] == want[0]["uuid"], sql
    assert rows("SELECT name, value FROM cluster('default', system.settings)") == rows("SELECT name, value FROM system.settings")
    # A string that looks like SQL is a value, not syntax.
    assert rows("SELECT name FROM system.tables WHERE database = 'default' AND name = 'a  AND  b'") == []


def test_or_groups_follow_sql_precedence():
    q = "SELECT name FROM system.tables WHERE "
    got = rows(q + "database = 'other' OR database = 'default' AND name = 'otel_logs'")
    assert sorted(r["name"] for r in got) == ["events", "otel_logs"]
    assert rows(q + "((database = 'other') OR (database = 'default' AND name = 'otel_traces'))") == [
        {"name": "otel_traces"}, {"name": "events"}]
    # (a OR b) AND c would read wrong with the parentheses ignored.
    refused(q + "(database = 'other' OR database = 'default') AND name = 'otel_logs'")
    refused(q + "((database = 'other')")


def test_other_system_queries_are_refused_by_name():
    for sql in ("SELECT name, value FROM system.settings ORDER BY name",
                "SELECT count() FROM system.tables",
                "SELECT name FROM system.tables WHERE name LIKE 'otel%'",
                "SELECT name FROM system.tables WHERE nope = 'x'",
                "SELECT a.name FROM system.tables a JOIN system.columns b ON a.name = b.table",
                "SELECT sum(name) AS n FROM system.tables",
                "SELECT nope FROM system.tables"):
        e = refused(sql)
        assert (e.code, e.name, e.status) == (48, "NOT_IMPLEMENTED", 400), sql
        assert "system" in str(e) and sql[:40] in str(e)
    e = refused("SELECT * FROM system.nonexistent")
    assert (e.code, e.name) == (60, "UNKNOWN_TABLE")


def test_shapes_that_would_answer_wrong_are_refused():
    for sql in ("SELECT sum(total_rows) AS n FROM system.tables LIMIT 1",
                "SELECT count() > 0 AS a FROM system.tables LIMIT 1",
                "SELECT name FROM system.tables WHERE is_temporary = '0'"):
        try:
            bridge.run_system_query(sql)
            raise AssertionError("answered: " + sql)
        except bridge.CHError as e:
            assert e.name == "NOT_IMPLEMENTED", (sql, e.name)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
