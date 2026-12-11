# clickstack-hotdata

`bridge.py` is a ClickHouse-compatible HTTP endpoint backed by Hotdata. Your ClickStack (HyperDX)
connects to it as if it were ClickHouse; the queries run on Hotdata.

```
browser ─▶ ClickStack app ─▶ its ClickHouse proxy ─▶ bridge (:8123) ─▶ Hotdata /v1/query
                                                          └▶ system.* answered locally (from the schemas)
```

## Before you start

You need:

- A running ClickStack. The bridge was tested with ClickStack 2.44.0.
- A Hotdata URL and API key.
- A Hotdata database with ClickStack's OTel tables in schema `default`: `otel_logs`, `otel_traces`,
  `otel_metrics_gauge`, `otel_metrics_sum` and `otel_metrics_histogram`. See [Load your data](#load-your-data).
- Docker.

The bridge serves one Hotdata database and has **no authentication** (it listens on `0.0.0.0:8123`). Run it
only on a private network or on localhost, and do not publish its port to the internet.

## 1. Run the bridge

Build the image from a release tag, then run it:

```bash
docker build -t clickstack-hotdata \
  https://github.com/hotdata-dev/clickstack-hotdata.git#v0.1.1

docker run -d --name hotdata-bridge -p 127.0.0.1:8123:8123 \
  -e HOTDATA_URL=https://<your-hotdata-url> \
  -e HOTDATA_API_KEY=<key> \
  -e HOTDATA_DATABASE_ID=<database id> \
  clickstack-hotdata
```

`HOTDATA_WORKSPACE` is optional.

Check it:

```bash
curl http://127.0.0.1:8123/ping     # Ok.
docker logs -f hotdata-bridge       # one log line per query
```

## 2. Connect your ClickStack

1. In ClickStack, open Team Settings and add a connection under Connections ([field reference](https://clickhouse.com/docs/clickstack/managing/config)):

   | Field | Value |
   |---|---|
   | Connection Name | `hotdata` |
   | Host | the bridge address, as ClickStack sees it, with the port (see below) |
   | Username | `default` |
   | Password | empty |

2. In Team Settings, add the sources under Sources. Create a Logs, a Traces and a Metrics source with
   Server Connection `hotdata` and database `default`. The column expressions are in
   [deploy/clickstack-sources.json](deploy/clickstack-sources.json), in the key format that `DEFAULT_SOURCES`
   takes, not the UI labels. For example `timestampValueExpression` is the Timestamp Column. The same file's
   content is `DEFAULT_SOURCES` in [deploy/compose.yaml](deploy/compose.yaml), which a new ClickStack reads
   (with `DEFAULT_CONNECTIONS`) at start.

The bridge address depends on where ClickStack runs:

| ClickStack runs | Host |
|---|---|
| In Docker, on the same Docker network as the bridge | `http://<bridge container name>:8123` |
| In Docker, bridge on the host | `http://host.docker.internal:8123` |
| On the host, not in Docker | `http://127.0.0.1:8123` |
| On another machine | `http://<bridge host>:8123`, on a private network only |

ClickStack sets its session cookie for the address in `FRONTEND_URL`. Open the UI on exactly that host and
port; with `http://localhost:8080` set, a browser on `http://127.0.0.1:8080` logs in but every `/api` call stays 401.

To run a new ClickStack and the bridge together instead, use the Docker Compose example in
[deploy/README.md](deploy/README.md).
To run Hotdata, the bridge and ClickStack in Kubernetes (tested on Talos), see
[deploy/kubernetes/README.md](deploy/kubernetes/README.md).

## Load your data

The data must be in Hotdata, in schema `default` of your database, with ClickStack's OTel table layout.
Load the five tables with your usual Hotdata ingest, for example Parquet files exported from ClickHouse.

## Hotdata settings for ClickStack

Do these on the Hotdata side:

- Turn the engine's liquid cache off (`runtimedb.liquidCache.enabled=false` in the `hotdata-core` chart). It was faster, and under load the cache-on engine ran out of memory
  in our tests.
- Load the logs' `Body` column as indexed text. It makes word search about 30% faster.
- Leave the engine's ID index off. It made trace lookups slower.
- After the data is loaded, declare the rollups once. It waits until they are built:

  ```bash
  docker exec hotdata-bridge python bridge.py --declare-rollups
  ```

  Or set `BRIDGE_DECLARE_ROLLUPS=1` on the bridge to do it at start.

## Bridge settings

| Variable | Default | Meaning |
|---|---|---|
| `HOTDATA_URL` | `http://localhost:3000` | Hotdata API address |
| `HOTDATA_API_KEY` | none | API key |
| `HOTDATA_WORKSPACE` | none | Workspace |
| `HOTDATA_DATABASE_ID` | required | Database that holds the OTel tables |
| `BRIDGE_PORT` | `8123` | Listen port |
| `BRIDGE_MAX_CONCURRENT` | `2` | Queries in flight to Hotdata. `0` is no cap. 2 was best on a 4-CPU engine; a larger engine may want more |
| `BRIDGE_REFUSED_QUEUE` | `1` | Retry refused queries in order. `0` turns the queue off |
| `BRIDGE_OVERLOAD_WAIT_SECS` | `600` | How long a query waits |
| `BRIDGE_SAMPLE_CACHE_SECS` | `60` | Keep ClickStack's value suggestions (the dropdown under the search box). `0` turns it off |
| `BRIDGE_KEYS_SECS` | `300` | Keep attribute key lists |
| `BRIDGE_CACHE_MB` | `256` | Memory for the caches |
| `BRIDGE_RESULT_MAX_ROWS` / `BRIDGE_RESULT_MAX_MB` | `1000000` / `64` | Largest answer the bridge returns |

By default ClickStack waits in the queue under load instead of getting errors. The cost is slow answers
under load.

## Limitations

- One Hotdata database, no authentication, and each answer is built in memory (no streaming).
- Tested: log search, trace search, trace waterfall, Services dashboard, chart explorer and service map.
  Not tried: alerts, dashboards built in the UI, sessions, Kubernetes and PromQL pages, histogram metric
  charts, and pre-aggregated `-Merge` tables.
- `system.*` queries are answered by one pattern per query shape ClickStack sends. Any other `system.*`
  query fails with `NOT_IMPLEMENTED` (code 48), so a new ClickStack version that sends a new shape fails
  visibly.

## How a request is answered

| Request | Answered by |
|---|---|
| Ordinary ClickHouse SQL | Hotdata, `"dialect": "clickhouse"` (translated server-side), Arrow back |
| `system.*` | Emulated in the bridge from the Hotdata schemas |
| `DESCRIBE`, `SHOW DATABASES / TABLES`, `version()`, `EXPLAIN ESTIMATE` | Emulated in the bridge from the same schemas |

Formats: `JSON`, `JSONCompact`, `JSONEachRow`, `JSONCompactEachRow[WithNames[AndTypes]]`,
`TabSeparated[Raw|WithNames…]`. Column types come from the Arrow schema. Honors
`date_time_output_format=iso` and `output_format_json_quote_64bit_integers`.
Request shapes: `?query=`, body, and multipart (`param_*` fields) with `{name:Type}`
placeholders. A value is filled in as a literal of its type: a number has to be a number,
an `Array` may hold only literals, and a date, time, UUID or Decimal is cast to its type.
Errors are returned in ClickHouse's `Code: N. DB::Exception: …` shape.

## Development

See [CONTRIBUTING.md](CONTRIBUTING.md).
