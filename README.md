# clickstack-hotdata

`bridge.py` is a ClickHouse-compatible HTTP endpoint backed by Hotdata. Your ClickStack (HyperDX)
connects to it as if it were ClickHouse; the queries run on Hotdata.

```
browser ─▶ ClickStack app ─▶ its ClickHouse proxy ─▶ bridge (:8123) ─▶ Hotdata /v1/query
                                                          └▶ system.* answered locally (from the schemas)
```

## Install

Choose where Hotdata runs:

| Hotdata runs | Install |
|---|---|
| In your own Kubernetes cluster, on-prem or in your cloud account | [Option A: Helm](#option-a-helm-on-your-kubernetes-cluster). The `hotdata-core` chart runs the engine and the bridge |
| In Hotdata cloud, with your own ClickStack | [Option B: Hotdata cloud](#option-b-hotdata-cloud). You run only the bridge |
| In Hotdata cloud, and you want a new ClickStack on your machine | [Docker Compose, step by step](deploy/README.md#with-hotdata-cloud-step-by-step). It runs ClickStack and the bridge together. This is the quickest way to try it |

Both options need ClickStack (tested with 2.44.0) and ClickStack's OTel tables in schema `default` of one
Hotdata database: `otel_logs`, `otel_traces`, `otel_metrics_gauge`, `otel_metrics_sum` and
`otel_metrics_histogram`.

The bridge serves one database and has **no authentication**. Keep it on a private network. The chart gives
it no Ingress. With Docker, publish its port on localhost only.

### Option A: Helm on your Kubernetes cluster

The `hotdata-core` chart is private. Its registry, `registry.hotdata.dev`, also holds the bridge image, at
the version that was released with the chart.

You need:

- A Custom Deployment key from your Hotdata contact.
- Kubernetes 1.35 or later, with a default StorageClass.
- For production: PostgreSQL 14 or later, and an S3 bucket or S3-compatible store (GCS with HMAC keys
  works). Redis is optional. For an evaluation, the chart runs all three in the cluster.
- `helm`, `kubectl`, and the [`hotdata` CLI](https://github.com/hotdata-dev/hotdata-cli) to load data.

#### 1. Get the registry login and the license

1. Sign in at https://app.hotdata.dev, open **Custom Deployment** (`/custom-deployment/`) and enter your key.
2. Click **Generate credentials**. Save the registry username and password: the password is shown once.
3. Download your license file (`<license-id>.license`). The engine does not start without it. Use the same
   license on every cluster.

The page also shows the chart URL, a `values.yaml` builder for your Postgres and bucket, and the
`helm install` command for your account.

#### 2. Install Hotdata

```bash
helm registry login registry.hotdata.dev -u '<registry username>'   # the name contains $: keep the quotes

kubectl create namespace hotdata
kubectl -n hotdata create secret docker-registry hotdata-registry \
  --docker-server=registry.hotdata.dev \
  --docker-username='<registry username>' \
  --docker-password='<registry password>'
```

Write `values.yaml`. This example is the page's evaluation file (everything runs in the cluster), with the
liquid cache turned off for ClickStack. For production, build the file on the page instead and add the same
`liquidCache` setting.

```yaml
image:
  pullSecrets: [hotdata-registry]

runtimedb:
  auth:
    allowUnauthenticated: true      # evaluation only; see "Auth" below
  liquidCache:
    # Faster on ClickStack's queries. With the cache on, the engine ran out
    # of memory under concurrent load in our tests. Off, the engine pod also
    # runs under the RuntimeDefault seccomp profile (Pod Security baseline).
    enabled: false

postgres:
  mode: bundled
redis:
  mode: bundled
storage:
  mode: bundled
  bucket: runtimedb
```

```bash
helm install hotdata-core oci://registry.hotdata.dev/hotdata/hotdata-core \
  -n hotdata -f values.yaml \
  --set-file license.key=<license-id>.license

kubectl -n hotdata rollout status deploy/hotdata-core
```

On GKE, also set `runtimedb.egress.clusterCidrs` to your cluster's Service and Pod ranges. Without it the
install stops and prints the `gcloud` command that shows them. For this and the other settings (managed
Postgres, your bucket, JWT auth, sizing), read the chart's documentation:
`helm show readme oci://registry.hotdata.dev/hotdata/hotdata-core`.

On Talos, prepare the cluster first (a StorageClass, and scheduling on a single control-plane node): see
[deploy/kubernetes/README.md](deploy/kubernetes/README.md).

#### 3. Load ClickStack's tables

Use the `hotdata` CLI with `HOTDATA_API_URL` set to your engine, for example to load Parquet files exported
from your ClickHouse. The CLI needs an API key and a workspace. With `allowUnauthenticated`, any value works.

```bash
export HOTDATA_API_URL=http://hotdata-core:3000 HOTDATA_API_KEY=unused HOTDATA_WORKSPACE=unused

hotdata databases create --name clickstack       # prints the database id
for t in otel_logs otel_traces otel_metrics_gauge otel_metrics_sum otel_metrics_histogram; do
  hotdata databases load --database <database id> --schema default --table $t --file $t.parquet
done
```

`http://hotdata-core:3000` works inside the cluster. The bundled storage gives upload URLs that only resolve
inside the cluster, so with it, run the CLI in a pod:

```bash
kubectl -n hotdata run loader --image=debian:bookworm-slim --restart=Never --command -- sleep 3600
kubectl -n hotdata exec loader -- sh -c 'apt-get update -qq && apt-get install -y -qq curl xz-utils ca-certificates && curl -fsSL https://hotdata.dev/install | HOTDATA_NO_SKILLS=1 sh'
for t in otel_logs otel_traces otel_metrics_gauge otel_metrics_sum otel_metrics_histogram; do
  kubectl -n hotdata cp $t.parquet loader:/tmp/$t.parquet
done
kubectl -n hotdata exec -it loader -- bash    # then: . ~/.hotdata/cli/env; cd /tmp; run the commands above
kubectl -n hotdata delete pod loader          # when done
```

With external S3 or GCS you can run the CLI on your machine instead: use
`kubectl -n hotdata port-forward svc/hotdata-core 3000:3000` and `HOTDATA_API_URL=http://127.0.0.1:3000`.

#### 4. Turn on the bridge

```bash
helm upgrade hotdata-core oci://registry.hotdata.dev/hotdata/hotdata-core \
  -n hotdata --reuse-values \
  --set clickstackBridge.enabled=true \
  --set clickstackBridge.databaseId=<database id> \
  --set clickstackBridge.declareRollups=true

kubectl -n hotdata rollout status deploy/hotdata-core
kubectl -n hotdata rollout restart deploy/hotdata-core-clickstack-bridge
kubectl -n hotdata rollout status deploy/hotdata-core-clickstack-bridge
kubectl -n hotdata logs deploy/hotdata-core-clickstack-bridge    # "rollup ...: declared", then one line per query
```

This upgrade also restarts the engine. The bridge declares the rollups when it starts, so restart it after
the engine is ready. Declaring them again on a later start is safe.

ClickStack connects to `http://hotdata-core-clickstack-bridge.hotdata:8123`. See
[Connect your ClickStack](#connect-your-clickstack).

**Auth.** With `allowUnauthenticated: true`, the bridge needs no token. With JWT auth, put a token the engine
accepts in a Secret and set `clickstackBridge.hotdata.existingSecret` (key `token`). To declare rollups, the
token needs write access to the database.

The bridge settings are under `clickstackBridge` in the chart values (`maxConcurrent`, `cacheMb`, ...). See
[Bridge settings](#bridge-settings) for what they do.

### Option B: Hotdata cloud

Run the bridge near your ClickStack and point it at Hotdata cloud. You need an API key (created on the
workspace's API Keys page in the Hotdata app), your workspace id, and the id of the database that holds the
OTel tables:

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

Load the tables with `hotdata databases load` as in step 3, but sign in with `hotdata auth login` instead
of exporting the three variables: Hotdata cloud needs your real API key and workspace. `hotdata workspaces
list` prints the workspace id; without it every query fails with `workspace_not_found`. The full sequence,
from an empty workspace to a running ClickStack, is in
[deploy/README.md](deploy/README.md#with-hotdata-cloud-step-by-step). Then declare the
rollups once: `docker exec hotdata-bridge python bridge.py --declare-rollups`. On Kubernetes, run the same
image as a Deployment with these variables and a Service on port 8123. To run ClickStack and the bridge
together with Docker Compose, see [deploy/README.md](deploy/README.md).

## Connect your ClickStack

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
| In the same Kubernetes cluster as the `hotdata-core` chart | `http://hotdata-core-clickstack-bridge.<namespace>:8123` |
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
Load the five tables with your usual Hotdata ingest, for example Parquet files exported from ClickHouse
and loaded with the `hotdata` CLI ([step 3](#3-load-clickstacks-tables)).

## Hotdata settings for ClickStack

Do these on the Hotdata side:

- Turn the engine's liquid cache off (`runtimedb.liquidCache.enabled=false` in the `hotdata-core` chart).
  It was faster, and under load the cache-on engine ran out of memory in our tests.
- Load the logs' `Body` column as indexed text. It makes word search about 30% faster.
- Leave the engine's ID index off. It made trace lookups slower.
- After the data is loaded, declare the rollups once. It waits until they are built:

  ```bash
  docker exec hotdata-bridge python bridge.py --declare-rollups
  ```

  Or set `BRIDGE_DECLARE_ROLLUPS=1` on the bridge to do it at start. With Helm, that is
  `clickstackBridge.declareRollups=true` ([step 4](#4-turn-on-the-bridge)).

## Bridge settings

| Variable | Default | Meaning |
|---|---|---|
| `HOTDATA_URL` | `http://localhost:3000` | Hotdata API address |
| `HOTDATA_API_KEY` | none | API key |
| `HOTDATA_WORKSPACE` | none | Workspace id. Required with Hotdata cloud |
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
