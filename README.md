# clickstack-hotdata

[![Image](https://github.com/hotdata-dev/clickstack-hotdata/actions/workflows/image.yml/badge.svg)](https://github.com/hotdata-dev/clickstack-hotdata/actions/workflows/image.yml)

Run [ClickStack](https://clickhouse.com/docs/use-cases/observability/clickstack) (HyperDX) on
[Hotdata](https://hotdata.dev) instead of ClickHouse.

`clickstack-hotdata` is a small bridge: a ClickHouse-compatible HTTP endpoint backed by Hotdata. ClickStack
connects to it as if it were ClickHouse, and the queries run on Hotdata. ClickStack itself is not changed.

```
browser ─▶ ClickStack app ─▶ its ClickHouse proxy ─▶ bridge (:8123) ─▶ Hotdata /v1/query
                                                          └▶ system.* answered locally (from the schemas)
```

![ClickStack log search running on Hotdata: a histogram by severity and a table of log lines](docs/images/clickstack-logs-search.png)

*ClickStack's log search, answered by Hotdata cloud through the bridge: 988,959 log rows scanned.*

<details>
<summary>Services dashboard</summary>

![ClickStack Services dashboard running on Hotdata: error rate, throughput, latency and the most time-consuming endpoints](docs/images/clickstack-services-dashboard.png)

</details>

## Contents

- [Benchmark](#benchmark)
- [Quick start](#quick-start)
- [Requirements](#requirements)
- [Install](#install)
- [Load your data](#load-your-data)
- [Connect your ClickStack](#connect-your-clickstack)
- [Hotdata settings for ClickStack](#hotdata-settings-for-clickstack)
- [Bridge settings](#bridge-settings)
- [How a request is answered](#how-a-request-is-answered)
- [Limitations](#limitations)
- [Security](#security)
- [Troubleshooting](#troubleshooting)
- [Development](#development)

## Benchmark

We ran ClickStack's own queries on Hotdata and on ClickHouse (2026-12-21). Each had 4 CPUs, 8 GiB and the
same data: 1.62 million spans and 989,000 logs.

![Answers a second and 95th percentile response time at 1 to 32 clients](docs/images/benchmark-gke-20261221.svg)

| | ClickHouse | Hotdata |
|---|---|---|
| Answers a second, 8 clients | 37.3 | 81.8 |
| Answers a second, 32 clients | 32.9 | 81.6 |
| 95th percentile response time, 32 clients | 4,121 ms | 888 ms |
| Median query, 1 client | 26 ms | 49 ms |

- **Under load, Hotdata answers more.** From 8 clients on, it answers 2.2 to 2.5 times as many queries a
  second as ClickHouse.
- **Under load, Hotdata answers sooner.** At 32 clients its 95th percentile response time is less than a
  quarter of ClickHouse's.
- **With one client, ClickHouse is faster.** Its median query takes 26 ms against 49 ms.

For the setup, the method and all the numbers, see [docs/benchmark.md](docs/benchmark.md).

## Quick start

This runs a new ClickStack on your machine against a database in Hotdata cloud.

You need:

- Docker
- A Hotdata account
- The [`hotdata` CLI](https://hotdata.dev/install)
- ClickStack's five OTel tables as Parquet files

```bash
git clone https://github.com/hotdata-dev/clickstack-hotdata
cd clickstack-hotdata/deploy

# 1. Load the tables into a new Hotdata database
hotdata auth login
hotdata workspaces list                           # prints the workspace id
hotdata databases create --name clickstack        # prints the database id
for t in otel_logs otel_traces otel_metrics_gauge otel_metrics_sum otel_metrics_histogram; do
  hotdata databases load --database <database id> --schema default --table $t --file $t.parquet
done

# 2. Point the bridge at it
cp .env.example .env      # set HOTDATA_API_KEY, HOTDATA_WORKSPACE, HOTDATA_DATABASE_ID

# 3. Start ClickStack and the bridge
docker compose up -d
```

Then open http://localhost:8080, create the first user, and set the time range to one that holds your data.

For each step in detail, including where to get the API key and the workspace id, see
[deploy/README.md](deploy/README.md#with-hotdata-cloud-step-by-step).

## Requirements

- **ClickStack** 2.44.0 (the version tested).
- **A Hotdata database** with ClickStack's OTel tables in schema `default`: `otel_logs`, `otel_traces`,
  `otel_metrics_gauge`, `otel_metrics_sum` and `otel_metrics_histogram`.
- **A private network** for the bridge. It serves one database and has no authentication
  (see [Security](#security)).

## Install

Choose the row that matches where Hotdata and ClickStack run:

| Hotdata runs | ClickStack | Guide |
|---|---|---|
| Hotdata cloud | New, on your machine | [Quick start](#quick-start) (Docker Compose) |
| Hotdata cloud | Your own | [Option B: Hotdata cloud](#option-b-hotdata-cloud). You run only the bridge |
| Your Kubernetes cluster, on-prem or in your cloud account | Your own | [Option A: Helm](#option-a-helm-on-your-kubernetes-cluster). The `hotdata-core` chart runs the engine and the bridge |
| Your Kubernetes cluster | New, in the same cluster | [deploy/kubernetes/README.md](deploy/kubernetes/README.md) (tested on Talos) |

### Option A: Helm on your Kubernetes cluster

The private `hotdata-core` chart runs the Hotdata engine and the bridge. You need a Custom Deployment key
from your Hotdata contact. The guide has four steps:

1. Get the registry login and the license.
2. Install Hotdata.
3. Load ClickStack's tables.
4. Turn on the bridge.

Follow [docs/helm.md](docs/helm.md).

### Option B: Hotdata cloud

Run the bridge near your ClickStack and point it at Hotdata cloud.

You need:

- **An API key.** Create it on the workspace's API Keys page in the Hotdata app. The CLI's login session
  does not work for the bridge.
- **Your workspace id.** `hotdata workspaces list` prints it.
- **The database id** of the database that holds the OTel tables ([Load your data](#load-your-data)).

```bash
docker run -d --name hotdata-bridge -p 127.0.0.1:8123:8123 \
  -e HOTDATA_URL=https://api.hotdata.dev \
  -e HOTDATA_API_KEY=<key> \
  -e HOTDATA_WORKSPACE=<workspace id> \
  -e HOTDATA_DATABASE_ID=<database id> \
  ghcr.io/hotdata-dev/clickstack-hotdata:v0.1.2

curl http://127.0.0.1:8123/ping     # Ok.
docker logs -f hotdata-bridge       # one log line per query
```

Then:

1. Declare the rollups once: `docker exec hotdata-bridge python bridge.py --declare-rollups`.
2. [Connect your ClickStack](#connect-your-clickstack).

On Kubernetes, run the same image as a Deployment with these variables and a Service on port 8123.

## Load your data

The data must be in Hotdata, in schema `default` of your database, with ClickStack's OTel table layout.
Load the five tables with your usual Hotdata ingest. For example, export one Parquet file per table from
ClickHouse and load them with the `hotdata` CLI:

```bash
hotdata auth login                                # Hotdata cloud
hotdata databases create --name clickstack        # prints the database id
for t in otel_logs otel_traces otel_metrics_gauge otel_metrics_sum otel_metrics_histogram; do
  hotdata databases load --database <database id> --schema default --table $t --file $t.parquet
done
```

For an engine in your own cluster, set `HOTDATA_API_URL` instead of signing in:
[Helm guide, step 3](docs/helm.md#3-load-clickstacks-tables).

## Connect your ClickStack

1. In ClickStack, open Team Settings and add a connection under Connections ([field reference](https://clickhouse.com/docs/clickstack/managing/config)):

   | Field | Value |
   |---|---|
   | Connection Name | `hotdata` |
   | Host | the bridge address, as ClickStack sees it, with the port (see below) |
   | Username | `default` |
   | Password | empty |

2. In Team Settings, add the sources under Sources. Create a Logs, a Traces and a Metrics source, each with
   Server Connection `hotdata` and database `default`.

   - The column expressions are in [deploy/clickstack-sources.json](deploy/clickstack-sources.json).
   - That file uses the key names that `DEFAULT_SOURCES` takes, not the UI labels. For example,
     `timestampValueExpression` is the Timestamp Column.
   - A new ClickStack reads the same content at start, from `DEFAULT_SOURCES` and `DEFAULT_CONNECTIONS` in
     [deploy/compose.yaml](deploy/compose.yaml).

The Docker Compose example sets the connection and the sources for you.

### The bridge address

The Host value depends on where ClickStack runs:

| ClickStack runs | Host |
|---|---|
| In the same Kubernetes cluster as the `hotdata-core` chart | `http://hotdata-core-clickstack-bridge.<namespace>:8123` |
| In Docker, on the same Docker network as the bridge | `http://<bridge container name>:8123` |
| In Docker, bridge on the host | `http://host.docker.internal:8123` |
| On the host, not in Docker | `http://127.0.0.1:8123` |
| On another machine | `http://<bridge host>:8123`, on a private network only |

> [!NOTE]
> Open the ClickStack UI on exactly the host and port in `FRONTEND_URL`. ClickStack sets its session cookie
> for that address. With `http://localhost:8080` set, a browser on `http://127.0.0.1:8080` logs in, but every
> `/api` call returns 401.

## Hotdata settings for ClickStack

These settings gave the best results in our tests. The chart values are for the `hotdata-core` chart.

| Do this | How | Why |
|---|---|---|
| Turn the engine's liquid cache off | `runtimedb.liquidCache.enabled=false` | Off was faster. Under load, the engine with the cache on ran out of memory |
| Turn the engine's ID index off | `runtimedb.idIndex.enabled=false` | ClickStack's queries do not need it. Off gave about 15% more throughput |
| Load the logs' `Body` column as indexed text | When you load the data | Word search is about 30% faster |
| Let the bridge send more queries at once | `BRIDGE_MAX_CONCURRENT`, or `clickstackBridge.maxConcurrent`: about twice the engine's CPUs | See [Bridge settings](#bridge-settings) |
| Declare the rollups | Once, after the data is loaded (below) | Hotdata answers ClickStack's time charts from them |

To declare the rollups, run this command. It waits until they are built:

```bash
docker exec hotdata-bridge python bridge.py --declare-rollups
```

Or set `BRIDGE_DECLARE_ROLLUPS=1` on the bridge to do it at start. With Helm, that is
`clickstackBridge.declareRollups=true` ([Helm guide, step 4](docs/helm.md#4-turn-on-the-bridge)).

## Bridge settings

Set these as environment variables on the bridge. With Helm they are under `clickstackBridge` in the chart
values.

| Variable | Default | Meaning |
|---|---|---|
| `HOTDATA_URL` | `http://localhost:3000` | Hotdata API address |
| `HOTDATA_API_KEY` | none | API key |
| `HOTDATA_WORKSPACE` | none | Workspace id. Required with Hotdata cloud |
| `HOTDATA_DATABASE_ID` | required | Database that holds the OTel tables |
| `BRIDGE_PORT` | `8123` | Listen port |
| `BRIDGE_MAX_CONCURRENT` | `2` | Queries in flight to Hotdata. `0` is no cap. See the note below |
| `BRIDGE_REFUSED_QUEUE` | `1` | Retry refused queries in order. `0` turns the queue off |
| `BRIDGE_OVERLOAD_WAIT_SECS` | `600` | How long a query waits |
| `BRIDGE_SAMPLE_CACHE_SECS` | `60` | Keep ClickStack's value suggestions (the dropdown under the search box). `0` turns it off |
| `BRIDGE_KEYS_SECS` | `300` | Keep attribute key lists |
| `BRIDGE_CACHE_MB` | `256` | Memory for the caches |
| `BRIDGE_RESULT_MAX_ROWS` / `BRIDGE_RESULT_MAX_MB` | `1000000` / `64` | Largest answer the bridge returns |

**`BRIDGE_MAX_CONCURRENT`.** Set it to about twice the engine's CPUs. On an engine with 4 CPUs and 8 GiB,
`8` gave about twice the throughput of the default in our load tests, with no errors at up to 32 clients.
Lower it if queries are refused or the engine runs short of memory.

**The queue.** By default, ClickStack waits in the queue under load instead of getting errors. The cost is
slower answers under load.

## How a request is answered

| Request | Answered by |
|---|---|
| Ordinary ClickHouse SQL | Hotdata, `"dialect": "clickhouse"` (translated server-side), Arrow back |
| `system.*` | Emulated in the bridge from the Hotdata schemas |
| `DESCRIBE`, `SHOW DATABASES / TABLES`, `version()`, `EXPLAIN ESTIMATE` | Emulated in the bridge from the same schemas |

What the bridge supports:

- **Output formats:** `JSON`, `JSONCompact`, `JSONEachRow`, `JSONCompactEachRow[WithNames[AndTypes]]` and
  `TabSeparated[Raw|WithNames…]`. Column types come from the Arrow schema.
- **Output settings:** `date_time_output_format=iso` and `output_format_json_quote_64bit_integers`.
- **Request shapes:** `?query=`, the request body, and multipart (`param_*` fields) with `{name:Type}`
  placeholders.
- **Parameters:** a value is filled in as a literal of its type. A number has to be a number, an `Array`
  may hold only literals, and a date, time, UUID or Decimal is cast to its type.
- **Errors:** returned in ClickHouse's `Code: N. DB::Exception: …` shape.

## Limitations

- **One database.** A bridge serves one Hotdata database.
- **No authentication.** See [Security](#security).
- **No streaming.** Each answer is built in memory.
- **Tested pages:** log search, trace search, trace waterfall, Services dashboard, chart explorer and
  service map.
- **Pages not tried:** alerts, dashboards built in the UI, sessions, Kubernetes and PromQL pages, histogram
  metric charts, and pre-aggregated `-Merge` tables.
- **`system.*` queries.** The bridge has one pattern for each query shape that ClickStack sends. Any other
  `system.*` query fails with `NOT_IMPLEMENTED` (code 48). So a new ClickStack version that sends a new
  shape fails visibly.

## Security

The bridge has **no authentication** and serves one database to anyone who can reach it.

- Keep it on a private network.
- With Docker, publish its port on localhost only (`-p 127.0.0.1:8123:8123`). The Compose example gives
  it no port on the host.
- The `hotdata-core` chart gives it no Ingress.

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Every query fails with `workspace_not_found` | `HOTDATA_WORKSPACE` is empty. Hotdata cloud requires it | Set it to the id from `hotdata workspaces list` |
| You can log in to ClickStack, but every `/api` call returns 401 | The browser address is not `FRONTEND_URL`. `localhost` and `127.0.0.1` are different cookies | Open the UI on exactly the host and port in `FRONTEND_URL` |
| Search shows no rows | Search opens on the last 15 minutes, and your data is older | Set the time range to one that holds your data |
| A query fails with `NOT_IMPLEMENTED` (code 48) | ClickStack sent a `system.*` query the bridge has no pattern for | Use the tested ClickStack version, or open an issue with the query |

To see what ClickStack sends, read the bridge log. It has one line per query, with `"ok"` and the row
count: `docker logs -f hotdata-bridge`, or `docker compose logs -f bridge`.

## Development

To run the tests, run the bridge from source, or build the image, see [CONTRIBUTING.md](CONTRIBUTING.md).

| Path | Contents |
|---|---|
| `bridge.py` | The bridge |
| `tests/` | Unit tests. They need no Hotdata or ClickStack |
| `deploy/` | Docker Compose example, and `clickstack-sources.json` for ClickStack's sources |
| `deploy/kubernetes/` | Hotdata, the bridge and ClickStack in one cluster |
| `docs/helm.md` | Install with the `hotdata-core` chart |
