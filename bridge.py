"""A ClickHouse HTTP endpoint backed by hotdata — a prototype.

ClickStack (and any ClickHouse HTTP client) points at this server as if it
were ClickHouse. Each request is answered one of three ways:

  * Data queries go to hotdata's /v1/query, through its Python SDK, with
    "dialect": "clickhouse"; the server translates them. Results
    come back as Arrow, whose schema gives the ClickHouse column types the
    JSON formats report.
  * Queries on `system.*` (and DESCRIBE / SHOW / version()) are answered here:
    system tables are built from the hotdata database's schemas, and a regex
    per query shape ClickStack sends picks the rows and columns. Any other
    query on system.* is refused as NOT_IMPLEMENTED.
  * The answer is written in the requested ClickHouse format: JSON,
    JSONEachRow, JSONCompact*, TabSeparated*.

Environment:
  HOTDATA_URL           hotdata API base (default http://localhost:3000)
  HOTDATA_DATABASE_ID   the hotdata database to serve (required)
  HOTDATA_API_KEY       bearer token, if the API needs one
  HOTDATA_WORKSPACE     workspace id, when the API is reached through hotdata's gateway
  BRIDGE_PORT           default 8123
  BRIDGE_LOG            JSONL request log (default ./bridge.log.jsonl)
"""
import collections
import contextlib
import datetime as dt
import decimal
import email.parser
import email.policy
import json
import math
import os
import random
import re
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import hotdata
import pyarrow as pa
import pyarrow.compute as pc
import urllib3
from hotdata.query import ResultError, ResultTooLargeError, RetryPolicy, ServerOverloadedError

HOTDATA_URL = os.environ.get("HOTDATA_URL", "http://localhost:3000").rstrip("/")
DATABASE_ID = os.environ["HOTDATA_DATABASE_ID"]
API_KEY = os.environ.get("HOTDATA_API_KEY") or None  # empty (e.g. from compose) means no key
WORKSPACE = os.environ.get("HOTDATA_WORKSPACE")


def port_from_env(value, default=8123):
    """BRIDGE_PORT as a number. Kubernetes sets BRIDGE_PORT=tcp://ip:port in every pod of a namespace that has a
    Service named "bridge"; that is not a port, so the default is used."""
    try:
        return int(value)
    except ValueError:
        print("ignoring BRIDGE_PORT=%r (not a number); listening on %d" % (value, default), file=sys.stderr)
        return default


PORT = port_from_env(os.environ.get("BRIDGE_PORT", "8123"))
LOG_PATH = os.environ.get("BRIDGE_LOG", "bridge.log.jsonl")
VERSION = "25.3.1.1"
TEXT_PLAIN = "text/plain; charset=UTF-8"
LOG_LOCK = threading.Lock()


class CHError(Exception):
    """An error reported to the client in ClickHouse's own shape."""

    def __init__(self, message, code=0, name="UNKNOWN_EXCEPTION", status=500):
        super().__init__(message)
        self.code, self.name, self.status = code, name, status


# ---------------------------------------------------------------------------
# Request parsing
# ---------------------------------------------------------------------------

def parse_request(handler):
    """-> (sql, params, url_args). ClickHouse takes the query from the `query`
    URL argument, the body, or both (concatenated); with multipart bodies the
    query and `param_*` values are form fields."""
    parsed = urllib.parse.urlsplit(handler.path)
    url_args = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}
    length = int(handler.headers.get("Content-Length") or 0)
    body = handler.rfile.read(length) if length else b""
    ctype = handler.headers.get("Content-Type", "")
    params = {k[len("param_"):]: v for k, v in url_args.items() if k.startswith("param_")}
    parts = []
    if url_args.get("query"):
        parts.append(url_args["query"])
    if ctype.startswith("multipart/form-data"):
        msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + body)
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            value = part.get_payload(decode=True).decode()
            if name == "query":
                parts.append(value)
            elif name and name.startswith("param_"):
                params[name[len("param_"):]] = value
    elif body:
        parts.append(body.decode())
    return "\n".join(parts).strip(), params, url_args


PLACEHOLDER = re.compile(r"\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*:\s*([^{}]+?)\s*\}")

# What ClickHouse reads for a numeric parameter: the whole value, or nothing.
INTEGER = re.compile(r"-?[0-9]+\Z")
NUMBER = re.compile(r"-?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?\Z")
# One token of an Array, Tuple or Map value: a quoted string, a number, a
# keyword, or punctuation. A value made only of these holds only literals.
COMPOUND_TOKEN = re.compile(
    r"\s+|'(?:[^'\\]|\\.)*'|-?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?|"
    r"(?:NULL|null|true|false|nan|inf)\b|[\[\](){},:]")
ESCAPES = {"b": "\b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "0": "\0", "a": "\a", "v": "\v",
           "\\": "\\", "'": "'", '"': '"'}
# Types whose value is text that the SQL must be told the type of.
CAST_TYPES = ("Date", "Date32", "DateTime", "DateTime64", "UUID")


def bad_parameter(name, value, typ, why):
    return CHError(f"Value {value} cannot be parsed as {typ} for query parameter '{name}': {why}",
                   457, "BAD_QUERY_PARAMETER", 400)


def unescape(name, value, typ):
    """The text of a String value. ClickHouse reads it escaped, as a TSV cell:
    `\\t` is a tab, `\\'` a quote, and an escape it does not know stays as written."""
    out, i = [], 0
    while i < len(value):
        c = value[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        if i + 1 == len(value):
            raise CHError(f"Cannot parse escape sequence: value {value} cannot be parsed as {typ} "
                          f"for query parameter '{name}'", 25, "CANNOT_PARSE_ESCAPE_SEQUENCE", 400)
        n = value[i + 1]
        if n == "x" and re.match(r"[0-9a-fA-F]{2}", value[i + 2:i + 4]):
            out.append(chr(int(value[i + 2:i + 4], 16)))
            i += 4
            continue
        out.append(ESCAPES.get(n, "\\" + n))
        i += 2
    return "".join(out)


def quoted(text):
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def only_literals(value):
    """Whether an Array, Tuple or Map value is made of literals alone: no
    name, call, operator or comment can be among COMPOUND_TOKEN's tokens."""
    at = 0
    while at < len(value):
        m = COMPOUND_TOKEN.match(value, at)
        if not m:
            return False
        at = m.end()
    return True


def number_text(value):
    """A number as SQL. A negative one goes in parentheses: after a minus sign,
    as in `a-{n:Int64}`, `--5` would start a comment and hide the rest of the line."""
    return f"({value})" if value.startswith("-") else value


def substitute_params(sql, params):
    """Fill ClickHouse `{name:Type}` placeholders with SQL literals of that type.

    The bridge reads the filled-in SQL for its own rewrites and answers, so it
    fills the values itself. A value must be what ClickHouse reads for the
    type, whole: a number is checked to be a number and an Array to hold only
    literals, so no value can add SQL of its own. A date, time, UUID or
    Decimal is cast to its type, as ClickHouse types a parameter:
    `{t:DateTime} - INTERVAL 7 DAY` then subtracts from a time, not from text.
    An integer or float is written as the number it is."""
    def literal(m):
        name, typ = m.group(1), m.group(2).strip()
        if name not in params:
            raise CHError(f"Substitution `{name}` is not set", 456, "UNKNOWN_QUERY_PARAMETER", 400)
        value = params[name]
        base, nullable = typ, False
        while (inner := re.match(r"^(Nullable|LowCardinality)\((.*)\)$", base)):
            nullable = nullable or inner.group(1) == "Nullable"
            base = inner.group(2).strip()
        kind = base.split("(")[0].strip()
        if value == "\\N":
            # NULL, except that ClickHouse reads it as '' for a String that is not Nullable.
            return "''" if kind == "String" and not nullable else "NULL"
        if kind == "Identifier":
            return "`" + value.replace("`", "``") + "`"
        if re.match(r"^U?Int\d*$", kind):
            if not INTEGER.match(value) or (kind.startswith("U") and value.startswith("-")):
                raise bad_parameter(name, value, typ, "expected an integer")
            return number_text(value)
        if re.match(r"^Float\d*$", kind):
            if value.lower() in ("nan", "inf", "+inf", "-inf"):
                return f"CAST({quoted(value)} AS {base})"
            if not NUMBER.match(value):
                raise bad_parameter(name, value, typ, "expected a number")
            return number_text(value)
        if re.match(r"^Decimal\d*$", kind):
            if not NUMBER.match(value) or re.search("[eE]", value):
                raise bad_parameter(name, value, typ, "expected a number")
            # As text, cast to the type: the digits past its scale are dropped, and none is lost before.
            return f"CAST({quoted(value)} AS {base})"
        if kind == "Bool":
            if value.lower() not in ("true", "false", "1", "0"):
                raise bad_parameter(name, value, typ, "expected true, false, 1 or 0")
            return "true" if value.lower() in ("true", "1") else "false"
        if kind in ("Array", "Tuple", "Map"):
            if not only_literals(value):
                raise bad_parameter(name, value, typ, "expected a literal that holds only literals")
            return value
        text = unescape(name, value, typ)
        if kind == "DateTime" and INTEGER.match(text) and not text.startswith("-"):
            return f"CAST({text} AS {base})"   # seconds since the epoch
        if kind in CAST_TYPES:
            return f"CAST({quoted(text)} AS {base})"
        return quoted(text)
    return PLACEHOLDER.sub(literal, sql)


FORMAT_RE = re.compile(r"\s+FORMAT\s+([A-Za-z]+)\s*;?\s*$", re.I)


def split_format(sql, url_args):
    m = FORMAT_RE.search(sql)
    if m:
        return sql[: m.start()], m.group(1)
    return sql.rstrip().rstrip(";"), url_args.get("default_format", "TabSeparated")


# ---------------------------------------------------------------------------
# Arrow -> ClickHouse types and values
# ---------------------------------------------------------------------------

def _is_text(t):
    return pa.types.is_string(t) or pa.types.is_large_string(t) or pa.types.is_string_view(t)


def _is_list(t):
    return pa.types.is_list(t) or pa.types.is_large_list(t) or pa.types.is_list_view(t) or pa.types.is_fixed_size_list(t)


def _unnamed(t):
    """Whether a struct is a tuple with no field names. hotdata names the
    fields of `tuple(a, b)` c0, c1, …; ClickHouse gives them no names, and
    writes such a tuple as a JSON array where a named one is an object."""
    return all(f.name == f"c{i}" for i, f in enumerate(t))


def ch_type(t):
    if _is_text(t) or pa.types.is_binary(t):
        return "String"
    if pa.types.is_boolean(t):
        return "Bool"
    if pa.types.is_integer(t):
        return ("UInt" if pa.types.is_unsigned_integer(t) else "Int") + str(t.bit_width)
    if pa.types.is_floating(t):
        return "Float32" if t.bit_width == 32 else "Float64"
    if pa.types.is_decimal(t):
        return f"Decimal({t.precision}, {t.scale})"
    if pa.types.is_timestamp(t):
        return "DateTime" if t.unit == "s" else f"DateTime64({ {'ms': 3, 'us': 6, 'ns': 9}[t.unit] })"
    if pa.types.is_date(t):
        return "Date"
    if pa.types.is_map(t):
        return f"Map({ch_type(t.key_type)}, {ch_type(t.item_type)})"
    if _is_list(t):
        return f"Array({ch_type(t.value_type)})"
    if pa.types.is_struct(t):
        if _unnamed(t):
            return "Tuple(" + ", ".join(ch_type(f.type) for f in t) + ")"
        return "Tuple(" + ", ".join(f"{f.name} {ch_type(f.type)}" for f in t) + ")"
    if pa.types.is_null(t):
        return "Nullable(Nothing)"
    if pa.types.is_dictionary(t):
        return f"LowCardinality({ch_type(t.value_type)})"
    return "String"


ISO = threading.local()  # date_time_output_format=iso for the current request


def _iso():
    return getattr(ISO, "on", False)


def ts_text(v, t):
    if v is None:
        return None
    digits = {"s": 0, "ms": 3, "us": 6, "ns": 9}[t.unit]
    if hasattr(v, "value") and not isinstance(v, dt.datetime):  # pandas Timestamp
        ns = v.value
    elif isinstance(v, dt.datetime):
        ns = int(v.replace(tzinfo=dt.timezone.utc).timestamp()) * 10**9 + v.microsecond * 1000
    else:
        ns = int(v)
    secs, frac = divmod(ns, 10**9)
    iso = _iso()
    base = dt.datetime.fromtimestamp(secs, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S" if iso else "%Y-%m-%d %H:%M:%S")
    text = base if digits == 0 else base + "." + f"{frac:09d}"[:digits]
    return text + "Z" if iso else text


def json_value(v, t, quote64):
    """A Python value from Arrow -> ClickHouse JSON value."""
    if v is None:
        return None
    if pa.types.is_timestamp(t):
        return ts_text(v, t)
    if pa.types.is_date(t):
        return v.isoformat()
    if pa.types.is_integer(t):
        return str(v) if quote64 and t.bit_width == 64 else v
    if pa.types.is_floating(t):
        return v if math.isfinite(v) else None
    if pa.types.is_decimal(t):
        return float(v) if isinstance(v, decimal.Decimal) else v
    if pa.types.is_binary(t):
        return v.decode("utf-8", "replace")
    if pa.types.is_map(t):
        return {str(k): json_value(x, t.item_type, quote64) for k, x in v}
    if _is_list(t):
        return [json_value(x, t.value_type, quote64) for x in v]
    if pa.types.is_struct(t):
        if _unnamed(t):
            return [json_value(v.get(f.name), f.type, quote64) for f in t]
        return {f.name: json_value(v.get(f.name), f.type, quote64) for f in t}
    if pa.types.is_dictionary(t):
        return json_value(v, t.value_type, quote64)
    return v


def json_column(col, t, quote64):
    """A column's values as ClickHouse JSON values: `json_value` of each, a
    column at a time. Arrow converts the common types (numbers, strings,
    timestamps) without a Python call per value, which is most of the cost of
    writing a large answer; the rest take `json_value`."""
    if pa.types.is_integer(t):
        return pc.cast(col, pa.string()).to_pylist() if quote64 and t.bit_width == 64 else col.to_pylist()
    if _is_text(t) or pa.types.is_boolean(t):
        return col.to_pylist()
    if pa.types.is_floating(t):
        values = col.to_pylist()
        if pc.all(pc.is_finite(col)).as_py() is not False:  # true, or null when every value is
            return values
        return [v if v is None or math.isfinite(v) else None for v in values]
    if pa.types.is_timestamp(t) and t.tz in (None, "UTC", "+00:00"):
        iso = _iso()
        # Arrow's %S carries the unit's fraction: none for seconds, nine digits for ns.
        return pc.strftime(col, format="%Y-%m-%dT%H:%M:%SZ" if iso else "%Y-%m-%d %H:%M:%S").to_pylist()
    return [json_value(v, t, quote64) for v in col.to_pylist()]


def text_value(v, t):
    """ClickHouse text-format rendering (TabSeparated*, Raw)."""
    if v is None:
        return "\\N"
    if pa.types.is_timestamp(t):
        return ts_text(v, t)
    if pa.types.is_boolean(t):
        return "true" if v else "false"
    if pa.types.is_map(t):
        return "{" + ",".join(f"'{k}':{quote_text(x)}" for k, x in v) + "}"
    if isinstance(v, (list, tuple)):
        return "[" + ",".join(quote_text(x) for x in v) + "]"
    if isinstance(v, dict):
        return quote_text(v)
    return str(v)


def quote_text(x):
    """A value inside an array, map or tuple, as ClickHouse's text formats write it."""
    if x is None:
        return "NULL"
    if isinstance(x, str):
        return "'" + x.replace("'", "\\'") + "'"
    if isinstance(x, dict):  # a tuple: its values in order, named or not
        return "(" + ",".join(quote_text(i) for i in x.values()) + ")"
    if isinstance(x, (list, tuple)):
        return "[" + ",".join(quote_text(i) for i in x) + "]"
    return str(x)


def render(table, fmt, url_args, elapsed):
    """-> (content_type, body bytes)."""
    names = table.column_names
    types = [f.type for f in table.schema]
    ch_types = [ch_type(t) for t in types]
    quote64 = url_args.get("output_format_json_quote_64bit_integers", "1") not in ("0", "false")
    # ClickStack asks for ISO timestamps; ClickHouse then writes them in UTC with a Z.
    ISO.on = url_args.get("date_time_output_format", "simple").lower() == "iso"
    f = fmt.lower()

    def envelope(data):
        body = {"meta": [{"name": n, "type": c} for n, c in zip(names, ch_types)], "data": data, "rows": len(data),
                "statistics": {"elapsed": elapsed, "rows_read": len(data), "bytes_read": 0}}
        return "application/json; charset=UTF-8", json.dumps(body).encode()

    if f.startswith("json"):
        # Rows of JSON values, each a tuple in column order.
        tuples = list(zip(*(json_column(table.column(i), t, quote64) for i, t in enumerate(types)))) \
            if types else [()] * table.num_rows
    else:
        rows = table.to_pylist()
    if f in ("json", "jsonstrings"):
        return envelope([dict(zip(names, r)) for r in tuples])
    if f == "jsoncompact":
        return envelope(tuples)
    if f == "jsoneachrow":
        lines = [json.dumps(dict(zip(names, r))) for r in tuples]
        return "application/x-ndjson; charset=UTF-8", ("\n".join(lines) + ("\n" if lines else "")).encode()
    if f.startswith("jsoncompacteachrow"):
        lines = []
        if "withnames" in f:
            lines.append(json.dumps(names))
        if "andtypes" in f:
            lines.append(json.dumps(ch_types))
        lines += [json.dumps(r) for r in tuples]
        return "application/x-ndjson; charset=UTF-8", ("\n".join(lines) + "\n").encode()
    if f.startswith("tabseparated") or f in ("tsv", "tsvraw", "tsvwithnames", "csv"):
        sep = "," if f == "csv" else "\t"
        lines = []
        if "withnames" in f:
            lines.append(sep.join(names))
        if "andtypes" in f:
            lines.append(sep.join(ch_types))
        lines += [sep.join(text_value(r[n], t) for n, t in zip(names, types)) for r in rows]
        return "text/tab-separated-values; charset=UTF-8", ("\n".join(lines) + ("\n" if lines else "")).encode()
    raise CHError(f"Unknown output format {fmt}", 73, "UNKNOWN_FORMAT", 400)


# ---------------------------------------------------------------------------
# hotdata
# ---------------------------------------------------------------------------

# The bridge talks to hotdata through its Python SDK (`hotdata`), which owns
# the connections, the Arrow answer and what to do when hotdata is busy.
#
# hotdata refuses work it has no memory for with 429 or 503, both with the
# error code OVERLOADED and usually a Retry-After, and expects the caller to
# come back. The SDK retries only the 429 (and raises ServerOverloadedError for
# it); a 503 OVERLOADED is reported at once unless BRIDGE_REFUSED_QUEUE is on.
# The SDK comes back up to BRIDGE_OVERLOAD_RETRIES times (default 5; 0 for
# never), each after the time it was told plus a spread, for at most
# BRIDGE_OVERLOAD_WAIT_SECS (default 600) in all. So a busy hotdata makes
# ClickStack wait, as a busy ClickHouse does. A query still refused is
# reported as ClickHouse reports its own overload: 503 with
# TOO_MANY_SIMULTANEOUS_QUERIES and the Retry-After, which a client can tell
# from a failed query.
#
# Two settings, both on by default, turn more of that refusal into waiting.
# Without them, 3 users opening the 6 h service map at once got errors. The
# default cap of 2 is cautious. In later load tests a 4-CPU, 8 GiB engine took
# a cap of 8 with no errors at up to 32 clients, at about twice the
# throughput, on a dataset of 1.6M spans: about twice the engine's CPUs is a
# good cap. Lower it if queries are refused or the engine runs short of
# memory, which larger data makes more likely.
#
#   BRIDGE_MAX_CONCURRENT=n  at most n queries are in flight to hotdata at once
#       (default 2; 0 for no limit); the rest wait their turn, first come first
#       served, as they do on ClickHouse.
#   BRIDGE_REFUSED_QUEUE     (default on; 0 turns it off) a refused query (429,
#       or 503 with the code OVERLOADED; any other 503 is an error) does not
#       retry alongside the other refused queries. They retry one at a time, in
#       the order they were first refused, each after the Retry-After it was
#       given plus up to 10% more, until answered or out of time. The SDK is
#       then told not to retry on its own, so the bridge sees every refusal;
#       BRIDGE_OVERLOAD_RETRIES does not apply. A query that is not refused
#       does not wait for the line.
#
# A query that waits for a turn, or in the line, holds no turn under
# BRIDGE_MAX_CONCURRENT while it does: a slot is held only during a call to
# hotdata. Either way a query waits at most BRIDGE_OVERLOAD_WAIT_SECS from the
# moment it reached the bridge's hotdata code, waits for a slot included, and
# is then answered with the overload error above.
#
# An answer too large for hotdata to send in one response is read from its
# saved result, up to BRIDGE_RESULT_MAX_ROWS rows (default 1,000,000) and
# BRIDGE_RESULT_MAX_MB (default 64).
OVERLOAD_RETRIES = int(os.environ.get("BRIDGE_OVERLOAD_RETRIES", "5"))
OVERLOAD_WAIT_SECS = float(os.environ.get("BRIDGE_OVERLOAD_WAIT_SECS", "600"))
MAX_CONCURRENT = int(os.environ.get("BRIDGE_MAX_CONCURRENT", "2"))
REFUSED_QUEUE = os.environ.get("BRIDGE_REFUSED_QUEUE", "1") != "0"
REFUSED_JITTER = 0.1  # of the Retry-After, added at most
RESULT_MAX_ROWS = int(os.environ.get("BRIDGE_RESULT_MAX_ROWS", "1000000"))
RESULT_MAX_BYTES = int(float(os.environ.get("BRIDGE_RESULT_MAX_MB", "64")) * 2**20)
QUERY_TIMEOUT_SECS = 300.0

# The SDK wants a workspace named for every call. An engine reached directly,
# with no gateway in front, has none and ignores the header.
_CONFIG = hotdata.Configuration(host=HOTDATA_URL, api_key=API_KEY, workspace_id=WORKSPACE or "none")
_CONFIG.connection_pool_maxsize = 256  # one per request in flight; ClickStack opens many at once
_CLIENT = hotdata.ApiClient(_CONFIG)
_QUERIES = hotdata.QueryApi(
    _CLIENT, retry=RetryPolicy(max_retries=0 if REFUSED_QUEUE else OVERLOAD_RETRIES, deadline_s=OVERLOAD_WAIT_SECS),
    max_auto_rows=RESULT_MAX_ROWS, max_auto_bytes=RESULT_MAX_BYTES)
_ROLLUPS = hotdata.RollupsApi(_CLIENT)


def _retry_after(headers):
    try:
        return float(headers.get("Retry-After"))
    except (AttributeError, TypeError, ValueError):
        return None


def _error_body(e):
    return e.body.decode(errors="replace") if isinstance(e.body, bytes) else (e.body or "")


def _error_field(e, field):
    """A field of the error in the body of an SDK exception, None if it has none."""
    try:
        return json.loads(_error_body(e))["error"][field]
    except (ValueError, KeyError, TypeError):
        return None


def _error_message(e):
    """What hotdata said went wrong, from an SDK exception."""
    return _error_field(e, "message") or _error_body(e)[:500] or str(e.reason or e)


def _is_refusal(e):
    """hotdata has no memory for the query now: 429, or 503 with the code OVERLOADED."""
    return isinstance(e, ServerOverloadedError) or (e.status == 503 and _error_field(e, "code") == "OVERLOADED")


class Overloaded(CHError):
    def __init__(self, message, retry_after):
        super().__init__(message, 202, "TOO_MANY_SIMULTANEOUS_QUERIES", 503)
        self.retry_after = retry_after


class Turnstile:
    """At most `size` holders at once; the others wait in arrival order."""

    def __init__(self, size):
        self.size = size
        self.held = 0
        self.line = collections.deque()  # tickets, first come first
        self.changed = threading.Condition()

    @contextlib.contextmanager
    def turn(self, deadline, clock, retry_after):
        """Hold one place until the block ends; Overloaded if none comes before `deadline`."""
        ticket = object()
        with self.changed:
            self.line.append(ticket)
            while self.held >= self.size or self.line[0] is not ticket:
                left = deadline - clock()
                if left <= 0:
                    self.line.remove(ticket)
                    self.changed.notify_all()
                    raise Overloaded("hotdata is busy: no turn came within BRIDGE_OVERLOAD_WAIT_SECS", retry_after)
                self.changed.wait(left)
            self.line.popleft()
            self.held += 1
            self.changed.notify_all()  # the next in line may fit too
        try:
            yield
        finally:
            with self.changed:
                self.held -= 1
                self.changed.notify_all()


_SLOTS = Turnstile(MAX_CONCURRENT) if MAX_CONCURRENT > 0 else None  # calls in flight to hotdata
_LINE = Turnstile(1) if REFUSED_QUEUE else None  # refused queries, one retrying at a time


def _waited(secs=0, refused=0):
    """Add to what the current request has waited, for the log."""
    LAST.queued = getattr(LAST, "queued", 0) + secs
    LAST.refused = getattr(LAST, "refused", 0) + refused


def _waits():
    """What the current request waited, as log fields; nothing when it did not wait."""
    queued, refused = getattr(LAST, "queued", 0), getattr(LAST, "refused", 0)
    return {"queue_ms": round(queued * 1000), "refused": refused} if refused or queued >= 0.001 else {}


def _call(request, deadline, clock):
    """One call to hotdata, once BRIDGE_MAX_CONCURRENT has a slot for it."""
    asked = clock()
    with _SLOTS.turn(deadline, clock, 1.0) if _SLOTS else contextlib.nullcontext():
        _waited(clock() - asked)
        return _QUERIES.query_arrow(hotdata.QueryRequest(**request), _request_timeout=QUERY_TIMEOUT_SECS)


def _ask(request, deadline, sleep, clock):
    """hotdata's answer, waiting for a slot and, if refused, in the line, until `deadline`."""
    try:
        return _call(request, deadline, clock)
    except hotdata.ApiException as e:
        if _LINE is None or not _is_refusal(e):  # else the SDK has already retried
            raise
        refusal = e
    _waited(refused=1)
    asked = clock()
    with _LINE.turn(deadline, clock, _retry_after(refusal.headers) or 1.0):
        _waited(clock() - asked)
        while True:
            told = _retry_after(refusal.headers) or 1.0
            delay = told + told * REFUSED_JITTER * random.random()
            if clock() + delay > deadline:
                raise Overloaded(_error_message(refusal), told)
            slept = clock()
            sleep(delay)
            _waited(clock() - slept)
            try:
                return _call(request, deadline, clock)
            except hotdata.ApiException as e:
                if not _is_refusal(e):
                    raise
                refusal = e
                _waited(refused=1)


def hotdata_query(sql, dialect="clickhouse", default_schema="default", sleep=time.sleep, clock=time.monotonic):
    request = {"sql": sql, "database_id": DATABASE_ID, "default_schema": default_schema}
    if dialect:
        request["dialect"] = dialect
    deadline = clock() + OVERLOAD_WAIT_SECS
    try:
        result = _ask(request, deadline, sleep, clock)
    except hotdata.ApiException as e:
        if not e.status:
            raise CHError(f"hotdata did not answer: {e.reason}", 210, "NETWORK_ERROR", 503)
        msg = _error_message(e)
        if e.status in (429, 503):
            raise Overloaded(msg, _retry_after(e.headers) or 1.0)
        if "not found" in msg:
            raise CHError(msg, 47, "UNKNOWN_IDENTIFIER")
        raise CHError(msg, 0, "UNKNOWN_EXCEPTION")
    except ResultTooLargeError as e:
        if e.kind == "bytes":
            size, limit, setting = f"~{e.observed / 2**20:,.1f} MB", f"{e.limit / 2**20:,.1f} MB", "BRIDGE_RESULT_MAX_MB"
        else:
            size, limit, setting = f"{e.observed} rows", f"{e.limit} rows", "BRIDGE_RESULT_MAX_ROWS"
        raise CHError(f"The answer is larger than the bridge will hold: {size}, limit {limit}. "
                      f"Narrow the query, or raise {setting}", 396, "TOO_MANY_ROWS_OR_BYTES")
    except ResultError as e:
        raise CHError(str(e), 0, "UNKNOWN_EXCEPTION")
    except (urllib3.exceptions.HTTPError, OSError) as e:
        raise CHError(f"hotdata did not answer: {e}", 210, "NETWORK_ERROR", 503)
    table = result.table
    # What hotdata did with rollups for this query (used, not_matched,
    # not_ready, unavailable), when it says. Kept on the table, so an
    # answer shared between requests carries it to each of them.
    if result.rollup:
        table = table.replace_schema_metadata({**(table.schema.metadata or {}), b"hotdata.rollup": result.rollup.value.encode()})
    return table


# ---------------------------------------------------------------------------
# system.* emulation
# ---------------------------------------------------------------------------

CATALOG_SECS = 30        # how long a listing is served before one thread refreshes it
CATALOG_RETRY_SECS = 5   # how soon to ask again after a refresh or a first load failed


class Catalog:
    """hotdata schemas as ClickHouse databases, refreshed at most every CATALOG_SECS.

    Queries consult it on their way through (the rewrites ask which columns a
    table has), so a refresh must not hold them up or fail them: one thread
    refreshes while the others keep the listing they have, and a refresh that
    fails (hotdata refusing work under load, say) leaves that listing in place.
    """

    def __init__(self):
        self.lock, self.refreshing = threading.Lock(), threading.Lock()
        self.loaded_at, self.tables = 0.0, {}
        # After a first load that failed: when to try again, and what it said.
        self.retry_at, self.failure = 0.0, None

    def load(self):
        listing = hotdata_query(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_schema NOT IN ('information_schema', 'pg_catalog')", dialect=None)
        tables = {}
        for r in listing.to_pylist():
            db, name = r["table_schema"], r["table_name"]
            schema = hotdata_query(f'SELECT * FROM "{db}"."{name}" LIMIT 0', dialect=None).schema
            count = hotdata_query(f'SELECT count(*) AS n FROM "{db}"."{name}"', dialect=None).column(0)[0].as_py()
            tables[(db, name)] = (schema, count)
        return tables

    def get(self):
        """The listing. Raises `CHError` only while there has never been one:
        a bridge started against a hotdata that is refusing work has nothing
        to fall back on. It then asks again every few seconds, not on every
        request, so it does not add a listing's worth of queries per request
        to a server that is already short of room."""
        if time.time() - self.loaded_at <= CATALOG_SECS:
            return self.tables
        first = not self.loaded_at
        if first and self.failure is not None and time.time() < self.retry_at:
            raise self.failure
        # The first listing is waited for; after that only one thread refreshes.
        if not self.refreshing.acquire(blocking=first):
            return self.tables
        try:
            if self.loaded_at and time.time() - self.loaded_at <= CATALOG_SECS:
                return self.tables  # loaded while this thread waited
            if first and self.failure is not None and time.time() < self.retry_at:
                raise self.failure  # failed while this thread waited
            try:
                tables = self.load()
            except CHError as e:
                if first:
                    self.failure, self.retry_at = e, time.time() + CATALOG_RETRY_SECS
                    raise
                # Try again in a few seconds, not on every request.
                self.loaded_at = time.time() - (CATALOG_SECS - CATALOG_RETRY_SECS)
            else:
                self.tables, self.loaded_at, self.failure = tables, time.time(), None
        finally:
            self.refreshing.release()
        return self.tables

    def known(self):
        """The listing, or none while there is none to be had. For the rewrites
        and the key lists, which do without it and let the query run."""
        try:
            return self.get()
        except CHError:
            return {}


CATALOG = Catalog()


def sorting_key(names):
    keys = [k for k in ("ServiceName", "TimestampTime", "Timestamp", "TimeUnix") if k in names]
    return ", ".join(keys)


def system_tables():
    """Arrow tables for the system tables ClickStack reads."""
    tables = CATALOG.get()
    dbs = sorted({db for db, _ in tables} | {"system"})
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    t_rows, c_rows = [], []
    for (db, name), (schema, count) in sorted(tables.items()):
        sk = sorting_key(schema.names)
        cols = ", ".join(f"`{f.name}` {ch_type(f.type)}" for f in schema)
        create = f"CREATE TABLE {db}.{name} ({cols}) ENGINE = MergeTree ORDER BY ({sk or 'tuple()'})"
        t_rows.append(dict(database=db, name=name, table=name, uuid=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{db}.{name}")),
                           engine="MergeTree", is_temporary=0, data_paths=[], metadata_path="",
                           metadata_modification_time=now, dependencies_database=[], dependencies_table=[],
                           create_table_query=create, engine_full=f"MergeTree ORDER BY ({sk or 'tuple()'})",
                           as_select="", partition_key="", sorting_key=sk, primary_key=sk, sampling_key="",
                           storage_policy="default", total_rows=count, total_bytes=0, comment="",
                           has_own_data=1, loading_dependencies_database=[], loading_dependencies_table=[]))
        in_key = sk.split(", ")
        for i, f in enumerate(schema, 1):
            c_rows.append(dict(database=db, table=name, name=f.name, type=ch_type(f.type), position=i,
                               default_kind="", default_expression="", data_compressed_bytes=0,
                               data_uncompressed_bytes=0, marks_bytes=0, comment="",
                               is_in_partition_key=0, is_in_sorting_key=int(f.name in in_key),
                               is_in_primary_key=int(f.name in in_key), is_in_sampling_key=0,
                               compression_codec="", character_octet_length=None, numeric_precision=None))
    def tbl(rows, schema):
        return pa.Table.from_pylist(rows, schema=schema)
    S, U8, U64 = pa.string(), pa.uint8(), pa.uint64()
    return {
        "databases": tbl([dict(name=d, engine="Atomic", data_path="", metadata_path="", uuid="", comment="")
                          for d in dbs], pa.schema([(n, S) for n in ("name", "engine", "data_path", "metadata_path", "uuid", "comment")])),
        "tables": tbl(t_rows, pa.schema([
            ("database", S), ("name", S), ("table", S), ("uuid", S), ("engine", S), ("is_temporary", U8), ("data_paths", pa.list_(S)),
            ("metadata_path", S), ("metadata_modification_time", pa.timestamp("s")),
            ("dependencies_database", pa.list_(S)), ("dependencies_table", pa.list_(S)), ("create_table_query", S),
            ("engine_full", S), ("as_select", S), ("partition_key", S), ("sorting_key", S), ("primary_key", S),
            ("sampling_key", S), ("storage_policy", S), ("total_rows", U64), ("total_bytes", U64), ("comment", S),
            ("has_own_data", U8), ("loading_dependencies_database", pa.list_(S)), ("loading_dependencies_table", pa.list_(S))])),
        "columns": tbl(c_rows, pa.schema([
            ("database", S), ("table", S), ("name", S), ("type", S), ("position", U64), ("default_kind", S),
            ("default_expression", S), ("data_compressed_bytes", U64), ("data_uncompressed_bytes", U64),
            ("marks_bytes", U64), ("comment", S), ("is_in_partition_key", U8), ("is_in_sorting_key", U8),
            ("is_in_primary_key", U8), ("is_in_sampling_key", U8), ("compression_codec", S),
            ("character_octet_length", U64), ("numeric_precision", U64)])),
        "settings": tbl([dict(name=n, value=v, changed=0, description="", type="String", readonly=0)
                         for n, v in SETTINGS.items()],
                        pa.schema([("name", S), ("value", S), ("changed", U8), ("description", S), ("type", S), ("readonly", U8)])),
        "merge_tree_settings": tbl([], pa.schema([("name", S), ("value", S), ("changed", U8)])),
        "shared_merge_tree_settings": tbl([], pa.schema([("name", S), ("value", S), ("changed", U8)])),
        "parts": tbl([], pa.schema([("database", S), ("table", S), ("name", S), ("active", U8),
                                     ("min_time", pa.timestamp("s")), ("max_time", pa.timestamp("s")), ("rows", U64)])),
        "data_skipping_indices": tbl([], pa.schema([("database", S), ("table", S), ("name", S), ("type", S),
                                                    ("type_full", S), ("expr", S), ("granularity", U64)])),
        "table_engines": tbl([dict(name="MergeTree", supports_settings=1)], pa.schema([("name", S), ("supports_settings", U8)])),
        "functions": tbl([], pa.schema([("name", S), ("is_aggregate", U8)])),
    }


SETTINGS = {"max_execution_time": "0", "max_result_rows": "0", "async_insert": "0",
            "use_query_condition_cache": "1", "query_plan_optimize_lazy_materialization": "1",
            "allow_experimental_json_type": "0", "enable_json_type": "0"}


SYSTEM_REF = re.compile(r"(?i)(?<![\w.])[`\"]?system[`\"]?\s*\.\s*[`\"]?\w+")


# The shapes ClickStack sends, each recognised by a regex:
#   SELECT <cols> FROM system.<t> [WHERE col = 'x' AND ...] [LIMIT n]
# where <cols> is `*`, names with optional `AS` aliases, `count() > 0 AS a` or
# `sum(<int column>) AS a`, and WHERE may be an OR of AND groups.
SYSTEM_SELECT = re.compile(r"(?is)\s*SELECT (?P<cols>.+?) FROM system\s*\.\s*(?P<table>\w+)"
                           r"(?: WHERE (?P<where>.+?))?(?: LIMIT (?P<limit>\d+))?\s*;?")
_TERM = r"\(*\s*\w+\s*=\s*'[^'\\]*'\s*\)*"
SYSTEM_WHERE = re.compile(rf"(?i){_TERM}(?:\s+(?:AND|OR)\s+{_TERM})*")


def where_mask(table, where):
    """Rows of `table` matching `where`: `col = 'x'` terms, AND binds tighter
    than OR, and parentheses only group. None if the text is not that."""
    if not SYSTEM_WHERE.fullmatch(where):
        return None
    depth, depths, mask, group = 0, {"AND": [], "OR": []}, None, None
    for op, col, val in re.findall(r"([()]|\bAND\b|\bOR\b)|(\w+)\s*=\s*'([^']*)'", where, re.I):
        if col:
            if col not in table.column_names or not pa.types.is_string(table[col].type):
                return None
            term = pc.equal(table[col], val)
            group = term if group is None else pc.and_(group, term)
        elif op in "()":
            depth += 1 if op == "(" else -1
            if depth < 0:
                return None
        else:
            depths[op.upper()].append(depth)
            if op.upper() == "OR":
                mask, group = (group if mask is None else pc.or_(mask, group)), None
    # `(a OR b) AND c` would read wrong with the parentheses ignored.
    if depth or (depths["AND"] and depths["OR"] and min(depths["AND"]) < max(depths["OR"])):
        return None
    return group if mask is None else pc.or_(mask, group)


def run_system_query(sql):
    """ClickStack's queries on system.*, answered from `system_tables()`."""
    def unsupported():
        return CHError(f"Unsupported query on system tables (the bridge answers only the queries "
                       f"ClickStack sends): {sql.strip()[:300]}", 48, "NOT_IMPLEMENTED", 400)

    flat = outside_strings(sql, lambda p: re.sub(r"\s+", " ", p.replace("`", "").replace('"', "")))
    flat = re.sub(r"\bcluster\s*\(\s*'[^']*'\s*,\s*(system\s*\.\s*\w+)\s*\)", r"\1", flat)
    m = SYSTEM_SELECT.fullmatch(flat)
    if not m:
        raise unsupported()
    tables = system_tables()
    if m["table"] not in tables:
        raise CHError(f"Table system.{m['table']} does not exist.", 60, "UNKNOWN_TABLE", 404)
    table = tables[m["table"]]
    if m["where"]:
        mask = where_mask(table, m["where"])
        if mask is None:
            raise unsupported()
        table = table.filter(mask)
    cols = m["cols"].strip()
    aggregate = re.fullmatch(r"(?i)(?:count\(\) > 0|sum\(\w+\)) AS \w+", cols)
    if m["limit"]:
        if aggregate:  # ClickHouse limits the aggregate's one row, not its input
            raise unsupported()
        table = table.slice(0, int(m["limit"]))
    if cols == "*":
        return table
    if m2 := re.fullmatch(r"(?i)count\(\) > 0 AS (\w+)", cols):
        return pa.table({m2[1]: [table.num_rows > 0]})
    if m2 := re.fullmatch(r"(?i)sum\((\w+)\) AS (\w+)", cols):
        if m2[1] not in table.column_names or not pa.types.is_integer(table[m2[1]].type):
            raise unsupported()
        # Decimal(20, 0), though ClickHouse itself says UInt64.
        return pa.table({m2[2]: pa.array([decimal.Decimal(pc.sum(table[m2[1]]).as_py() or 0)], pa.decimal128(20, 0))})
    picks = [re.fullmatch(r"(?i)(\w+)(?: AS (\w+))?", c.strip()) for c in cols.split(",")]
    if not all(picks) or any(p[1] not in table.column_names for p in picks):
        raise unsupported()
    return pa.table([table[p[1]] for p in picks], names=[p[2] or p[1] for p in picks])


def describe(target):
    db, _, name = target.replace("`", "").replace('"', "").rpartition(".")
    db = db or "default"
    if db == "system":
        sys_tables = system_tables()
        if name not in sys_tables:
            raise CHError(f"Table system.{name} does not exist.", 60, "UNKNOWN_TABLE", 404)
        return describe_schema(sys_tables[name].schema)
    tables = CATALOG.get()
    if (db, name) not in tables:
        raise CHError(f"Table {db}.{name} does not exist.", 60, "UNKNOWN_TABLE", 404)
    return describe_schema(tables[(db, name)][0])


def describe_schema(schema):
    rows = [dict(name=f.name, type=ch_type(f.type), default_type="", default_expression="", comment="",
                 codec_expression="", ttl_expression="") for f in schema]
    return pa.Table.from_pylist(rows, schema=pa.schema([(n, pa.string()) for n in (
        "name", "type", "default_type", "default_expression", "comment", "codec_expression", "ttl_expression")]))


def explain_estimate(sql):
    """EXPLAIN ESTIMATE: ClickStack reads `rows` to size its progress bar."""
    m = re.search(r"(?is)\bFROM\s+[`\"]?(\w+)[`\"]?\s*\.\s*[`\"]?(\w+)[`\"]?", sql)
    db, name = (m.group(1), m.group(2)) if m else ("default", "")
    rows = CATALOG.get().get((db, name), (None, 0))[1]
    return pa.table({"database": [db], "table": [name], "parts": pa.array([1], pa.uint64()),
                     "rows": pa.array([rows], pa.uint64()), "marks": pa.array([1], pa.uint64())})


def one(name, value):
    return pa.table({name: [value]})


def answer(sql, url_args):
    """-> Arrow table for one statement."""
    s = sql.strip()
    m = re.match(r"(?is)^(?:DESCRIBE|DESC)\s+(?:TABLE\s+)?([\w.`\"\s]+?)\s*$", s)
    if m:
        return describe(m.group(1))
    if re.match(r"(?is)^SELECT\s+version\(\)\s*(?:AS\s+\w+)?$", s):
        return one("version()", VERSION)
    if re.match(r"(?is)^SELECT\s+(currentDatabase|database)\(\)\s*$", s):
        return one("currentDatabase()", url_args.get("database", "default"))
    if re.match(r"(?is)^SHOW\s+DATABASES", s):
        return run_system_query("SELECT name FROM system.databases")
    m = re.match(r"(?is)^SHOW\s+TABLES(?:\s+FROM\s+(\w+))?", s)
    if m:
        return run_system_query(f"SELECT name FROM system.tables WHERE database = '{m.group(1) or 'default'}'")
    if re.match(r"(?is)^EXPLAIN\s+ESTIMATE\b", s):
        return explain_estimate(s)
    if SYSTEM_REF.search(s):
        return run_system_query(s)
    s = rewrite(s)
    schema = url_args.get("database", "default")

    def run():
        return hotdata_query(s, default_schema=schema)

    def shared():
        table, LAST.how = ANSWERS.get((schema, s), s, run)
        return table

    listed = map_keys(s, shared)
    if listed is None:
        listed = sample_values(s, shared)
    return listed if listed is not None else shared()


# ---------------------------------------------------------------------------
# Rewrites: ClickStack's SQL, said the way hotdata answers it fastest
# ---------------------------------------------------------------------------

# ClickStack's stock log source filters and buckets on `TimestampTime`, the
# log's time in whole seconds (ClickHouse sorts the table by it). hotdata keeps
# a stream table's files, its row-group statistics and its rollups by
# `Timestamp`, so a filter on `TimestampTime` prunes nothing and no rollup
# answers it. Both say the same thing when the bound is moved to a whole
# second, which is what this does:
#
#   TimestampTime >= t   ->  Timestamp >= t rounded up to a second
#   TimestampTime >  t   ->  Timestamp >= the second after t's
#   TimestampTime <  t   ->  Timestamp <  t rounded up to a second
#   TimestampTime <= t   ->  Timestamp <  the second after t's
#
# and toDateTime(TimestampTime) is toDateTime(Timestamp). Only bounds written
# as fromUnixTimestamp64Milli(<digits>), as ClickStack writes them, are moved;
# anything else that names TimestampTime is left as it is.
REWRITE_TIMESTAMP_TIME = os.environ.get("BRIDGE_REWRITE_TIMESTAMP_TIME", "1") != "0"
_TT = r"(?<![\w.`\"])[`\"]?TimestampTime[`\"]?(?![\w`\"])"
_TT_BOUND = re.compile(_TT + r"\s*(>=|<=|>|<)\s*fromUnixTimestamp64Milli\(\s*(\d+)\s*\)")
_TT_TO_DATETIME = re.compile(r"toDateTime\(\s*" + _TT + r"\s*\)")


_STRING = r"'(?:[^'\\]|\\.|'')*'"


def outside_strings(sql, fn):
    """`sql` with `fn` applied to everything but its single-quoted strings."""
    parts = re.split("(" + _STRING + ")", sql)
    return "".join(part if i % 2 else fn(part) for i, part in enumerate(parts))


def without_strings(sql):
    """`sql` with its single-quoted strings taken out, for looking at its code."""
    return re.sub(_STRING, "''", sql)


def rewrite_timestamp_time(sql):
    def bound(m):
        op, ms = m.group(1), int(m.group(2))
        up = -(-ms // 1000) * 1000          # t rounded up to a second
        after = (ms // 1000 + 1) * 1000     # the second after t's
        new_op, at = {">=": (">=", up), ">": (">=", after), "<": ("<", up), "<=": ("<", after)}[op]
        return f"Timestamp {new_op} fromUnixTimestamp64Milli({at})"
    return outside_strings(sql, lambda part: _TT_TO_DATETIME.sub("toDateTime(Timestamp)", _TT_BOUND.sub(bound, part)))


# ClickStack lists a map column's keys (for its filters and autocomplete) by
# reading the keys of up to three million rows in the time range on screen,
# once per map column per page. The list changes rarely, and the sample is not
# exact to begin with: ClickHouse and hotdata sample different rows and can
# name different keys for the same range.
#
# The bridge keeps one list per map column and row limit: the keys the table
# has a column of its own for (a stream table gets one per key its first rows
# held) together with the keys such queries found. It is served for
# BRIDGE_KEYS_SECS (default 300; 0 turns this off and every query runs) to a
# query whose time range is no longer than the longest one scanned so far: a
# list from fifteen minutes does not answer for a day, and a longer range is
# scanned and adds what it finds. Within that, the list is served whatever
# range is asked for, so a key can show where the range holds no row with it,
# and a key that first appears takes up to BRIDGE_KEYS_SECS to show.
#
# Only the query as ClickStack writes it with a time range and nothing else is
# answered this way. One with any other filter runs as it is, and the keys an
# empty scan found (none) are not kept.
KEYS_SECS = float(os.environ.get("BRIDGE_KEYS_SECS", "300"))
_F = r"fromUnixTimestamp64Milli\(\s*(\d+)\s*\)"
_TIME_COLUMN = r"[`\"]?Timestamp(?:Time)?[`\"]?"
_KEYS_QUERY = re.compile(
    r"(?is)^\s*WITH\s+sampledKeys\s+AS\s*\(\s*SELECT\s+getSubcolumn\(\s*[`\"]?(\w+)[`\"]?\s*,\s*'keys'\s*\)\s+AS\s+keys\s+"
    r"FROM\s+[`\"]?(\w+)[`\"]?\s*\.\s*[`\"]?(\w+)[`\"]?\s+"
    r"WHERE\s*\(\s*" + _TIME_COLUMN + r"\s*>=?\s*" + _F + r"\s+AND\s+" + _TIME_COLUMN + r"\s*<=?\s*" + _F + r"\s*\)\s*"
    r"LIMIT\s+(\d+)\s*\)\s*"
    r"SELECT\s+groupUniqArrayArray\((\d+)\)\(keys\)\s+AS\s+(\w+)\s+FROM\s+sampledKeys\s*$")
_KEYS = {}        # (database, table, map column, rows, limit) -> (expires, [keys], longest range scanned in ms)
_KEYS_LOCKS = {}  # the same key -> the lock its scans take, so one runs at a time
_KEYS_LOCK = threading.Lock()


def schema_keys(db, table, column):
    """The keys of map `column` that the table keeps a column of their own for."""
    entry = CATALOG.known().get((db, table))
    if not entry or column not in entry[0].names or not pa.types.is_map(entry[0].field(column).type):
        return []
    prefix = column + "."
    return [name[len(prefix):] for name in entry[0].names if name.startswith(prefix)]


def map_keys(sql, run):
    """The answer to a key-listing query from the kept list, or None when `sql` is not one."""
    m = _KEYS_QUERY.match(sql) if KEYS_SECS > 0 else None
    if not m:
        return None
    column, db, table = m.group(1), m.group(2), m.group(3)
    span, rows, limit, alias = int(m.group(5)) - int(m.group(4)), int(m.group(6)), int(m.group(7)), m.group(8)
    key = (db, table, column, rows, limit)

    def kept():
        entry = _KEYS.get(key)
        return entry if entry and entry[0] > time.time() and entry[2] >= span else None

    with _KEYS_LOCK:
        entry = kept()
        scanning = _KEYS_LOCKS.setdefault(key, threading.Lock())
    how = "keys"
    if entry is None:
        with scanning:  # one scan at a time; the others then find its list
            with _KEYS_LOCK:
                entry = kept()
            if entry is None:
                how = None
                found = run().column(0)[0].as_py() or []
                with _KEYS_LOCK:
                    old = _KEYS.get(key)
                    live = old if old and old[0] > time.time() else None
                    keys, seen = [], set()
                    for k in schema_keys(db, table, column) + (live[1] if live else []) + found:
                        if k not in seen:
                            seen.add(k)
                            keys.append(k)
                    entry = (live[0] if live else time.time() + KEYS_SECS, keys, max(span, live[2] if live else 0))
                    if found:  # a scan that found nothing says nothing about the table
                        _KEYS[key] = entry
    LAST.how = how
    return pa.table({alias: pa.array([entry[1][:limit]], pa.list_(pa.string()))})


# ClickStack suggests a filter's values (the dropdown under the search box) by
# sampling: the values of a handful of attributes from up to three million rows
# in the time range, reduced with groupUniqArray(20) to at most twenty each.
# Which twenty is whatever the engine meets first, so the answer is a random
# sample to begin with, and the same question asked a few seconds later is
# answered with another sample of nearly the same rows. It is also the slowest
# thing ClickStack asks on a small range (150 to 250 ms), and a page asks it
# again with every refresh and every change of a filter.
#
# The bridge keeps the answer for BRIDGE_SAMPLE_CACHE_SECS (default 60; 0 turns
# this off and every query runs) and serves it to the same query on the next
# request. The time range moves with the clock (ClickStack's window ends now),
# so the key does not hold the bounds as written: it holds the window's length
# and the minute its end falls in (the period is the setting, not a minute). A
# query is served only an answer whose window had the same length and ended in
# the same period, so what it is served is a sample of a window shifted by less
# than one period, and at most one period old. Both the table and the column
# expressions are part of the key, so another table, column, key, row limit or
# window length is another answer. A window shorter than ten periods is not
# kept: a shift of one period is too much of a short window.
#
# Only the query in the form ClickStack writes it is matched: a CTE named
# sampledData over one table, with a time range and nothing else, and columns
# that are a column or one key of a map column. Anything else runs as it is, and
# so does one that finds no value at all (a sample of an empty range says
# nothing about the table). Answers are small (a row of short lists); they are
# kept in the order they were made, up to an eighth of BRIDGE_CACHE_MB, the
# oldest dropped first. The key lists above are kept by their own setting.
SAMPLE_CACHE_SECS = float(os.environ.get("BRIDGE_SAMPLE_CACHE_SECS", "60"))
SAMPLE_CACHE_BYTES = int(float(os.environ.get("BRIDGE_CACHE_MB", "256")) * 2**20) // 8
_ITEM = r"[`\"]?\w+[`\"]?(?:\[\s*'[^'\\]*'\s*\])?\s+AS\s+param\d+"
_AGG = r"groupUniqArray\(\s*\d+\s*\)\(\s*param\d+\s*\)\s+AS\s+param\d+"
_SAMPLE_VALUES = re.compile(
    r"(?is)^\s*WITH\s+sampledData\s+AS\s*\(\s*SELECT\s+" + _ITEM + r"(?:\s*,\s*" + _ITEM + r")*\s+"
    r"FROM\s+[`\"]?\w+[`\"]?\s*\.\s*[`\"]?\w+[`\"]?\s+"
    r"WHERE\s*\(\s*" + _TIME_COLUMN + r"\s*>=?\s*" + _F + r"\s+AND\s+" + _TIME_COLUMN + r"\s*<=?\s*" + _F + r"\s*\)\s*"
    r"LIMIT\s+\d+\s*\)\s*"
    r"SELECT\s+" + _AGG + r"(?:\s*,\s*" + _AGG + r")*\s+FROM\s+[`\"]?sampledData[`\"]?\s*$")
_FROM_TIME = re.compile(_F)
_SAMPLES = collections.OrderedDict()  # key -> (expires, table), oldest first
_SAMPLES_LOCK = threading.Lock()
_samples_bytes = 0


def sample_values(sql, run, now=None):
    """The answer to a value-suggestion query from the kept one, or None when
    `sql` is not one (or the setting is off). `run` answers it from hotdata."""
    global _samples_bytes
    if SAMPLE_CACHE_SECS <= 0:
        return None
    m = _SAMPLE_VALUES.match(sql)
    if not m:
        return None
    lo, hi = (int(n) for n in _FROM_TIME.findall(sql))
    period = SAMPLE_CACHE_SECS * 1000
    if hi - lo < 10 * period:
        return None
    # The bounds are the only time literals the pattern lets through.
    key = (_FROM_TIME.sub("?", sql), hi - lo, int(hi // period))
    now = time.time() if now is None else now
    with _SAMPLES_LOCK:
        entry = _SAMPLES.get(key)
        if entry and entry[0] > now:
            LAST.how = "sample"
            return entry[1]
    table = run()
    size = table.nbytes
    if size <= SAMPLE_CACHE_BYTES // 8 and table.num_rows and any(c[0].as_py() for c in table.columns):
        with _SAMPLES_LOCK:
            old = _SAMPLES.pop(key, None)
            if old:
                _samples_bytes -= old[1].nbytes
            _SAMPLES[key] = (now + SAMPLE_CACHE_SECS, table)
            _samples_bytes += size
            for k in list(_SAMPLES):
                if _samples_bytes <= SAMPLE_CACHE_BYTES and _SAMPLES[k][0] > now:
                    break
                _samples_bytes -= _SAMPLES.pop(k)[1].nbytes
    return table


# A rollup answers whole buckets; the part of a time range that cuts into a
# bucket at either end is read from the table. ClickStack's dashboards ask for
# ranges to the millisecond, so every chart and table reads both ends raw.
# With BRIDGE_SNAP_SECS set to the rollup's bucket width (off by default), an
# aggregate's range is widened to whole buckets: the lower bound moves down
# and the upper bound up, by less than one bucket each. The answer then covers
# up to that much more time than was asked for, which is why this is a choice
# and not the default. Only queries with a GROUP BY and a bound at each end
# are widened; row listings keep their range.
SNAP_SECS = int(os.environ.get("BRIDGE_SNAP_SECS", "0"))
_TS = r"(?<![\w.`\"])[`\"]?Timestamp[`\"]?"
_TS_BOUND = re.compile(_TS + r"\s*(>=|<=|>|<)\s*fromUnixTimestamp64Milli\(\s*(\d+)\s*\)")


def snap_window(sql, secs):
    code = without_strings(sql)
    if not re.search(r"(?i)\bGROUP\s+BY\b", code):
        return sql
    ops = {m.group(1)[0] for m in _TS_BOUND.finditer(code)}
    if ops != {">", "<"}:
        return sql
    width = secs * 1000

    def bound(m):
        op, ms = m.group(1), int(m.group(2))
        if op[0] == ">":  # every lower bound, to the start of its bucket, inclusive
            return f"Timestamp >= fromUnixTimestamp64Milli({ms // width * width})"
        # every upper bound, to the end of its bucket, exclusive
        end = -(-(ms + (1 if op == "<=" else 0)) // width) * width
        return f"Timestamp < fromUnixTimestamp64Milli({end})"
    return outside_strings(sql, lambda part: _TS_BOUND.sub(bound, part))


# ClickStack searches text for a word with hasToken(lower(col), lower('word')).
# hotdata has no hasToken (the query fails: "Invalid function 'hastoken'"),
# but its has_tokens(col, 'word') is that test: both split text at every
# character that is not a letter or digit, and has_tokens compares lowercased.
# It is also the predicate hotdata's text index prunes row groups for.
#
# Only a word of ASCII letters and digits is rewritten, where the two agree
# exactly. The case-sensitive hasToken(col, 'Word') is left alone, as
# has_tokens would match more than it does.
REWRITE_HAS_TOKEN = os.environ.get("BRIDGE_REWRITE_HAS_TOKEN", "1") != "0"
_COLUMN = r"((?:[`\"]?\w+[`\"]?\.)?[`\"]?\w+[`\"]?)"
_HAS_TOKEN = re.compile(
    r"(?i)\b(?:hasToken\(\s*lower\(\s*" + _COLUMN + r"\s*\)\s*,\s*(?:lower\(\s*('[A-Za-z0-9]+')\s*\)|('[a-z0-9]+'))\s*\)"
    r"|hasTokenCaseInsensitive\(\s*" + _COLUMN + r"\s*,\s*('[A-Za-z0-9]+')\s*\))")


def rewrite_has_token(sql):
    def call(m):
        column = m.group(1) or m.group(4)
        # A bare word against a lowercased column matches only if it is lower case itself.
        if m.group(3) and m.group(3) != m.group(3).lower():
            return m.group(0)
        word = m.group(2) or m.group(3) or m.group(5)
        return f"has_tokens({column}, {word.lower()})"
    return _HAS_TOKEN.sub(call, sql)


# ClickStack lists a column's values (the service names on its Services page)
# with groupUniqArray(N)(col) over every row in the time range. Grouping by the
# column first names the same values, and is a query hotdata answers from a
# rollup when the column is one of its dimensions, instead of reading every row
# in the range. BRIDGE_REWRITE_UNIQ_VALUES=0 turns it off.
#
# Only the whole query in exactly this form is rewritten: one column, one
# table, a WHERE and nothing after it.
REWRITE_UNIQ_VALUES = os.environ.get("BRIDGE_REWRITE_UNIQ_VALUES", "1") != "0"
_NAME = r"[`\"]?\w+[`\"]?"
_UNIQ_VALUES = re.compile(
    r"(?is)^\s*SELECT\s+groupUniqArray\(\s*(\d+)\s*\)\(\s*(" + _NAME + r")\s*\)\s+AS\s+(" + _NAME + r")\s+"
    r"FROM\s+(" + _NAME + r"\s*\.\s*" + _NAME + r")\s+(WHERE\s.+?)\s*;?\s*$")
_CLAUSE = re.compile(r"(?i)\b(?:SELECT|GROUP\s+BY|ORDER\s+BY|HAVING|LIMIT|UNION|SETTINGS|FORMAT|JOIN|ARRAY\s+JOIN|SAMPLE|WINDOW|QUALIFY)\b")


def rewrite_uniq_values(sql):
    m = _UNIQ_VALUES.match(sql)
    if not m or _CLAUSE.search(without_strings(m.group(5))):
        return sql
    limit, column, alias, table, where = m.groups()
    return (f"SELECT groupUniqArray({limit})({column}) AS {alias} FROM "
            f"(SELECT {column}, count() AS bridge_rows FROM {table} {where} GROUP BY {column})")


def rewrite(sql):
    """Every rewrite, in order. Each returns the SQL unchanged when it does not apply."""
    if REWRITE_UNIQ_VALUES and "groupuniqarray" in sql.lower():
        sql = rewrite_uniq_values(sql)
    if REWRITE_HAS_TOKEN and "hastoken" in sql.lower():
        sql = rewrite_has_token(sql)
    if REWRITE_TIMESTAMP_TIME and "TimestampTime" in sql and _one_table_with(sql, ("Timestamp", "TimestampTime")):
        sql = rewrite_timestamp_time(sql)
    if SNAP_SECS > 0:
        sql = snap_window(sql, SNAP_SECS)
    return sql


_TABLE_REF = re.compile(r"(?is)\b(?:FROM|JOIN)\s+[`\"]?(\w+)[`\"]?\s*\.\s*[`\"]?(\w+)[`\"]?")


def _one_table_with(sql, columns):
    """Whether `sql` reads exactly one table (however often it names it) and
    that table has every one of `columns`. With two tables a bare column name
    could be either's, and the rewrites do not tell them apart."""
    tables = {(m.group(1), m.group(2)) for m in _TABLE_REF.finditer(without_strings(sql))}
    if len(tables) != 1:
        return False
    entry = CATALOG.known().get(next(iter(tables)))
    return bool(entry) and all(c in entry[0].names for c in columns)


# ---------------------------------------------------------------------------
# One answer for the same question
# ---------------------------------------------------------------------------

# ClickStack repeats itself: several components of a page send the same query,
# and a refresh sends it again (a pass over its pages sends each distinct query
# about four times). Two things follow from that:
#
# * Requests for a query that is already running wait for that run and share
#   its answer (BRIDGE_SHARE=0 turns it off). A waiter's answer is as old as
#   the run it joined, never older, and a refusal reaches every waiter.
# * The answer to a query whose whole time range is in the past is kept for
#   BRIDGE_CACHE_SECS when that is set (off by default), up to BRIDGE_CACHE_MB
#   of them. Rows that arrive late for that range are missed until it expires,
#   and telemetry does arrive late, which is why this is a choice. A range
#   counts as past when it has an upper bound, written as a number, and every
#   time the query names is BRIDGE_CACHE_CLOSED_SECS (default 120) behind the
#   clock; a query that reads now(), or has no upper bound, never does.
SHARE = os.environ.get("BRIDGE_SHARE", "1") != "0"
CACHE_SECS = float(os.environ.get("BRIDGE_CACHE_SECS", "0"))
CACHE_BYTES = int(float(os.environ.get("BRIDGE_CACHE_MB", "256")) * 2**20)
CACHE_CLOSED_SECS = float(os.environ.get("BRIDGE_CACHE_CLOSED_SECS", "120"))
_TIME_LITERAL = re.compile(r"(?i)\b(fromUnixTimestamp64Milli|fromUnixTimestamp|toDateTime64|toDateTime)\(\s*(\d+)")
_CLOCK = re.compile(r"(?i)\b(now|now64|today|yesterday|currentTimestamp)\s*\(")


_UPPER_BOUND = re.compile(r"(?i)<=?\s*(?:fromUnixTimestamp64Milli|fromUnixTimestamp|toDateTime64|toDateTime)\(\s*\d+")


def window_is_past(sql, now=None):
    """Whether `sql` reads a time range that is closed and lies at least
    CACHE_CLOSED_SECS in the past."""
    code = without_strings(sql)
    if _CLOCK.search(code) or not _UPPER_BOUND.search(code):
        return False
    bounds = [int(n) / (1000 if name.lower() == "fromunixtimestamp64milli" else 1)
              for name, n in _TIME_LITERAL.findall(code)]
    return bool(bounds) and max(bounds) < (now or time.time()) - CACHE_CLOSED_SECS


class Answers:
    """Runs each distinct query once at a time, and keeps past windows' answers."""

    def __init__(self):
        self.lock = threading.Lock()
        self.running = {}  # key -> [Event, table or None, error or None]
        self.kept = {}     # key -> (expires, table), oldest first
        self.kept_bytes = 0

    def get(self, key, sql, run):
        """-> (table, "hit" | "shared" | None)."""
        with self.lock:
            hit = self.kept.get(key)
            if hit and hit[0] > time.time():
                return hit[1], "hit"
            slot = self.running.get(key) if SHARE else None
            if slot is None:
                slot = self.running[key] = [threading.Event(), None, None]
                mine = True
            else:
                mine = False
        if not mine:
            # As long as the run itself may take: its waits on a busy hotdata, then the query.
            if not slot[0].wait(timeout=OVERLOAD_WAIT_SECS + QUERY_TIMEOUT_SECS + 10):
                raise CHError("the query this one was waiting on did not finish", 159, "TIMEOUT_EXCEEDED", 504)
            if slot[2] is not None:
                raise slot[2]
            return slot[1], "shared"
        try:
            slot[1] = run()
            return slot[1], None
        except BaseException as e:
            slot[2] = e
            raise
        finally:
            with self.lock:
                if self.running.get(key) is slot:
                    del self.running[key]
                if slot[1] is not None and CACHE_SECS > 0 and window_is_past(sql):
                    self._keep(key, slot[1])
            slot[0].set()

    def _keep(self, key, table):
        size = table.nbytes
        if size > CACHE_BYTES // 8:
            return
        old = self.kept.pop(key, None)
        if old:
            self.kept_bytes -= old[1].nbytes
        self.kept[key] = (time.time() + CACHE_SECS, table)
        self.kept_bytes += size
        now = time.time()
        for k in list(self.kept):
            if self.kept_bytes <= CACHE_BYTES and self.kept[k][0] > now:
                break
            self.kept_bytes -= self.kept.pop(k)[1].nbytes


ANSWERS = Answers()
LAST = threading.local()  # how the current request's answer was come by, for the log


# ---------------------------------------------------------------------------
# Rollups
# ---------------------------------------------------------------------------

# ClickStack's charts are counts, sums and percentiles by time bucket and by a
# few columns. hotdata answers those from a rollup when the table has one, and
# from the table when it does not, which is much slower.
#
# `bridge.py --declare-rollups` declares them, waits until they are built and
# exits. With BRIDGE_DECLARE_ROLLUPS=1 the bridge declares them when it starts, for
# each table that has the columns of ClickStack's log or trace table, at each
# width in BRIDGE_ROLLUP_SECS (default 15). It uses the database's rollup
# routes (/v1/databases/{id}/rollups; needs a Hotdata version that has them), so HOTDATA_API_KEY
# needs write access to the database and nothing more. One already declared
# is left alone, so this is safe to run on every start.
DECLARE_ROLLUPS = os.environ.get("BRIDGE_DECLARE_ROLLUPS") == "1"
ROLLUP_SECS = [int(x) for x in os.environ.get("BRIDGE_ROLLUP_SECS", "15").split(",") if x.strip()]
ROLLUP_SHAPES = [
    # Log search: the volume histogram by severity, and counts by service.
    {"needs": {"Timestamp", "SeverityText", "ServiceName", "Body"},
     "dimensions": ["ServiceName", "SeverityText"], "measures": [{"kind": "count"}]},
    # Trace search and the Services pages: rates, errors, totals and latency
    # percentiles by service, endpoint, kind and status.
    {"needs": {"Timestamp", "SpanName", "SpanKind", "StatusCode", "ServiceName", "Duration"},
     "dimensions": ["ServiceName", "SpanName", "SpanKind", "StatusCode"],
     "measures": [{"kind": "count"}, {"kind": "numeric", "column": "Duration"},
                  {"kind": "approx_percentile", "column": "Duration", "centroids": 100}]},
]


def rollups_wanted(tables, widths):
    """The declarations for `tables` ({(schema, table): (arrow schema, rows)}), one per shape and width."""
    wanted = []
    for (db, name), (schema, _) in sorted(tables.items()):
        for shape in ROLLUP_SHAPES:
            if shape["needs"] <= set(schema.names):
                wanted += [{"schema_name": db, "table_name": name, "time_column": "Timestamp", "bucket_width_secs": w,
                            "dimensions": shape["dimensions"], "measures": shape["measures"]} for w in widths]
    return wanted


def _hotdata_json(method, path, body=None):
    """One call to the database's rollup routes: GET lists them, POST declares `body`. -> (status, parsed body)."""
    try:
        if method == "GET":
            # The models' own to_json() fails on their datetime fields; a JSON-mode dump does not.
            return 200, _ROLLUPS.list_rollups(DATABASE_ID, _request_timeout=QUERY_TIMEOUT_SECS).model_dump(mode="json", by_alias=True)
        declared = _ROLLUPS.declare_rollup(DATABASE_ID, hotdata.DeclareRollupRequest.from_dict(body),
                                           _request_timeout=QUERY_TIMEOUT_SECS)
        return 201, declared.model_dump(mode="json", by_alias=True)
    except hotdata.ApiException as e:
        return e.status or 503, {"error": {"message": _error_message(e)[:300]}}


ROLLUP_POLL_SECS = 3


def wait_for_rollups(call=None, sleep=time.sleep, seconds=7200):
    """Wait until every rollup the bridge wants has been built. -> [(table, width, status)],
    each `ready` unless a build failed or `seconds` ran out."""
    call = call or _hotdata_json
    wanted = {(w["schema_name"], w["table_name"], w["bucket_width_secs"])
              for w in rollups_wanted(CATALOG.get(), ROLLUP_SECS)}
    deadline = time.time() + seconds
    while True:
        status, listing = call("GET", f"/v1/databases/{DATABASE_ID}/rollups")
        if status != 200:
            # A listing hotdata did not give (it is busy) says nothing about the rollups.
            if time.time() > deadline:
                return [(table, width, f"cannot list rollups: HTTP {status}") for _, table, width in sorted(wanted)]
            sleep(ROLLUP_POLL_SECS)
            continue
        rollups = (listing.get("rollups") if isinstance(listing, dict) else None) or []
        states = {(r.get("schema_name"), r.get("table_name"), r.get("bucket_width_secs")): r.get("status") for r in rollups}
        mine = [(key[1], key[2], states.get(key, "not declared")) for key in sorted(wanted)]
        if all(state == "ready" for _, _, state in mine) or time.time() > deadline \
                or any(state in ("build_failed", "needs_rebuild", "not declared") for _, _, state in mine):
            return mine
        sleep(ROLLUP_POLL_SECS)


def declare_rollups(call=None, sleep=time.sleep):
    """Declare each wanted rollup that is not declared yet. -> [(table, width, outcome)].

    `call(method, path, body) -> (status, parsed json)`; the default talks to hotdata."""
    call = call or _hotdata_json
    routes = f"/v1/databases/{DATABASE_ID}/rollups"
    status, listing = call("GET", routes)
    if status != 200:
        message = ((listing or {}).get("error") or {}).get("message", "") if isinstance(listing, dict) else ""
        return [("*", 0, f"cannot list rollups: HTTP {status} {message}".strip() +
                 (" (the API key needs access to the database)" if status in (401, 403) else "") +
                 (" (this Hotdata version has no rollup routes; upgrade Hotdata)" if status == 404 else ""))]
    declared = {(r.get("schema_name"), r.get("table_name"), r.get("bucket_width_secs"))
                for r in (listing.get("rollups") if isinstance(listing, dict) else listing) or []}
    outcomes = []
    for want in rollups_wanted(CATALOG.get(), ROLLUP_SECS):
        key = (want["schema_name"], want["table_name"], want["bucket_width_secs"])
        if key in declared:
            outcomes.append((key[1], key[2], "already declared"))
            continue
        for attempt in range(8):
            status, out = call("POST", routes, want)
            # Another operation holds the table (a load, a compaction): it is released shortly.
            if status != 409:
                break
            sleep(min(60, 5 * (attempt + 1)))
        ok = status in (200, 201, 202)
        message = "" if ok else ((out or {}).get("error") or {}).get("message", "")[:200]
        outcomes.append((key[1], key[2], "declared" if ok else f"HTTP {status} {message}".strip()))
    return outcomes


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def log(entry):
    with LOG_LOCK, open(LOG_PATH, "a") as f:
        f.write(json.dumps(entry) + "\n")


class Server(ThreadingHTTPServer):
    # socketserver's backlog is 5. ClickStack opens many connections at once,
    # and one the kernel cannot queue while the accept loop is busy gets no
    # answer (reset on macOS) with nothing wrong at hotdata.
    request_queue_size = 1024


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ClickHouse-hotdata-bridge"
    # A reply is written as headers, then body. With Nagle's algorithm on, the
    # body waits for the client's delayed ACK: about 40 ms on every request
    # after the first on a kept connection.
    disable_nagle_algorithm = True

    def log_message(self, *args):  # the JSONL log replaces the access log
        pass

    def cors(self):
        self.send_header("Access-Control-Allow-Origin", self.headers.get("Origin", "*"))
        self.send_header("Access-Control-Allow-Credentials", "true")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Expose-Headers", "*")

    def do_OPTIONS(self):
        self.send_response(204)
        self.cors()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        if urllib.parse.urlsplit(self.path).path in ("/ping", "/replicas_status") and "query" not in self.path:
            return self.reply(200, TEXT_PLAIN, b"Ok.\n", {})
        self.handle_query()

    do_POST = do_GET

    def reply(self, status, ctype, body, extra):
        self.send_response(status)
        self.cors()
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-ClickHouse-Server-Display-Name", "hotdata-bridge")
        self.send_header("X-ClickHouse-Timezone", "UTC")
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def handle_query(self):
        started = time.time()
        sql = fmt = None
        query_id = None
        LAST.queued = LAST.refused = 0
        try:
            raw, params, url_args = parse_request(self)
            query_id = url_args.get("query_id") or str(uuid.uuid4())
            if not raw:
                return self.reply(200, TEXT_PLAIN, b"Ok.\n", {})
            sql, fmt = split_format(substitute_params(raw, params), url_args)
            LAST.how = None
            table = answer(sql, url_args)
            elapsed = time.time() - started
            ctype, body = render(table, fmt, url_args, elapsed)
            summary = json.dumps({"read_rows": str(table.num_rows), "read_bytes": "0", "written_rows": "0",
                                  "written_bytes": "0", "total_rows_to_read": str(table.num_rows),
                                  "result_rows": str(table.num_rows), "result_bytes": str(len(body)),
                                  "elapsed_ns": str(int(elapsed * 1e9))})
            extra = {"X-ClickHouse-Format": fmt, "X-ClickHouse-Query-Id": query_id, "X-ClickHouse-Summary": summary}
            rollup = (table.schema.metadata or {}).get(b"hotdata.rollup")
            if rollup:
                extra["X-Hotdata-Rollup"] = rollup.decode()
            self.reply(200, ctype, body, extra)
            entry = {"t": started, "ms": round(elapsed * 1000), "ok": True, "format": fmt, "rows": table.num_rows,
                     "sql": sql}
            if LAST.how:
                entry["answer"] = LAST.how
            if rollup:
                entry["rollup"] = rollup.decode()
            log({**entry, **_waits()})
        except CHError as e:
            msg = f"Code: {e.code}. DB::Exception: {e}. ({e.name}) (version {VERSION})\n"
            extra = {"X-ClickHouse-Exception-Code": str(e.code), "X-ClickHouse-Query-Id": query_id or ""}
            if isinstance(e, Overloaded):
                extra["Retry-After"] = str(max(1, round(e.retry_after)))
            self.reply(e.status, TEXT_PLAIN, msg.encode(), extra)
            log({"t": started, "ms": round((time.time() - started) * 1000), "ok": False, "format": fmt,
                 "error": str(e), "sql": sql, **_waits()})
        except Exception as e:  # noqa: BLE001 - keep serving; report as a ClickHouse error
            traceback.print_exc()
            msg = f"Code: 1001. DB::Exception: bridge: {e}. (STD_EXCEPTION) (version {VERSION})\n"
            self.reply(500, TEXT_PLAIN, msg.encode(), {"X-ClickHouse-Exception-Code": "1001"})
            log({"t": started, "ok": False, "error": f"bridge: {e}", "sql": sql})


if __name__ == "__main__":
    if "--declare-rollups" in sys.argv[1:]:
        # Declare ClickStack's rollups, wait until they are built, and leave:
        # the one-off form of BRIDGE_DECLARE_ROLLUPS, for a setup script.
        failed = False
        for table, width, outcome in declare_rollups():
            print(f"rollup {table} {width}s: {outcome}")
            failed |= outcome not in ("declared", "already declared")
        for table, width, state in [] if failed else wait_for_rollups():
            print(f"rollup {table} {width}s: {state}")
            failed |= state != "ready"
        sys.exit(1 if failed else 0)
    print(f"ClickHouse bridge on :{PORT} -> {HOTDATA_URL} database {DATABASE_ID}", file=sys.stderr)
    if DECLARE_ROLLUPS:
        def declare():
            try:
                for table, width, outcome in declare_rollups():
                    print(f"rollup {table} {width}s: {outcome}", file=sys.stderr)
            except Exception as e:  # noqa: BLE001 - the bridge serves without rollups
                print(f"rollups not declared: {e}", file=sys.stderr)
        threading.Thread(target=declare, daemon=True).start()
    Server(("0.0.0.0", PORT), Handler).serve_forever()
