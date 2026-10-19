# filebench

Self-contained Pixel 6 file/memory benchmark, usable both as an expf packaged
backend and as a standalone device script.

Files:

- `backend.json` — expf manifest/params.
- `run.sh` — self-contained device entry; embeds the aarch64 `fault_bench`
  binary as base64, so only this file has to be pushed for normal use.
- `fault_bench.c` — source of the mmap benchmark.
- `fault_bench` — prebuilt aarch64 binary (manual use / rebuild reference).

## What it does

`run.sh`:

1. optionally locks CPU frequencies at the 75% OPPs via
   `global_freq_lock` (little 1328MHz, mid 1663MHz, big 2048MHz);
2. pins the benchmark with `taskset` (Android toybox mask format, e.g. CPU7 =
   `80`);
3. sets f2fs/ext4 folio-order caps, readahead min_order, and 16K mTHP;
4. drops caches before each dd run;
5. records per-run time and `file_alloc_order2` / order0 allocation deltas.

Modes:

- `dd` — create a file, then block-size sweep (`block_kb`, default `4,16,64,1024`)
- `read_file` — read an existing `path` (e.g. a read-only ext4 file), no create/truncate
- `mmap_anon` — anonymous mmap fault + `MADV_PAGEOUT` swapin
- `mmap_file` — file mmap with readahead
- `mmap_file_random` — file mmap with `MADV_RANDOM`/`FADV_RANDOM`
- `all` — all of the above

Results are written to `$EXPF_OUT/results.csv` (dd) and
`$EXPF_OUT/results.txt` (mmap).

## expf usage

Example config (packaged backends do not support a `precondition`; do setup
inside the script):

```json
{
  "config_version": 2,
  "name": "filebench_16k_dd",
  "config": {
    "rounds": 1,
    "exp_ctx": {
      "platform": "pixel",
      "exp_name": "filebench_16k_dd",
      "serial": "SERIAL_PLACEHOLDER"
    },
    "sysctl_nodes": [],
    "boot_params": [],
    "backend": {
      "name": "filebench",
      "config": {
        "mode": "dd",
        "cap": 2,
        "min_order": 2,
        "mthp": "16k",
        "mb": 256,
        "iters": 4,
        "block_kb": "4,16,64,1024",
        "cpu": 7,
        "lock_freq": 1,
        "unlock_on_exit": 1,
        "drop_caches": 1
      }
    }
  },
  "sample_config": {"enabled": false}
}
```

```bash
expf validate <config>
expf run --serial <serial> --out-base <dir> <config>
```

## Standalone usage

```bash
adb push run.sh /data/local/tmp/filebench_run.sh
adb shell chmod 755 /data/local/tmp/filebench_run.sh
adb shell su -c 'EXPF_OUT=/data/local/tmp/fb16 \
  sh /data/local/tmp/filebench_run.sh --mode all --cap 2 --min_order 2 \
  --mthp 16k --mb 256 --iters 4 --block_kb 4,16,64,1024 --cpu 7 \
  --lock_freq 1 --unlock_on_exit 1'
```

4K:

```bash
adb shell su -c 'EXPF_OUT=/data/local/tmp/fb4 \
  sh /data/local/tmp/filebench_run.sh --mode dd --cap 0 --min_order 0 \
  --mthp 4k --mb 256 --iters 4 --block_kb 4,16,64,1024 --cpu 7 \
  --lock_freq 1 --unlock_on_exit 1'
```

`--unlock_on_exit 0` leaves the frequency lock in place (the expf platform
already locks it).

## Stop

The device script checks `--stop_file` (default
`/data/local/tmp/filebench.stop`) before each dd block and while mmap runs. To
stop a run:

```bash
adb shell su -c 'touch /data/local/tmp/filebench.stop'
```

The running script kills its own benchmark child by PID and exits.

The script removes a stale stop token at startup, prints `STOPPED`, and exits
130. The expf parameter is:

```json
"stop_file": "/data/local/tmp/filebench.stop"
```

## Notes

- Runtime writes to `f2fs_*_folio_order_cap` / `ext4_*_folio_order_cap` only
  affect inodes created afterwards. This script removes and recreates the file
  after setting the caps for file modes.
- `ext4_cap` defaults to `-1` (leave ext4 untouched). Use a boot-time
  `fs_disable_large_folio` param for read-only ext4 partitions, because their
  inodes already exist at boot.
- `read_file` needs an existing readable `path`; it never creates or truncates
  the target.
- On older 7.1 trees, `readahead_upstream=0` is required to enable f2fs large
  folios; the script sets it if the parameter exists. On the split 6.18/7.1
  code it is a deprecated no-op.
- `taskset` on Android toybox uses a hex CPU mask, not `-c`.

## Rebuild

```bash
$ANDROID_NDK/toolchains/llvm/prebuilt/linux-x86_64/bin/aarch64-linux-android30-clang \
  -O2 -o fault_bench fault_bench.c
```
