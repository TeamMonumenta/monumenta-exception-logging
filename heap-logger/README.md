# heap-logger

Receives heap dump notifications from the Minecraft exception-reporting plugin, analyzes
the dump using the `heaptool` Rust binary, and sends each detected leak pattern to the
exception-logger as a synthetic exception. Deployed as a Kubernetes DaemonSet so each
physical node has a local instance with direct access to its node-local heap dump files.

## How it fits in the pipeline

1. A Minecraft server receives a low-memory event from MonumentaNetworkRelay, or a
   developer runs `/spark heapdump` manually.
2. The exception-logging plugin's always-on log watcher detects spark's completion
   message, extracts the output path, and POSTs a job to this service.
3. heap-logger queues the job. Jobs are processed one at a time, smallest dump first (heap
   dumps are multi-GB and running heaptool concurrently would exhaust node memory), and each
   waits until the node has enough memory available for heaptool. A run killed by a signal
   (usually the OOM killer, since this pod is the first to go when a node runs short) is
   retried later. If the whole container is killed or the pod evicted instead, the queue is
   lost and those dumps stay unanalyzed in the dump directory. A dump that can't be analyzed, because it needs more memory than the
   node or pod could ever give heaptool, because heaptool keeps getting killed, or because
   heaptool fails, is reported to the exception-logger as a
   `HeapAnalysisFailedException` instead.
4. `heaptool --json` analyzes the dump and returns a JSON array of leak patterns.
5. Each pattern is formatted as a synthetic exception and POSTed to the exception-logger,
   where it is fingerprinted, grouped, and surfaced in Discord.
6. The processed dump is moved to a `processed/` subdirectory for optional retention.

## Ingest API
```
POST /ingest
Content-Type: application/json
```
```json
{
  "heapdump_path": "plugins/spark/heap-2026-04-30_23.26.24.hprof",
  "exception_logger_url": "http://exception-logger.play.svc.cluster.local/ingest",
  "exception_logger_token": "<the tracker's ingest token>",
  "server_id": "survival-0"
}
```

Returns HTTP 202 immediately. The job is queued for background processing.

`exception_logger_token` is the token the plugin sends with its own events
(`EXCEPTLOG_INGEST_TOKEN`), passed through so that heap-logger's reports are accepted by the
same tracker. It is optional; without it the reports go out with no `Authorization` header.

`heapdump_path` is the relative path as logged by spark. heap-logger strips the directory
component and resolves the filename against `HEAPLOG_HEAPDUMP_DIR`.

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `HEAPLOG_PORT` | `8081` | HTTP listen port |
| `HEAPLOG_HEAPTOOL_PATH` | `/usr/local/bin/heaptool` | Path to the heaptool binary |
| `HEAPLOG_HEAPTOOL_EXTRA_ARGS` | `` | Extra args passed to heaptool. `--json` is always added implicitly and must not be included here. |
| `HEAPLOG_RETENTION_DAYS` | `0` | Days to retain processed dumps before deletion. `0` disables deletion (keep all). |
| `HEAPLOG_HEAPDUMP_DIR` | `/spark` | Directory where heap dumps are written by spark inside this container. |
| `HEAPLOG_MEMORY_PER_DUMP_BYTE` | `0.6` | Memory heaptool needs per byte of dump (0.42 measured on a 2.1 GB shard dump). |
| `HEAPLOG_NODE_RESERVE_MB` | `8192` | Memory to leave for the rest of the node. heaptool waits until `MemAvailable` covers both. |
| `HEAPLOG_MEMORY_POLL_SECONDS` | `60` | How often to check `MemAvailable` while waiting. |
| `HEAPLOG_MAX_ATTEMPTS` | `3` | Runs of heaptool per dump before giving up, if it keeps being killed (usually OOM). Other failures aren't retried. |
| `HEAPLOG_RETRY_DELAY_SECONDS` | `1800` | Wait before retrying a killed run. |

## Processed dump lifecycle

After analysis completes (whether or not any patterns were found, and also when
heap-logger gives up on the dump), the `.hprof` file is moved to a `processed/` subdirectory under `HEAPLOG_HEAPDUMP_DIR`. If `HEAPLOG_RETENTION_DAYS`
is set to a value greater than 0, any file in `processed/` whose modification time is older
than that many days is deleted at the end of each job.

## Synthetic exception format

Each leak pattern is reported as an exception with these fields:

```
class_name : com.playmonumenta.memoryleak.MemoryLeakException
message    : Leaked: <first class in retention chain> x <instance count>
frames     : one frame per step in the retention chain
             class_name = the class at that step
             method     = the field holding the reference, or "<ref>" if unknown
```

The `message` field is the fingerprint key. The same leak pattern appearing on multiple
servers will be grouped into a single exception group by the exception-logger because
the first class and instance count are deterministic per pattern type.

A dump that couldn't be analyzed is reported once, with no frames:

```
class_name : com.playmonumenta.memoryleak.HeapAnalysisFailedException
message    : why, e.g. "heaptool was killed by signal 9 on all 3 attempts"
```

The dump's path is in the event's log message rather than the exception message, so each
kind of failure is one group however many dumps it happens to.

## Running locally

Build heaptool first (from the monumenta-automation repo):

```bash
cd ~/dev/monumenta/monumenta-automation/rust
cargo build --release --bin heaptool
```

Then install Python dependencies and start the server:

```bash
cd heap-logger
pip install -r requirements.txt
HEAPLOG_HEAPTOOL_PATH=~/dev/monumenta/monumenta-automation/rust/target/release/heaptool \
HEAPLOG_HEAPDUMP_DIR=/path/to/heapdump/dir \
python server.py
```

Send a test job (adjust paths and URLs as needed):

```bash
curl -X POST http://localhost:8081/ingest \
  -H 'Content-Type: application/json' \
  -d '{"heapdump_path":"heap-test.hprof","exception_logger_url":"http://exception-logger.play.svc.cluster.local/ingest","server_id":"test-0"}'
```

## Building

```bash
docker build -t heap-logger .
```

The Dockerfile uses a two-stage build: a Rust stage clones monumenta-automation and
builds heaptool, then a Python stage copies the binary and installs the service.

## Deploying to Kubernetes

heap-logger is deployed as a cluster-wide DaemonSet

Minecraft pods in any namespace reach the local node's instance via the Service, which
uses `internalTrafficPolicy: Local` to route each pod's traffic to the DaemonSet pod on
the same node. Set `HEAPLOG_INGEST_URL` in each Minecraft pod to the full cross-namespace
FQDN:

```
http://heap-logger.<namespace>.svc.cluster.local:8081/ingest
```
