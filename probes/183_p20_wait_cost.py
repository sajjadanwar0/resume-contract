#!/usr/bin/env python3
"""Probe 183 (P20): what the two hand-over waits cost.

Probe 182 showed that either wait closes the window between two tasks of the
functional API under durability="sync".  It could not price them: it ran one
process per variant in a fixed order, so warm-up and drift sat in the
difference.  This probe prices them with a design that removes both.

Design
  * Five arms: stock, stock_again, wrapper_only, block, chain.
    stock_again is the stock build a second time.  Its difference from stock
    is the noise floor of the whole method (an A/A control).
    wrapper_only installs the put_writes wrapper of the waits and does not
    wait.  It prices the run-time patch itself, so that block minus
    wrapper_only is the price of the blocking wait alone.
  * BLOCKS blocks.  In each block the five arms run once, in an order drawn
    from a seeded generator.  Each arm is a fresh process on a fresh database.
  * Before it measures, every process runs one seq3 invoke on a saver whose
    task-result write sleeps SLOW_WRITE_MS.  An arm that waits needs at least
    three such sleeps in a row.  An arm that does not wait overlaps them.
    The probe fails if a waiting arm is fast there, or a non-waiting arm slow:
    the first means the wait is not active in the priced process, the second
    that the installed release already waits and there is nothing to price.
  * In a process, each workload gets WARMUP unmeasured runs and then RUNS
    measured runs.  A run is one invoke(..., durability="sync") on a new thread.
  * The unit of analysis is the block.  For each block and workload we take
    the median of each arm and the paired difference to stock in that block.
    We report the median of those differences with a bootstrap interval over
    blocks, the ratio, and in how many blocks the arm was slower.

Workloads (functional API, one entrypoint)
  seq3    three tasks in sequence, empty bodies
  seq10   ten tasks in sequence, empty bodies
  fan4    four tasks started together, then joined
  io5     three tasks in sequence, each sleeping 5 ms (a step that does I/O)
The cost per extra task is (seq10 - seq3) / 7, paired by block.

The two waits are the code of probe 182, installed at run time.  Nothing on
disk is touched.  The figures therefore price the waits as run-time patches,
wrapper included; wrapper_only shows how much of the figure is the wrapper.  The blocking wait is not run on wide fan-outs: probe 182
showed that it does not finish when the tasks outnumber the pool threads.

Usage
  python probes/183_p20_wait_cost.py                       # SQLite
  python probes/183_p20_wait_cost.py --backend postgres    # PostgreSQL
Receipt: results/controls/183_results_<label>[_postgres].json
"""
import argparse
import asyncio
import base64
import concurrent.futures
import hashlib
import json
import os
import platform
import random
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path

ARMS = ("stock", "stock_again", "wrapper_only", "block", "chain")
VARIANT_OF = {"stock": "stock", "stock_again": "stock", "wrapper_only": "placebo",
              "block": "block", "chain": "chain"}
WAITS = {"stock": False, "stock_again": False, "wrapper_only": False, "block": True, "chain": True}
SLOW_WRITE_MS = 40
WORKLOADS = ("seq3", "seq10", "fan4", "io5")
PG_DSN_DEFAULT = os.environ.get("PROBE_PG_DSN", "postgresql://postgres:pg@localhost:5432/postgres")
CHILD_TIMEOUT_S = 900
IO_SLEEP_S = 0.005
BOOTSTRAP_RESAMPLES = 5000


def installed_loop():
    """Whether the installed pregel loop is the file the wheel recorded, and its sha256."""
    try:
        files = distribution("langgraph").files or []
        entry = next(f for f in files if str(f) == "langgraph/pregel/_loop.py")
        digest = hashlib.sha256(Path(entry.locate()).read_bytes()).digest()
        recorded = entry.hash.value == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        return recorded, digest.hex()
    except Exception:
        return None, None


def pins():
    out = {}
    for pkg in ("langgraph", "langgraph-checkpoint", "langgraph-checkpoint-sqlite",
                "langgraph-checkpoint-postgres", "psycopg"):
        try:
            out[pkg] = version(pkg)
        except PackageNotFoundError:
            out[pkg] = None
    return out


# ------------------------------------------------------------- the two waits
# Verbatim from probe 182, so that the priced code is the code whose effect
# on the window was measured there.
def install_wait(variant):
    """Applies one wait to the running interpreter. Nothing on disk is touched."""
    if variant == "stock":
        return
    from langgraph.pregel import _runner
    from langgraph.pregel._loop import PregelLoop

    original_put_writes, inside = PregelLoop.put_writes, threading.local()
    write_futures, guard = {}, threading.Lock()

    def put_writes(self, task_id, writes, **kwargs):
        if not getattr(self, "_rc_submit_noted", False):
            submit = self.submit

            def submit_and_note(*args, **kw):
                future = submit(*args, **kw)
                if getattr(inside, "put_writes", False):
                    inside.future = future
                return future

            self.submit, self._rc_submit_noted = submit_and_note, True
        inside.put_writes, inside.future = True, None
        try:
            out = original_put_writes(self, task_id, writes, **kwargs)
        finally:
            inside.put_writes = False
        future, inside.future = inside.future, None
        if (future is None or self.durability != "sync"
                or asyncio.iscoroutinefunction(self.checkpointer_put_writes)):
            return out
        if variant == "block":
            future.result()
        else:
            with guard:
                write_futures[task_id] = future
        return out

    PregelLoop.put_writes = put_writes
    if variant != "chain":
        return

    original_call = _runner._call

    def _call(task, func, input, **kwargs):
        seen, schedule = [], kwargs["schedule_task"]

        def schedule_and_note(*args, **kw):
            scheduled = schedule(*args, **kw)
            seen.append(scheduled)
            return scheduled

        kwargs["schedule_task"] = schedule_and_note
        handed = original_call(task, func, input, **kwargs)
        called = seen[0] if seen else None
        final = concurrent.futures.Future()

        def copy(source):
            if source.cancelled():
                final.cancel()
            elif source.exception() is not None:
                final.set_exception(source.exception())
            else:
                final.set_result(source.result())

        def after_commit(done):
            with guard:
                write = write_futures.pop(called.id, None) if called is not None else None
            if write is None:
                copy(done)
                return

            def after_write(written):
                if not written.cancelled() and written.exception() is not None:
                    final.set_exception(written.exception())
                else:
                    copy(done)

            write.add_done_callback(after_write)

        handed.add_done_callback(after_commit)
        return final

    _runner._call = _call


# ------------------------------------------------------------------- storage
def fresh_database(dsn):
    """A new, empty database on the server, created from template0."""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    name = "rc183_" + uuid.uuid4().hex[:12]
    with psycopg.connect(dsn, autocommit=True) as admin:
        server = admin.execute("SHOW server_version").fetchone()[0]
        admin.execute(f'CREATE DATABASE "{name}" TEMPLATE template0')
    parts = conninfo_to_dict(dsn)
    return name, make_conninfo(**{**parts, "dbname": name}), server


def drop_database(dsn, name):
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def open_saver(backend, target):
    """The stock saver class, with no instrumentation on the measured path."""
    if backend == "sqlite":
        from langgraph.checkpoint.sqlite import SqliteSaver
        saver = SqliteSaver(sqlite3.connect(target, check_same_thread=False))
    else:
        from langgraph.checkpoint.postgres import PostgresSaver
        from psycopg import Connection
        from psycopg.rows import dict_row
        saver = PostgresSaver(Connection.connect(target, autocommit=True, prepare_threshold=0,
                                                 row_factory=dict_row))
    saver.setup()
    return saver


# ----------------------------------------------------------------- workloads
def build(workload, saver):
    from langgraph.func import entrypoint, task

    @task
    def unit(i: int) -> int:
        return i + 1

    @task
    def slow_unit(i: int) -> int:
        time.sleep(IO_SLEEP_S)
        return i + 1

    if workload in ("seq3", "seq10"):
        length = 3 if workload == "seq3" else 10

        @entrypoint(checkpointer=saver)
        def app(x: int) -> int:
            for _ in range(length):
                x = unit(x).result()
            return x

        return app, length
    if workload == "fan4":
        @entrypoint(checkpointer=saver)
        def app(x: int) -> int:
            futures = [unit(x + i) for i in range(4)]
            return sum(f.result() for f in futures)

        return app, sum(i + 1 for i in range(4))
    if workload == "io5":
        @entrypoint(checkpointer=saver)
        def app(x: int) -> int:
            for _ in range(3):
                x = slow_unit(x).result()
            return x

        return app, 3
    raise ValueError(workload)


def child(arm, backend, target, warmup, runs):
    """One arm in one block: every workload, warm-up first, then measured runs."""
    variant = VARIANT_OF[arm]
    install_wait(variant)      # "placebo" takes the put_writes wrapper and neither wait
    from langgraph.pregel import _runner
    from langgraph.pregel._loop import PregelLoop
    patched = {"put_writes": PregelLoop.put_writes.__module__ == __name__,
               "call": _runner._call.__module__ == __name__}
    expected = {"stock": (False, False), "placebo": (True, False),
                "block": (True, False), "chain": (True, True)}[variant]
    if (patched["put_writes"], patched["call"]) != expected:
        print(json.dumps({"error": f"arm {arm}: wait not installed as expected: {patched}"}))
        return 2
    saver = open_saver(backend, target)

    class SlowWrites(type(saver)):
        def put_writes(self, config, writes, *args, **kwargs):
            time.sleep(SLOW_WRITE_MS / 1000.0)
            return super().put_writes(config, writes, *args, **kwargs)

    slow_app, _ = build("seq3", SlowWrites(saver.conn))
    began = time.perf_counter_ns()
    slow_app.invoke(0, {"configurable": {"thread_id": "slow-" + uuid.uuid4().hex[:8]}}, durability="sync")
    slow_ms = (time.perf_counter_ns() - began) / 1e6
    in_a_row = 3 * SLOW_WRITE_MS
    if WAITS[arm] and slow_ms < in_a_row:
        print(json.dumps({"error": f"arm {arm}: the wait is not active: three {SLOW_WRITE_MS} ms result "
                                   f"writes took {slow_ms:.1f} ms in total, less than {in_a_row} ms"}))
        return 4
    if not WAITS[arm] and slow_ms >= in_a_row:
        print(json.dumps({"error": f"arm {arm}: this build already waits for each result write "
                                   f"({slow_ms:.1f} ms for three {SLOW_WRITE_MS} ms writes), "
                                   f"so there is no stock baseline to price a wait against"}))
        return 5
    out = {"arm": arm, "slow_write_run_ms": round(slow_ms, 2), "durations_us": {}}
    for workload in WORKLOADS:
        app, want = build(workload, saver)
        durations = []
        for i in range(warmup + runs):
            config = {"configurable": {"thread_id": f"{workload}-{i}-{uuid.uuid4().hex[:8]}"}}
            began = time.perf_counter_ns()
            got = app.invoke(0, config, durability="sync")
            ended = time.perf_counter_ns()
            if got != want:
                print(json.dumps({"error": f"{workload}: returned {got!r}, expected {want!r}"}))
                return 3
            if i >= warmup:
                durations.append((ended - began) // 1000)
        out["durations_us"][workload] = durations
    print(json.dumps(out))
    return 0


# ------------------------------------------------------------------ analysis
def quantile(values, q):
    ordered = sorted(values)
    if not ordered:
        return None
    position = q * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def bootstrap_ci(values, rng):
    """95% percentile interval for the median of the block differences."""
    if len(values) < 2:
        return [None, None]
    medians = sorted(statistics.median(rng.choices(values, k=len(values)))
                     for _ in range(BOOTSTRAP_RESAMPLES))
    return [round(quantile(medians, 0.025), 4), round(quantile(medians, 0.975), 4)]


def analyze(block_medians_ms, pooled_us, seed):
    """block_medians_ms[workload][arm] is one median per block, in block order."""
    rng = random.Random(seed + 1)
    report = {}
    for workload in WORKLOADS:
        base = block_medians_ms[workload]["stock"]
        cell = {"arms": {}}
        for arm in ARMS:
            pooled = pooled_us[workload][arm]
            entry = {"runs": len(pooled),
                     "p50_ms": round(quantile(pooled, 0.50) / 1000, 4),
                     "p95_ms": round(quantile(pooled, 0.95) / 1000, 4),
                     "p99_ms": round(quantile(pooled, 0.99) / 1000, 4),
                     "median_of_block_medians_ms": round(statistics.median(block_medians_ms[workload][arm]), 4)}
            if arm != "stock":
                diffs = [a - b for a, b in zip(block_medians_ms[workload][arm], base)]
                ratios = [a / b for a, b in zip(block_medians_ms[workload][arm], base)]
                entry["paired_to_stock"] = {
                    "blocks": len(diffs),
                    "difference_ms_median": round(statistics.median(diffs), 4),
                    "difference_ms_ci95": bootstrap_ci(diffs, rng),
                    "ratio_median": round(statistics.median(ratios), 4),
                    "blocks_slower_than_stock": sum(1 for d in diffs if d > 0)}
            if arm in ("block", "chain"):
                wrap = block_medians_ms[workload]["wrapper_only"]
                diffs = [a - b for a, b in zip(block_medians_ms[workload][arm], wrap)]
                entry["paired_to_wrapper_only"] = {
                    "difference_ms_median": round(statistics.median(diffs), 4),
                    "difference_ms_ci95": bootstrap_ci(diffs, rng),
                    "blocks_slower_than_wrapper_only": sum(1 for d in diffs if d > 0)}
            cell["arms"][arm] = entry
        report[workload] = cell
    per_task = {}
    for arm in ARMS:
        if arm == "stock":
            continue
        d3 = [a - b for a, b in zip(block_medians_ms["seq3"][arm], block_medians_ms["seq3"]["stock"])]
        d10 = [a - b for a, b in zip(block_medians_ms["seq10"][arm], block_medians_ms["seq10"]["stock"])]
        slope = [(x10 - x3) / 7.0 for x3, x10 in zip(d3, d10)]
        per_task[arm] = {"extra_ms_per_task_median": round(statistics.median(slope), 4),
                         "extra_ms_per_task_ci95": bootstrap_ci(slope, rng)}
    report["per_extra_task"] = per_task
    return report


# -------------------------------------------------------------------- parent
def run_child(arm, backend, dsn, warmup, runs, workdir):
    created = None
    if backend == "sqlite":
        target = os.path.join(workdir, f"{arm}-{uuid.uuid4().hex[:8]}.db")
        server = sqlite3.sqlite_version
    else:
        created, target, server = fresh_database(dsn)
    command = [sys.executable, os.path.abspath(__file__), "--child", arm, "--backend", backend,
               "--target", target, "--warmup", str(warmup), "--runs", str(runs)]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=CHILD_TIMEOUT_S,
                              stdin=subprocess.DEVNULL)
        lines = [ln for ln in done.stdout.splitlines() if ln.startswith("{")]
        payload = json.loads(lines[-1]) if lines else {"error": done.stderr[-400:] or "no output"}
        if done.returncode != 0 and "error" not in payload:
            payload = {"error": f"exit {done.returncode}: {done.stderr[-400:]}"}
    except subprocess.TimeoutExpired:
        payload = {"error": f"no exit within {CHILD_TIMEOUT_S} s"}
    finally:
        if created is not None:
            drop_database(dsn, created)
        elif os.path.exists(target):
            os.remove(target)
    return payload, server


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--backend", choices=("sqlite", "postgres"), default="sqlite")
    parser.add_argument("--dsn", default=PG_DSN_DEFAULT)
    parser.add_argument("--blocks", type=int, default=15)
    parser.add_argument("--warmup", type=int, default=20)
    parser.add_argument("--runs", type=int, default=100)
    parser.add_argument("--seed", type=int, default=183)
    parser.add_argument("--label", default="current")
    parser.add_argument("--out", default=None)
    parser.add_argument("--child", default=None)
    parser.add_argument("--target", default=None)
    args = parser.parse_args()

    if args.child:
        sys.exit(child(args.child, args.backend, args.target, args.warmup, args.runs))

    if args.blocks < 2:
        sys.exit("FAIL: at least two blocks are needed for a paired comparison")
    rng = random.Random(args.seed)
    workdir = tempfile.mkdtemp(prefix="rc183-")
    block_medians = {w: {a: [] for a in ARMS} for w in WORKLOADS}
    pooled = {w: {a: [] for a in ARMS} for w in WORKLOADS}
    raw, orders, server, started = [], [], None, time.time()
    slow_runs = {a: [] for a in ARMS}
    load_before = os.getloadavg()
    try:
        for block in range(args.blocks):
            order = list(ARMS)
            rng.shuffle(order)
            orders.append(order)
            for arm in order:
                payload, server = run_child(arm, args.backend, args.dsn, args.warmup, args.runs, workdir)
                if "error" in payload:
                    sys.exit(f"FAIL: block {block + 1}, arm {arm}: {payload['error']}")
                for workload in WORKLOADS:
                    durations = payload["durations_us"][workload]
                    if len(durations) != args.runs:
                        sys.exit(f"FAIL: block {block + 1}, arm {arm}, {workload}: "
                                 f"{len(durations)} runs, expected {args.runs}")
                    block_medians[workload][arm].append(statistics.median(durations) / 1000.0)
                    pooled[workload][arm].extend(durations)
                slow_runs[arm].append(payload["slow_write_run_ms"])
                raw.append({"block": block + 1, "arm": arm, "slow_write_run_ms": payload["slow_write_run_ms"],
                            "durations_us": payload["durations_us"]})
            print(f"block {block + 1}/{args.blocks} done, order {order}", file=sys.stderr, flush=True)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    recorded, digest = installed_loop()
    report = analyze(block_medians, pooled, args.seed)
    result = {
        "probe": "183_p20_wait_cost",
        "utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "backend": args.backend,
        "server_version": server,
        "host": f"{platform.system()} {platform.machine()}",
        "cpus": os.cpu_count(),
        "default_pool_threads": min(32, (os.cpu_count() or 1) + 4),
        "python": platform.python_version(),
        "pins": pins(),
        "loop_matches_wheel_record": recorded,
        "loop_sha256": digest,
        "design": {"arms": list(ARMS), "workloads": list(WORKLOADS), "blocks": args.blocks,
                   "warmup_runs": args.warmup, "measured_runs": args.runs, "seed": args.seed,
                   "orders": orders, "io_sleep_ms": IO_SLEEP_S * 1000,
                   "bootstrap_resamples": BOOTSTRAP_RESAMPLES,
                   "unit_of_analysis": "block; paired difference of per-block medians to stock"},
        "wait_active_check": {"slow_write_ms": SLOW_WRITE_MS, "three_in_a_row_ms": 3 * SLOW_WRITE_MS,
                              "run_ms_min_max": {a: [min(slow_runs[a]), max(slow_runs[a])] for a in ARMS}},
        "load_average_before_after": [list(load_before), list(os.getloadavg())],
        "duration_seconds": round(time.time() - started),
        "report": report,
        "block_medians_ms": {w: {a: [round(v, 4) for v in block_medians[w][a]] for a in ARMS}
                             for w in WORKLOADS},
        "raw": raw,
    }
    suffix = "" if args.backend == "sqlite" else "_postgres"
    out = Path(args.out) if args.out else (Path(__file__).resolve().parent.parent / "results" / "controls"
                                           / f"183_results_{args.label}{suffix}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=1))

    print(f"probe 183, {args.backend} ({server}), langgraph {result['pins']['langgraph']}, "
          f"{args.blocks} blocks x {args.runs} runs per arm and workload")
    for workload in WORKLOADS:
        arms = report[workload]["arms"]
        print(f"  {workload:6s} stock p50 {arms['stock']['p50_ms']:.3f} ms, p99 {arms['stock']['p99_ms']:.3f} ms")
        for arm in ARMS[1:]:
            paired = arms[arm]["paired_to_stock"]
            low, high = paired["difference_ms_ci95"]
            print(f"         {arm:12s} {paired['difference_ms_median']:+.3f} ms "
                  f"[{low:+.3f}, {high:+.3f}]  x{paired['ratio_median']:.3f}  "
                  f"slower in {paired['blocks_slower_than_stock']}/{paired['blocks']} blocks  "
                  f"p99 {arms[arm]['p99_ms']:.3f} ms")
    check = result["wait_active_check"]["run_ms_min_max"]
    print("  wait-active check, ms for three %d ms result writes: " % SLOW_WRITE_MS
          + ", ".join(f"{a} {check[a][0]:.0f}-{check[a][1]:.0f}" for a in ARMS))
    for arm in ARMS[1:]:
        cell = report["per_extra_task"][arm]
        low, high = cell["extra_ms_per_task_ci95"]
        print(f"  per extra task, {arm:12s} {cell['extra_ms_per_task_median']:+.3f} ms [{low:+.3f}, {high:+.3f}]")
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
