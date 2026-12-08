"""ClickHouse query parameters, `{name:Type}`, filled by the bridge. Run: python tests/test_params.py."""
import os
import sys

os.environ.setdefault("HOTDATA_DATABASE_ID", "test")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import bridge  # noqa: E402


def fill(sql, **params):
    return bridge.substitute_params(sql, params)


def refused(typ, value):
    try:
        got = fill("SELECT {v:" + typ + "}", v=value)
    except bridge.CHError as e:
        return e
    raise AssertionError(f"{typ} took {value!r}: {got}")


def test_numbers_and_strings_are_written_as_before():
    # What ClickStack sends: integers for times, strings for names.
    assert fill("SELECT fromUnixTimestamp64Milli({t:Int64}), {n:UInt32}, {f:Float64}, {d:Decimal(10, 2)}",
                t="1763500000000", n="5", f="1e3", d="-1.259") == \
        "SELECT fromUnixTimestamp64Milli(1763500000000), 5, 1e3, CAST('-1.259' AS Decimal(10, 2))"
    assert fill("SELECT {s:String}, {l:LowCardinality(String)}", s="it's", l="plain") == r"SELECT 'it\'s', 'plain'"
    # A negative number is parenthesised: `a--5` would start a comment.
    assert fill("SELECT a-{n:Int64}, a - {f:Float64} FROM t WHERE k = 'x'", n="-5", f="-1.5") == \
        "SELECT a-(-5), a - (-1.5) FROM t WHERE k = 'x'"
    assert fill("SELECT {b:Bool}, {c:Bool}", b="TRUE", c="0") == "SELECT true, false"
    assert fill("SELECT * FROM {db:Identifier}.t", db="a`b") == "SELECT * FROM `a``b`.t"


def test_a_date_or_time_is_cast_to_its_type():
    assert fill("SELECT {a:DateTime} - INTERVAL 7 DAY, {b:Date}, {c:DateTime64(3)}, {d:Nullable(DateTime)}",
                a="2025-11-18 00:00:00", b="2025-11-18", c="2025-11-18 00:00:00.123", d="2025-11-18 01:00:00") == (
        "SELECT CAST('2025-11-18 00:00:00' AS DateTime) - INTERVAL 7 DAY, CAST('2025-11-18' AS Date), "
        "CAST('2025-11-18 00:00:00.123' AS DateTime64(3)), CAST('2025-11-18 01:00:00' AS DateTime)")
    # Seconds since the epoch, and a UUID.
    assert fill("SELECT {a:DateTime}, {u:UUID}", a="1763500000", u="00000000-0000-7000-8000-000000000001") == \
        "SELECT CAST(1763500000 AS DateTime), CAST('00000000-0000-7000-8000-000000000001' AS UUID)"
    assert fill("SELECT {f:Float64}", f="nan") == "SELECT CAST('nan' AS Float64)"


def test_a_string_value_is_unescaped_then_quoted():
    # ClickHouse reads the value escaped: \t is a tab, \' a quote.
    assert fill("SELECT {s:String}", s=r"a\tb\'c\\d") == "SELECT 'a\tb\\'c\\\\d'"
    assert fill("SELECT {s:String}", s=r"\x41\q") == r"SELECT 'A\\q'"
    # Whatever it holds, it stays inside the quotes.
    assert fill("SELECT {s:String}", s="' OR 1 = 1 --") == r"SELECT '\' OR 1 = 1 --'"
    assert fill("SELECT {s:String}", s="x\\' OR 1 = 1 --") == r"SELECT 'x\' OR 1 = 1 --'"
    assert refused("String", "ab\\").name == "CANNOT_PARSE_ESCAPE_SEQUENCE"


def test_null():
    assert fill("SELECT {a:Nullable(String)}, {b:Nullable(Int64)}, {c:LowCardinality(Nullable(String))}",
                a="\\N", b="\\N", c="\\N") == "SELECT NULL, NULL, NULL"
    # ClickHouse reads it as the empty string for a String that is not Nullable.
    assert fill("SELECT {a:String}, {b:LowCardinality(String)}", a="\\N", b="\\N") == "SELECT '', ''"


def test_a_number_must_be_a_number():
    for typ, value in [("UInt32", "1 OR 1=1"), ("Int64", "5.0"), ("Int64", " 5"), ("UInt32", "+5"), ("UInt8", "-1"),
                       ("Int64", "1; DROP TABLE t"), ("Float64", "1 OR 1"), ("Float64", "1e"), ("Float64", ""),
                       ("Decimal(10, 2)", "1e3"), ("Decimal(10, 2)", "1,5"), ("Bool", "yes")]:
        e = refused(typ, value)
        assert (e.code, e.name, e.status) == (457, "BAD_QUERY_PARAMETER", 400), (typ, value)
        assert "query parameter 'v'" in str(e)


def test_an_array_holds_only_literals():
    assert fill("SELECT has({a:Array(String)}, s), {n:Array(UInt32)}, {e:Array(String)}, {t:Tuple(String, Int64)}",
                a="['a', 'b\\'c', 'x, y']", n="[1,2]", e="[]", t="('a', -1)") == \
        "SELECT has(['a', 'b\\'c', 'x, y'], s), [1,2], [], ('a', -1)"
    assert fill("SELECT {m:Map(String, Int64)}, {x:Array(Nullable(Float64))}", m="{'a': 1}", x="[1.5, NULL, nan]") == \
        "SELECT {'a': 1}, [1.5, NULL, nan]"
    for value in ["[now()]", "['a'] UNION ALL SELECT 1", "[a, b]", "[(SELECT 1)]", "['a'] -- x", "[1]; DROP TABLE t",
                  "['a' || 'b']", "[1 + 1]", "['unclosed]"]:
        assert refused("Array(String)", value).name == "BAD_QUERY_PARAMETER", value


def test_a_parameter_without_a_value():
    try:
        fill("SELECT {a:String}, {b:Int64}", b="1")
    except bridge.CHError as e:
        assert (e.code, e.name) == (456, "UNKNOWN_QUERY_PARAMETER")
    else:
        raise AssertionError("a missing value was accepted")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
