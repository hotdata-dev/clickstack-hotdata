# Run ClickStack on Hotdata with Docker Compose

`compose.yaml` runs three services: the bridge, ClickStack, and ClickStack's MongoDB. ClickStack's
ClickHouse connection points at `http://bridge:8123`; the bridge sends the queries to Hotdata.

```bash
cd deploy
cp .env.example .env     # set HOTDATA_URL, HOTDATA_API_KEY, HOTDATA_WORKSPACE, HOTDATA_DATABASE_ID
docker compose up -d     # builds the bridge image from this repo the first time
```

Open ClickStack at `FRONTEND_URL` (default http://localhost:8080) and create the first user. A new
ClickStack then has the `hotdata` connection and the Logs, Traces and Metrics sources already, from
`DEFAULT_CONNECTIONS` and `DEFAULT_SOURCES` in `compose.yaml`.

To stop it: `docker compose down`. Add `-v` to also remove ClickStack's MongoDB volume (users, saved
searches, dashboards). The data in Hotdata is not touched.

`FRONTEND_URL` must be the host and port your browser uses. ClickStack sets its session cookie for that
host: with `http://localhost:8080`, a browser on `http://127.0.0.1:8080` logs in but every `/api` call stays 401.
If `HOTDATA_URL` is on your machine, use `http://host.docker.internal:<port>`.

After a `git pull`, rebuild the bridge image with `docker compose up -d --build`.

## With Hotdata cloud, step by step

This runs ClickStack on your machine against a database in Hotdata cloud.

You need:

- Docker with Compose
- A Hotdata account, and the `hotdata` CLI (https://hotdata.dev/install)
- This repo: `git clone https://github.com/hotdata-dev/clickstack-hotdata && cd clickstack-hotdata/deploy`
- ClickStack's five OTel tables as Parquet files, one per table

Steps:

1. Sign in and find your workspace id.

   ```bash
   hotdata auth login
   hotdata workspaces list          # the id starts with "work"
   ```

2. Create a database and load the five tables into schema `default`. Export one Parquet file per table
   from your ClickHouse, named `<table>.parquet`.

   ```bash
   hotdata databases create --name clickstack       # prints the database id, "dbid..."
   for t in otel_logs otel_traces otel_metrics_gauge otel_metrics_sum otel_metrics_histogram; do
     hotdata databases load --database <database id> --schema default --table $t --file $t.parquet
   done
   hotdata query -d <database id> 'SELECT count(*) FROM "default".otel_logs'
   ```

3. Create an API key and fill in `.env`.

   - Copy the example file: `cp .env.example .env`.
   - In the Hotdata app, open the workspace's API Keys page
     (`https://app.hotdata.dev/api-keys/<workspace id>/`) and choose Create New API Key. The CLI's login
     session does not work for the bridge.
   - A read key runs queries. Declaring rollups needs a key with write access.
   - The workspace id is required with Hotdata cloud. Without it every query fails with
     `workspace_not_found`.

   ```bash
   HOTDATA_URL=https://api.hotdata.dev
   HOTDATA_API_KEY=<api key>
   HOTDATA_WORKSPACE=<workspace id>
   HOTDATA_DATABASE_ID=<database id>
   ```

4. Start it, and check that the bridge reaches Hotdata:

   ```bash
   docker compose up -d
   docker compose exec bridge python -c "import urllib.request as u; print(u.urlopen(u.Request('http://127.0.0.1:8123/', data=b'SELECT count() FROM default.otel_logs')).read())"
   ```

5. Open http://localhost:8080 (`localhost`, not `127.0.0.1`), create the first user, and set the time
   range to one that holds your data. Search opens on the
   last 15 minutes, so data loaded from files shows no rows until you do. `docker compose logs -f bridge`
   prints one line per query, with `"ok": true` and the row count.

The bridge has no port on the host; ClickStack reaches it on the compose network. To check it, and to see
one log line per query:

```bash
docker compose exec bridge python -c "import urllib.request as u; print(u.urlopen('http://127.0.0.1:8123/ping').read())"
docker compose logs -f bridge
```

## Data

The data must already be in Hotdata, in schema `default` of `HOTDATA_DATABASE_ID`, with ClickStack's OTel
tables: `otel_logs`, `otel_traces`, `otel_metrics_gauge`, `otel_metrics_sum`, `otel_metrics_histogram`.
See the repo [README](../README.md#load-your-data).

## Recommended Hotdata settings

- Engine: liquid cache off.
- Load the logs `Body` column as indexed text.
- Declare the rollups once, after the data is loaded. It waits until they are built:

  ```bash
  docker compose run --rm bridge python bridge.py --declare-rollups
  ```

  Or set `BRIDGE_DECLARE_ROLLUPS=1` on the `bridge` service to do it at start.

See the repo README, "Hotdata settings for ClickStack", for the measurements behind these.
