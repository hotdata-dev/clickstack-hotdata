# Benchmark: ClickStack on Hotdata and on ClickHouse

This page compares ClickStack on Hotdata, through the bridge, with ClickStack on ClickHouse. Both get the same
hardware, the same data and the same queries. The latest run is from 2026-12-21.

## Summary

- From 8 clients on, Hotdata answers 2.2 to 2.5 times as many queries a second as ClickHouse.
- At 32 clients the 95th percentile response time is 888 ms on Hotdata and 4,121 ms on ClickHouse.
- Hotdata stays near 81 answers a second from 8 to 32 clients. ClickHouse goes from 38.7 down to 32.9.
- One query at a time, a query on Hotdata takes 0.66 times as long as on ClickHouse (geometric mean).
- With one client, ClickHouse's median query is faster: 26 ms against 49 ms.
- Every query returned the same number of rows on both.

![Answers a second and 95th percentile response time at 1 to 32 clients](images/benchmark-gke-20261221.svg)

## Setup

Both engines run side by side in one namespace of a GKE Autopilot cluster (`us-central1`), on the same node
type (`ek-standard-8`). The benchmark client is a pod in the same cluster.

| Part | What runs | Size |
|---|---|---|
| ClickHouse | `clickhouse/clickhouse-server:26.10`, default settings, 20 GiB disk | 4 CPUs, 8 GiB |
| Hotdata engine | `hotdata-core` chart 0.18.5, engine build of 2026-12-21 | 4 CPUs, 8 GiB |
| Bridge | `clickstack-hotdata` v0.1.2, `maxConcurrent: "8"`, rollups of 15 s and 60 s declared | limit 2 CPUs, 1 GiB |
| Read cache | the engine pod's cache for the bucket, on the node's disk | limit 2 CPUs, 6 GiB |
| Client | `python:3.12-slim` pod | 2 CPUs, 2 GiB |

Hotdata uses the settings in [Hotdata settings for ClickStack](../README.md#hotdata-settings-for-clickstack):
liquid cache off, ID index off, traces and logs loaded through span streams, rollups declared.

**Data.** 1,617,918 spans and 988,959 logs of generated OpenTelemetry data over 6 hours, plus metrics. The
same Parquet files are loaded into both.

**Queries.** The ClickStack UI (2.44) was driven in a headless browser, and the bridge logged each query it
sent. That log has 79 different queries.

## Method

1. **Warm, one query at a time.** Each query runs once to warm up and then 5 times. The result is the median
   of the 5.
2. **Under load.** 1, 2, 4, 8, 16 and 32 clients each send the whole query list in a loop for 120 seconds.
   The engine under test is restarted and warmed before each level. Each pass shifts the time window a
   little, so answers do not come from a cache of identical texts.

One query fails on ClickHouse (it uses a function ClickHouse does not have) and is left out on both sides.
The load test also leaves out one logs histogram on both sides.

## Results

### Under load

CPU is the engine container's average over the level, of the 4 it may use.

| Clients | ClickHouse answers/s | p50 / p95 | CPUs | Hotdata answers/s | p50 / p95 | Engine CPUs |
|---|---|---|---|---|---|---|
| 1 | 24.0 | 26 / 122 ms | 2.1 | 20.4 | 49 / 132 ms | 1.0 |
| 2 | 36.9 | 33 / 174 ms | 3.5 | 37.2 | 51 / 140 ms | 1.5 |
| 4 | 38.7 | 61 / 350 ms | 3.8 | 61.9 | 54 / 154 ms | 2.8 |
| 8 | 37.3 | 106 / 798 ms | 3.9 | 81.8 | 84 / 232 ms | 3.8 |
| 16 | 36.0 | 196 / 1,801 ms | 3.9 | 81.4 | 201 / 462 ms | 3.4 |
| 32 | 32.9 | 399 / 4,121 ms | 3.8 | 81.6 | 462 / 888 ms | 3.3 |

- No errors and no restarts on either side at any level.
- Hotdata's 95th percentile is lower at every level from 2 clients on.
- Memory stayed under 830 MiB on ClickHouse and under 325 MiB on the Hotdata engine.
- Beside the engine, the bridge used up to 0.4 CPU on average.

### Warm, one query at a time

Over the 77 queries that both answer:

| | ClickHouse | Hotdata |
|---|---|---|
| Sum of the medians | 3.34 s | 3.04 s |
| Median query | 28.9 ms | 40.6 ms |
| Time ÷ ClickHouse (geometric mean) | | 0.66× |
| Queries faster than ClickHouse | | 30 of 77 |

Hotdata's typical query is slower than ClickHouse's, and its total is lower. The bridge answers some of
ClickStack's queries in a few milliseconds, from the rollups and from its own short-lived caches.

## What is not matched

- Hotdata also uses a Postgres (1 vCPU, 3.75 GiB) and a 1 GB Redis. ClickHouse has neither.
- Hotdata keeps its data in a GCS bucket and reads it through the cache on the node's disk. ClickHouse uses
  a 20 GiB disk.
- ClickHouse runs with its default settings. Hotdata runs with the settings recommended for ClickStack.
- At list prices (`us-central1`, always on, without the cluster fee both share), the Hotdata side is about
  $266 a month (pods $179, Postgres $51, Redis $36) and the ClickHouse side about $161.
- This is one dataset that fits in memory on both sides, and one run. Results on other data and hardware
  will differ.
