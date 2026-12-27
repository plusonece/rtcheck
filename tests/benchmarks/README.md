# Scan benchmark

`benchmark_scan.py` measures RTCheck's discovery and sequential scan path on
Linux x86-64 with Python 3.12. Each run creates a temporary directory containing
the requested number of small shell scripts. Every script has one pipeline:

```sh
echo record-N | echo normalized-N
```

The inputs are deterministic and generated locally. They are useful for tracking
startup and per-file overhead, but they do not model the size or command mix of a
real repository.

## Run it

After installing the locked development dependencies and the supported Java 17
runtime, run the CI-sized smoke benchmark:

```sh
uv run --locked --python 3.12 --extra dev python tests/benchmarks/benchmark_scan.py \
  --counts 1 10 --typical-count 2 --repetitions 1
```

To regenerate the initial baseline with three repetitions at 1, 20, 100, and
1,000 files:

```sh
uv run --locked --python 3.12 --extra dev python tests/benchmarks/benchmark_scan.py \
  --counts 1 100 1000 --typical-count 20 --repetitions 3 \
  --output tests/benchmarks/baseline-linux-x86_64-py312-java17.json
```

The benchmark exits unsuccessfully if any generated file is left unchecked or
has a failure or timeout. It records results before returning that failure so
the JSON can still help diagnose an incomplete run.

## Report fields

- `discovery_ms` measures config loading and scan-plan creation.
- `worker_ready_ms` measures the worker process setup and ready handshake. It
  sums startup time across worker replacements in that run.
- `analysis_ms` measures coordinator and scan work after subtracting worker
  startup time from the coordinator wall time. It includes IPC and per-file
  coordination overhead.
- `end_to_end_ms` is discovery plus coordinator wall time, including worker
  startup.
- `peak_rss_bytes` is the largest sampled sum of RSS for the benchmark process
  and its descendants. Sampling runs every 10 ms, so very short peaks may be
  missed.
- `worker_restarts`, `worker_crashes`, `failed_files`, and `timeouts` describe
  recovery and incomplete scans. The successful baseline should have zero for
  each of these fields.
- P50 is the median. P95 uses the nearest-rank method; with three repetitions,
  P95 is the slowest measured run.

The report stores the checkout commit and whether tracked source files had
uncommitted changes, along with Python and Java versions, CPU count, and RT
engine identity so later runs can be compared against the same inputs. The
initial baseline is a local synthetic reference, not a performance guarantee or
a claim about real-world repositories. CI runs only the smoke-sized workload
and checks completion; it does not enforce timing thresholds because shared
runner timing is noisy.
