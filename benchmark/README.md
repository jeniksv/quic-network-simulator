# Python benchmark runner

The runner uses Python's standard library and the existing `docker-compose.yml`.
The matrix has three dimensions: NGINX configurations from `configs.json`,
network scenarios from `scenarios.json` and h2load workloads from `workloads.json`.
Every combination is one cell, and every cell runs once per repetition.

## Preparation

Use Docker Compose v2 with support for the `interface_name` setting in the
existing Compose file. Run one simulator stack at a time: its container names
and network subnets are fixed.

Build the images before running the matrix:

```sh
docker build -f endpoint/DockerfileH2load -t h2load:local endpoint
docker build -f endpoint/DockerfileNginx -t nginx-build:local endpoint
docker compose --env-file benchmark/defaults.env build
```

The Compose file expects certificates in `benchmark/certs` and files to serve in
`benchmark/www`. For the default workload, prepare a self-signed test certificate
and a 10 MiB file, unless they already exist:

```sh
mkdir -p benchmark/certs benchmark/www
openssl req -x509 -newkey rsa:2048 -nodes -days 365 \
    -keyout benchmark/certs/cert.key -out benchmark/certs/cert.crt \
    -subj /CN=server4 -addext subjectAltName=DNS:server4,DNS:server46
for file in 1k 10k 100k 1M 10M 100M 1G; do truncate -s "$file" "benchmark/www/$file.bin"; done
```

## Run

Pass JSON files with scenarios, NGINX configurations and workloads:

```sh
python3 benchmark/run.py \
    --scenarios benchmark/scenarios.json \
    --configs benchmark/configs.json \
    --workloads benchmark/workloads.json
```

`scenarios.json` is a JSON array of named scenarios. `configs.json` is a JSON
array where each object describes **one NGINX configuration** (one matrix row):

```json
[
  {"name": "cubic-1", "worker_processes": 1, "quic_congestion_control": "cubic"},
  {"name": "bbr2-1", "worker_processes": 1, "quic_congestion_control": "bbr2"},
  {"name": "bbr2-4", "worker_processes": 4, "quic_congestion_control": "bbr2"}
]
```

Every configuration runs against **every scenario and every workload**. In
this example, three configurations, six scenarios and two workloads produce 36
cells; with `--repetitions 5`, that is 180 sequential runs. To run one row,
provide a JSON file with one object. No combinations of directive values are
created, and `run.py` does not accept directives or scenarios as CLI arguments.

NGINX directive names are JSON keys. Missing values use the defaults in
`runner/directives.py`: one worker, the `quiche` backend and a 4 MiB stream
buffer. `quic_congestion_control` and `quic_pmtud_pkts_between_probes` are
omitted by default, and `null` omits `http3_stream_buffer_size`. `backend`
selects the QUIC implementation in the template's
`listen 443 quic=<backend> reuseport sndbuf=4m;` directive. Unknown directive
names are errors. NGINX validates the generated configuration.

The server replaces the queueing discipline of its interface with
`fq flow_limit 1000` before NGINX starts. Otherwise the veth interface of the
container keeps `noqueue`, which sends every datagram at once. Only `fq` holds
a datagram until its release time (`SO_TXTIME`), which the quiche backend sets
when it paces; in the quiche version used, only bbr2 paces, and the datagrams
of the other configurations leave at once. NGINX hands over the datagrams due
within 1/8 of the smoothed RTT (1–5 ms) and delays the rest with a timer, so
without `fq` bbr2 would send bursts of up to that much data. `fq` limits the
datagrams of one UDP socket to `flow_limit` (default 100) and charges them to
its send buffer, hence the 4 MiB `sndbuf` of the `listen` directive.

`scenarios.json` only describes the simulated network. `parameters` is passed
to the simulator as `SCENARIO`; `--delay` is one-way and `--queue` is measured
in packets:

```json
[
  {"name": "lan", "parameters": "simple-p2p --delay=1ms --bandwidth=1000Mbps --queue=200"},
  {"name": "crosstraffic", "parameters": "tcp-cross-traffic --delay=25ms --bandwidth=100Mbps --queue=30"}
]
```

The h2load client is described by `workloads.json`, a JSON array of named
h2load argument strings:

```json
[
  {"name": "bulk-10M", "client_params": "-n30 -c1 -m1 --alpn-list=h3 https://server4/10M.bin"},
  {"name": "web-100k", "client_params": "-n300 -c8 -m10 --alpn-list=h3 https://server4/100k.bin"}
]
```

`client_params` is passed to the client as `CLIENT_PARAMS` and overrides the
value in the Compose environment file.

`--defaults` selects the Compose environment file (default:
`benchmark/defaults.env`). The `--scenarios`, `--configs` and `--workloads`
options default to the files in `benchmark/`.

`CAPTURE=1` in the Compose environment file records packet captures and
keeps the output of the simulator scenario, such as the per-packet log of
`drop-rate`, in `sim/console.log`. Otherwise the scenario output is
discarded: the simulator writes it from its event loop, and a blocked write
can make the run exceed `HARD_LIMIT`.

`--repetitions` sets how many times every cell runs (default: 1). The whole
matrix runs once before the next repetition starts, so slow changes on the host
are spread across all cells instead of affecting a single configuration.
Within a repetition, scenarios and workloads keep the order of the input files.
For each of their combinations, all configurations run one after another, each
time in a new random order, so compared configurations run close together in
time and none of them always runs first.

`--seed` sets the seed of the random order; by default a random seed is chosen.
The runner prints the seed and stores it in every `result.json` together with
`run_order`, the position of the run in the matrix (from 1). The same seed with
the same input files and number of repetitions gives the same order.

`--repetitions` sets how many times every cell runs (default: 1). The whole
matrix runs once before the next repetition starts, so slow changes on the host
are spread across all cells instead of affecting a single configuration.
Within a repetition, scenarios and workloads keep the order of the input files.
For each of their combinations, all configurations run one after another, each
time in a new random order, so compared configurations run close together in
time and none of them always runs first.

`--seed` sets the seed of the random order; by default a random seed is chosen.
The runner prints the seed and stores it in every `result.json` together with
`run_order`, the position of the run in the matrix (from 1). The same seed with
the same input files and number of repetitions gives the same order.

`--output` specifies a new directory; otherwise a timestamped directory is
created under `benchmark/results`. Existing output directories are never reused.
Every run has its own `<config>/<scenario>/<workload>/r<repetition>` directory,
named after the entries in the input files and numbered from `r1`, containing:

| Path | Contents |
| --- | --- |
| `conf/nginx.conf` | Configuration used for this run |
| `client/console.log` | Client stdout and stderr |
| `client/h2load.json` | Original h2load measurements, if produced |
| `sim/console.log` | Simulator stdout and stderr; the scenario output only with `CAPTURE=1` |
| `sim/*.pcap` | Simulator packet captures, with `CAPTURE=1` |
| `server/console.log` | Server stdout and stderr |
| `server/access.log`, `server/error.log` | NGINX logs |
| `nginx-test.log` | Configuration validation output |
| `compose.log` | Compose startup and shutdown output |
| `result.json` | Configuration, scenario and workload names, scenario and client parameters, repetition number, run order, seed, exit codes of the containers, status and errors |

The runner computes no statistics and does not copy the measurements:
`client/h2load.json` is their only copy, and `result.json` records only what
ran and whether it succeeded. Analysis reads both from the output directory.

Each run validates its configuration with `nginx -t` in the server image, then
runs Compose until a container exits, which stops the others. The run succeeds
when the simulator, the server and the client all exited with 0. The simulator
exits with another code when its scenario fails, such as on exceeding
`HARD_LIMIT`, and the client with the exit code of h2load. Failed requests and
response statuses do not fail the run: h2load exits with 0 and reports them in
`h2load.json`.
The runner stops
the services, collects their logs, and removes the stack even after failure
or Ctrl-C. A workload failure does not stop subsequent runs; a cleanup
failure does, to avoid starting another run over a leftover stack.

The CLI exits with 0 when all runs succeed, 1 on failure, or 130 on Ctrl-C.

## Package

`runner` is an ordinary Python package in `benchmark/runner`. `run.py` parses
the input files, creates `NginxConf`, `Scenario` and `Workload` objects, and
passes them to `Matrix`, which creates one `Cell` per combination and
repetition, in the order in which they run. `Matrix.run()` invokes
`Cell.run(compose)` for each of them, which writes its `result.json`.
`DockerCompose` wraps the Compose CLI.

`NginxConf` resolves every directive from its configuration object or default,
and fills the directive placeholders in the unchanged
`conf/nginx.conf.template`; directive classes do not know about NGINX blocks.
To add a directive, subclass `NginxDirective`, set `name` and optionally
`default` and `optional` (lets `null` omit the directive), add the class to
`DIRECTIVE_TYPES`, and add its placeholder to the template. The placeholder is
the upper-case directive name between double underscores, such as
`__WORKER_PROCESSES__`.
