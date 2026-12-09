# Smaller run directories: no compile cache, stream compressed at run end (2026-11-26)

## Problem

Measured on 2026-11-26: about 420 runs a day, and `runs/` held 15.3 GB for the last 7 days (the window gc keeps
whole). The two largest parts were not needed to read a result or to resume a run:

| Part | 7 days | What it is |
|---|---|---|
| `stdout.raw` | 5.9 GB | Copilot's JSONL event stream. Nothing reads it once `summary.json` exists (see the gc-prune design). Before this change it stayed uncompressed until gc pruned the run. |
| `tmp/node-compile-cache` | 3.6 GB | Node's V8 compile cache, about 2 MB a run. It is written fresh into each run's private `TMPDIR` and never reused. |

Resuming needs `home/` (Copilot's session state) and the `--isolate` clone, nothing else.

## Change

1. `build_env` sets `NODE_DISABLE_COMPILE_CACHE=1` as a default that `--env NODE_DISABLE_COMPILE_CACHE` replaces.
   Copilot and every Node tool it runs start without the cache, and `module.enableCompileCache()` reports it
   disabled. The cost is startup time: Copilot already paid it on every run, because each run started with an empty
   cache, while a Node test suite the model runs inside one run loses the cache it would have built up.
2. When `_supervise` returns normally (summary written), `supervise`:
   - first gives up the session lock of a session turn: the launcher passes its fd number as a third argument, so
     the next turn can start during compression;
   - then compresses `stdout.raw` to `stdout.raw.xz` with `compress_stream`.

   A compression failure (`OSError`, `lzma.LZMAError`) goes to `supervisor.log` and leaves `stdout.raw` for gc. The
   failure path (an exception in `_supervise`) does not compress.
3. `compress_stream` deletes any `stdout.raw.xz.tmp` it finds and creates its own exclusively (`"xb"`), so it never
   writes through a leftover file or symlink. It deletes the tmp it created if writing or publishing fails, and
   never one another process created. Callers catch `lzma.LZMAError` as well as `OSError`.
4. gc leaves an ended, unmarked run whose recorded supervisor is still alive. That supervisor may still be
   compressing, and gc would otherwise drop or race its tmp file (only reachable with a very small
   `--older-than`). It reads one `ps` table per pass, taken again after settling a run, since that run's supervisor
   may be newer than the table. Marked runs are skipped, so the cost does not grow with the pruned history.

## Kept as is

- The stream of a run whose supervisor failed or was lost stays `stdout.raw` until gc prunes the run, as before. A
  run that merely ended `failed` (a Copilot error) has a healthy supervisor, so its stream is compressed.
- Rewriting a summary that went missing reads the stream from `stdout.raw.xz` when `stdout.raw` is gone.
- `tmp/` is not deleted at run end: a resumed conversation may still refer to tool-output files Copilot spilled
  there.

## Result

On a minimal live run the run directory went from 2.5 MB to 412 KB, with `tmp/` empty and the stream readable with
`xz -dc`. Resuming that run worked.
