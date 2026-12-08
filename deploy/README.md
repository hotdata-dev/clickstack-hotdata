# Run ClickStack on Hotdata with Docker Compose

`compose.yaml` runs three services: the bridge, ClickStack, and ClickStack's MongoDB. ClickStack's
ClickHouse connection points at `http://bridge:8123`; the bridge sends the queries to Hotdata.

```bash
cd deploy
cp .env.example .env     # set HOTDATA_URL, HOTDATA_API_KEY, HOTDATA_DATABASE_ID
docker compose up -d     # pulls the bridge image; add --build to build it from this repo
```

Open ClickStack at `FRONTEND_URL` (default http://localhost:8080).

`FRONTEND_URL` must be the host and port your browser uses. ClickStack sets its session cookie for that
host: with `http://localhost:8080`, a browser on `http://127.0.0.1:8080` logs in but every `/api` call stays 401.
If `HOTDATA_URL` is on your machine, use `http://host.docker.internal:<port>`.

Compose builds the bridge image from this repo (`docker compose up -d --build`).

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
