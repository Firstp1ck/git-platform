# Performance measurements

Eight requests sent through four local clients took 40 ms on the large
installation, down from 135 ms. The server now lets independent SQLite
readers see committed data in separate snapshots without acquiring the writer
lock. It selects a page of projects before loading the star counts, forks
and language estimates that appear on that page.

The CLI builds only the requested command group and reuses connections
for reads. Writes use a fresh connection so a server closing an idle
socket cannot strand a submission. Git reads batch related ref lookups,
with exact checks for missing or damaged refs. Code search can read up to
four repositories at once.

## Workloads and results

These Linux loopback runs compare `241bdd6` with `aa3867a` before the
shared contribution features. Both used Python 3.13.12, Git 2.56.1, the
same frontend build and the same resource limits. The typical installation
had 40 repositories, 116 stars and a 1,500-file tree. The large one had
2,500 repositories, 11,635 stars and a 15,000-file tree.

All times are milliseconds, before → after. The first request for a case
includes any one-time work for that case. The operating system caches
were left intact. Warm times are medians of subsequent samples. Speedup
divides the large warm baseline by the new median.

| Operation | Typical warm | Large first | Large warm | Speedup |
| --- | ---: | ---: | ---: | ---: |
| Eight requests, four clients | 96.73 → 39.73 | 146.81 → 41.37 | 134.66 → 39.53 | 3.41× |
| Stars | 9.25 → 5.15 | 19.07 → 5.80 | 18.19 → 5.66 | 3.21× |
| Feed | 11.23 → 6.16 | 23.57 → 9.29 | 23.07 → 9.06 | 2.55× |
| Five parallel PR requests | 36.72 → 22.79 | 41.30 → 25.15 | 37.53 → 22.63 | 1.66× |
| Literal code search | 13.08 → 8.18 | 16.96 → 9.63 | 15.45 → 8.82 | 1.75× |
| Create issue | 26.63 → 9.39 | 39.11 → 21.03 | 26.98 → 8.73 | 3.09× |
| CLI recent projects | 56.28 → 37.71 | 65.35 → 40.31 | 60.83 → 39.11 | 1.56× |
| CLI paged API read | 56.05 → 40.11 | 184.42 → 98.96 | 175.77 → 95.44 | 1.84× |

The main JavaScript response shrank from 707,385 to 208,285 bytes with
gzip. Compression raised the first local request from 2.59 to 15.81 ms.
The cached response took 0.52 ms. Server peak resident memory rose from
66,548 to 68,036 KiB on the typical workload and fell from 78,200 to
73,952 KiB on the large one. These are local measurements. Network
latency, browser rendering and other hosts can change the result.

## Reproduce the comparison

Prepare both versions with the locked backend environment and the same
built frontend. Use the [same benchmark script](../tests/perf_bench.py)
in each checkout, including the older one. Run the first command from the
baseline and the second from the version being measured, pointing both at
the same results file. Repeat with `--scale typical`.

```sh
backend/.venv/bin/python -B tests/perf_bench.py --scale large --samples 7 --output "$HOME/gp-large.json"
backend/.venv/bin/python -B tests/perf_bench.py --scale large --samples 7 --compare "$HOME/gp-large.json"
```

The script creates temporary users, data, Git history and a local server.
It measures seven HTTP samples, six CLI launches and four language scans.
It checks read fingerprints after removing volatile fields, verifies
decompressed assets byte for byte and checks successful status codes for
writes and parallel requests. A dash in the comparison means the metric
has no response fingerprint. Run the [verification suites](../README.md#verification-and-recovery)
for coverage of permissions, recovery and interrupted writes.
