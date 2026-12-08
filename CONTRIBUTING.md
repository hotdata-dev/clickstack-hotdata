# Contributing

Setup for working on `bridge.py`. To only use the bridge, see the [README](README.md).

## Run the tests

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
for t in tests/test_*.py; do .venv/bin/python "$t" || break; done
```

The tests need no Hotdata or ClickStack.

## Run the bridge from source

```bash
HOTDATA_URL=https://<your-hotdata-url> HOTDATA_API_KEY=<key> HOTDATA_DATABASE_ID=<database id> \
  .venv/bin/python bridge.py   # :8123, logs every query to bridge.log.jsonl
```

## Build the image

```bash
docker build -t clickstack-hotdata .
```
