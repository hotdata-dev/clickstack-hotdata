# Run ClickStack on Hotdata in Kubernetes (Talos)

This runs Hotdata, the bridge and ClickStack in one Kubernetes cluster, with the Hotdata engine's liquid
cache off. The steps were run on a single Talos v1.14.5 node (Kubernetes 1.37.1) on a Google Cloud VM
(`e2-standard-8`, 100 GB disk), with `hotdata-core` chart 0.18.2 from `registry.hotdata.dev` and bridge
`v0.1.1`.

## What you need

- A Talos cluster and `kubectl`, `helm` and `talosctl` that can reach it.
- Your Hotdata license file, and the robot account for `registry.hotdata.dev`
  (username `robot$hotdata+<org>`).

## 1. Prepare the Talos cluster

**Run workloads on a single control-plane node.** Talos puts a `NoSchedule` taint on control-plane nodes.
In Talos 1.14 the cluster setting `allowSchedulingOnControlPlanes` is rejected on a node
(`already set in v1alpha1 config`). Instead, delete the `taints:` block from the `KubeNodeConfig` document
in `controlplane.yaml`, then apply it:

```bash
talosctl gen config <cluster> https://<endpoint>:6443 --output-types controlplane,talosconfig
# delete these lines from the KubeNodeConfig document in controlplane.yaml:
#   taints:
#       node-role.kubernetes.io/control-plane: NoSchedule
talosctl apply-config --insecure -n <node> --file controlplane.yaml   # a new node
talosctl apply-config -n <node> --file controlplane.yaml              # a running node (no reboot)
```

**Add storage.** Talos has no StorageClass, so volumes stay `Pending`. Install local-path-provisioner with
its path moved under `/var` (the only writable place on Talos):

```bash
curl -sL https://raw.githubusercontent.com/rancher/local-path-provisioner/v0.0.31/deploy/local-path-storage.yaml \
  | sed 's#/opt/local-path-provisioner#/var/local-path-provisioner#' | kubectl apply -f -
kubectl label ns local-path-storage pod-security.kubernetes.io/enforce=privileged
kubectl annotate sc local-path storageclass.kubernetes.io/is-default-class=true
```

local-path volumes live on one node and are not replicated. For more than a test, use a replicated store.

## 2. Install Hotdata with the liquid cache off

Talos enforces Pod Security `baseline`, which rejects the engine pod while the liquid cache is on (it asks
for an `Unconfined` seccomp profile). With the cache off, the chart uses `RuntimeDefault` and the pod runs
without relabeling the namespace.

```yaml
# values-eval.yaml
image:
  registryCredentials:
    create: true
    username: 'robot$hotdata+<org>'
    password: '<password>'
runtimedb:
  auth:
    allowUnauthenticated: true     # open API: reach it only from inside the cluster
  liquidCache:
    enabled: false
telemetry:
  omitSql: true                    # keep SQL text out of Hotdata's telemetry
postgres: {mode: bundled}
redis: {mode: bundled}
storage: {mode: bundled, bucket: runtimedb}
```

```bash
helm install hotdata-core oci://registry.hotdata.dev/hotdata/hotdata-core --version 0.18.2 \
  --username 'robot$hotdata+<org>' --password '<password>' \
  -n hotdata --create-namespace -f values-eval.yaml \
  --set-file license.key=<license-id>.license --wait --timeout 10m
```

Check that the engine pod runs without the cache:

```bash
kubectl -n hotdata get pods     # hotdata-core, postgres, redis, rustfs, telemetry: all Running
kubectl -n hotdata get deploy hotdata-core -o jsonpath='{.spec.template.spec.securityContext}'
# {"seccompProfile":{"type":"RuntimeDefault"}}
```

This chart sends traces and logs, including SQL text, to `https://telemetry.hotdata.dev`. Add
`telemetry: {omitSql: true}` to the values file to leave the SQL text out. For production, use external Postgres, Redis and object storage and turn on auth.

## 3. Load the OTel tables

Put ClickStack's five tables in schema `default` of a Hotdata database: `otel_logs`, `otel_traces`,
`otel_metrics_gauge`, `otel_metrics_sum` and `otel_metrics_histogram`. Note the database ID.

Run the load **from a pod inside the cluster**. Hotdata's upload URLs are signed for the in-cluster storage
host (`http://hotdata-core-rustfs:9000`), so a client outside the cluster cannot reach it. The engine API is
`http://hotdata-core.hotdata.svc:3000`.

## 4. Deploy the bridge and ClickStack

```bash
kubectl create namespace clickstack
# the ClickStack sources, on one line
python3 -c "import json;print(json.dumps(json.load(open('deploy/clickstack-sources.json')),separators=(',',':')))" > sources.json
kubectl -n clickstack create configmap clickstack-sources --from-file=DEFAULT_SOURCES=sources.json
kubectl -n clickstack create secret generic bridge-hotdata --from-literal=HOTDATA_DATABASE_ID=<database id>
kubectl apply -f deploy/kubernetes/clickstack.yaml
kubectl -n clickstack rollout status deploy/bridge deploy/app
```

Add `--from-literal=HOTDATA_API_KEY=<key>` to the secret if your Hotdata has auth on. In
`clickstack.yaml`, `HOTDATA_URL` points at the in-cluster engine; change it for another Hotdata.

The bridge image `ghcr.io/hotdata-dev/clickstack-hotdata` is public, so the cluster pulls it with no secret.
The bridge Service is ClusterIP only: the bridge has no authentication.

The manifest sets `enableServiceLinks: false` on the bridge pod. Without it, Kubernetes injects
`BRIDGE_PORT=tcp://…` (because the Service is named `bridge`) and bridge `v0.1.1` exits with
`ValueError: invalid literal for int()`. `v0.1.2` and later ignore a `BRIDGE_PORT` that is not a number; keep the
setting anyway.

## 5. Open ClickStack

Talos has no LoadBalancer. Use a port-forward (the UI at 8080 and the API at 8000 both have to be reachable
from your browser at `FRONTEND_URL`, `http://localhost:8080` in the manifest):

```bash
kubectl -n clickstack port-forward svc/app 8080:8080 8000:8000
```

Open http://localhost:8080, register the first user, and open Search and the Services dashboard. For another
address (NodePort, MetalLB), set `FRONTEND_URL` in the manifest to the address your browser uses.

## What was checked

On the setup above, ClickStack signed in and showed the Logs search (11,466 rows scanned, 295 results in
the window, with the histogram) and the Services dashboard (error rate, throughput, latency, top endpoints).
Queries through the bridge returned the loaded counts.

Known gap, and the fix applied here: with the floating image tag `clickstack:2` (a newer ClickStack than the
tested 2.44.0), the Filters panel on the Search page showed "No filters available". Its query uses
`mapFilter((k, v) -> …)`, and the engine (`runtimedb:licensed-20261208-174631-0522a48e139e`) answers
`could not transpile clickhouse SQL to HotSQL: ClickHouse lambda in mapFilter()`. The page still worked; the
browser console showed one 500 error. The manifest and `deploy/compose.yaml` now pin `clickstack:2.44.0`, whose
filter queries are plain `LogAttributes['key']` lookups. Checked on a second, fresh Talos cluster with
the pinned manifest from this page: the Filters panel lists ResourceAttributes, ScopeAttributes and
LogAttributes, and the bridge log showed 192 queries, none failed and none with `mapFilter`. The engine
translates `mapFilter` from runtimedb builds of 2026-12-12 on (hotquery v0.1.3). Keep the pin until your
chart's engine image is that new.
