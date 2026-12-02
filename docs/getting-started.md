# Getting Started

## Install

This project uses `uv` with a checked-in `uv.lock`.

```sh
# Development environment
uv sync --locked

# Runtime-only environment
uv sync --locked --no-dev
```

## Run the Exporter

Set credentials:

```sh
export TP_LINK_USERNAME="you@example.com"
export TP_LINK_PASSWORD="your-password"
```

Run:

```sh
uv run prom-exporter \
  --prometheus-port 8090 \
  --tapo-plug-devices 10.10.2.100,10.10.2.101
```

Tapo uses live probing on each scrape by default:

```yaml
exporters:
  tapo:
    prometheus_options:
      refresh_interval: null
```

To opt into background polling, set `refresh_interval` to a positive integer number of seconds.
Existing configuration files with an integer retain their chosen polling mode until changed to
`null`. Live scrapes share an in-progress refresh and fall back to the previous completed snapshot
if their wait exceeds `scrape_timeout` (default `10.0` seconds); the refresh continues in the
background to serve later scrapes. Set Prometheus's scrape timeout above that budget to leave time
for serialization and network transfer.

The runtime logs the enabled scrape paths. [Set up UniFi air monitoring](unifi-air-quality.md) to add the second worker.

Scrape endpoint:

- `http://localhost:8090/metrics/tapo`

## Development Checks

The development environment includes `prek` for Git hooks, `ty` for type checking, and SlipCover
for coverage collection. Python 3.11 through 3.14 are tested in CI.

```sh
uv run --locked prek install
uv run --locked pytest
uv run --locked ty check
uv run --locked prek run --all-files
make coverage
```

`uv run --locked pytest` and `make test` run tests in parallel with pytest-xdist, using up to four
workers by default. Pass `-n 2` to pytest to choose a worker count, or `-n 0` for serial debugging.
`make coverage` uses the same parallel settings under SlipCover, merges worker coverage, and
writes `coverage.xml` and `coverage.svg`.
SlipCover currently requires Python older than 3.15.
