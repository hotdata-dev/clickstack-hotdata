# Install with Helm on your Kubernetes cluster

The `hotdata-core` chart runs the Hotdata engine and the bridge in your cluster, on-prem or in your cloud
account. Back to the [README](../README.md).

| Step | What you do |
|---|---|
| [1](#1-get-the-registry-login-and-the-license) | Get the registry login and the license |
| [2](#2-install-hotdata) | Install Hotdata |
| [3](#3-load-clickstacks-tables) | Load ClickStack's tables |
| [4](#4-turn-on-the-bridge) | Turn on the bridge |

Then [connect your ClickStack](../README.md#connect-your-clickstack).

## Before you start

The `hotdata-core` chart is private. Its registry, `registry.hotdata.dev`, also holds the bridge image, at
the version that was released with the chart.

You need:

- A Custom Deployment key from your Hotdata contact.
- Kubernetes 1.35 or later, with a default StorageClass.
- For production: PostgreSQL 14 or later, and an S3 bucket or S3-compatible store (GCS with HMAC keys
  works). Redis is optional. For an evaluation, the chart runs all three in the cluster.
- `helm`, `kubectl`, and the [`hotdata` CLI](https://github.com/hotdata-dev/hotdata-cli) to load data.

## 1. Get the registry login and the license

1. Sign in at https://app.hotdata.dev, open **Custom Deployment** (`/custom-deployment/`) and enter your key.
2. Click **Generate credentials**. Save the registry username and password: the password is shown once.
3. Download your license file (`<license-id>.license`). The engine does not start without it. Use the same
   license on every cluster.

The page also shows the chart URL, a `values.yaml` builder for your Postgres and bucket, and the
`helm install` command for your account.

## 2. Install Hotdata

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
  idIndex:
    # ClickStack's queries do not need it. Off was about 15% more throughput
    # in our load tests.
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
[deploy/kubernetes/README.md](../deploy/kubernetes/README.md).

## 3. Load ClickStack's tables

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

## 4. Turn on the bridge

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
[Connect your ClickStack](../README.md#connect-your-clickstack).

## Auth

With `allowUnauthenticated: true`, the bridge needs no token. With JWT auth, put a token the engine
accepts in a Secret and set `clickstackBridge.hotdata.existingSecret` (key `token`). To declare rollups, the
token needs write access to the database.

The bridge settings are under `clickstackBridge` in the chart values (`maxConcurrent`, `cacheMb`, ...). See
[Bridge settings](../README.md#bridge-settings) for what they do. Set `maxConcurrent` to about twice the
engine's CPUs, for example `"8"` for a 4-CPU engine.
