#!/usr/bin/env python3
"""Probe 185 (P21): the hand-over wait with a write pool of its own.

Probes 182 and 183 measured two ways to make a task's result durable before
its successor starts under durability="sync": a blocking wait in put_writes
and a chained future.  On 30 December 2026 a third form was posted on
LangGraph issue 9964 (comment 8231667066, by vasilisnasopoulos): the chained
future, with the result writes submitted to a thread pool of their own.  Its
author reported that the chained form alone hangs more often than stock when
tasks call sub-tasks at the edge of the pool, that the own pool removes this,
and that PostgreSQL and the async path were not covered.

This probe runs that patch, unchanged, next to the three earlier arms.

  stock    the installed build.
  block    the blocking wait of probe 182, installed at run time.
  chain    the chained wait of probe 182, installed at run time.
  ownpool  the posted patch (probes/patches/lg9964_own_write_pool.diff),
           applied with git apply to a copy of the installed langgraph/pregel
           package in a temporary directory.  Processes of this arm get that
           copy first on PYTHONPATH.  Nothing in the environment is changed.
           Every process checks which build it imported and stops if it is
           not the one its arm names.

Parts A to D are the code of probe 182, loaded from its file, with the fourth
arm added.  Part E is the code of probe 183, loaded from its file.

  A  order      three tasks in sequence, no crash: did the successor start
                before the previous result was durable.
  B  kill       SIGKILL at the first line of the third task, then resume:
                which completed tasks ran again.
  C  pay        a fresh key in one task, a payment under it in the next,
                kill after the payment, resume: one key or two.
  D  pool       many tasks at once: finished, or no exit within the limit.
  N  nested     P parents started at once, each calling one sub-task, with
                max_concurrency=4.  This is the case in which the chained
                form was reported to hang.  A run that has not returned after
                NESTED_TIMEOUT_S seconds dumps its threads and exits.
  E  cost       probe 183's randomized blocks with ownpool as a sixth arm.
                Next to the bootstrap interval the receipt holds an interval
                from order statistics of the block differences, which does
                not depend on a random seed.

Predictions, written on 31 December 2026 before the first run on the author's host:
  P8   ownpool: no successor starts before the previous result is durable,
       and no completed task runs again, on both backends, with and without
       the 50 ms write delay.  Never two keys in Part C.
  P9   ownpool finishes every flat case of Part D.  block does not.
  P10  nested, 3 parents: chain finishes less often than stock.  ownpool
       finishes as often as stock.
  P11  cost: ownpool costs at least what chain costs per extra task on
       PostgreSQL.
The receipt reports each outcome whether or not it matches.

Usage
  python probes/185_p21_own_write_pool.py                       # SQLite
  python probes/185_p21_own_write_pool.py --backend postgres    # PostgreSQL
  --parts takes any of the letters A B C D N E (default ABCDNE).
Receipt: results/controls/185_results_<label>[_postgres].json
"""
import argparse
import faulthandler
import hashlib
import importlib.util
import json
import math
import os
import platform
import random
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
THIS = str(Path(__file__).resolve())
PATCH = HERE / "patches" / "lg9964_own_write_pool.diff"
PATCH_SOURCE = "https://github.com/langchain-ai/langgraph/issues/9964#issuecomment-8231667066"
PATCHED_FILES = ("_executor.py", "_loop.py", "_runner.py")
PATCH_MARKER = "_chain_after_sync_write"
ENV_TREE = "RC185_PATCHED_TREE"
VARIANTS = ("stock", "block", "chain", "ownpool")
POOL_CASES = (("max_concurrency=2, 16 tasks", 16, "2"), ("max_concurrency=4, 16 tasks", 16, "4"),
              ("default pool, 64 tasks", 64, "default"))
NESTED_CASES = ((2, 4), (3, 4))
NESTED_TIMEOUT_S = 10
HUNG_TEXT = "Timeout (0:00:"
COST_ARMS = ("stock", "stock_again", "wrapper_only", "block", "chain", "ownpool")


def load(name, filename):
    path = HERE / filename
    if not path.is_file():
        sys.exit(f"FAIL: {path} not found; this probe runs the code of that file")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


m182 = load("rc182", "182_p19_start_rule_enforced.py")
m183 = load("rc183", "183_p20_wait_cost.py")


def sha256_of(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# ----------------------------------------------------------- the fourth arm
def imported_build():
    """(is the imported pregel runner the patched one, the file it came from)."""
    from langgraph.pregel import _runner
    return hasattr(_runner, PATCH_MARKER), os.path.realpath(_runner.__file__)


def require_build(variant):
    """Stops a process that imported the wrong build for its arm."""
    patched, origin = imported_build()
    tree = os.environ.get(ENV_TREE, "")
    if variant == "ownpool":
        if not patched:
            sys.exit(f"FAIL: arm ownpool imported the unpatched build ({origin})")
        if not tree or not origin.startswith(os.path.realpath(tree) + os.sep):
            sys.exit(f"FAIL: arm ownpool imported a patched build from outside this run ({origin})")
    elif patched:
        sys.exit(f"FAIL: arm {variant} imported the patched build ({origin})")


def with_build_check(install):
    def install_wait(variant):
        require_build(variant)
        if variant != "ownpool":
            install(variant)
    return install_wait


m182.install_wait = with_build_check(m182.install_wait)
m182.VARIANTS = VARIANTS
m182.POOL_CASES = POOL_CASES


def child_env(patched):
    env = dict(os.environ)
    tree = env.get(ENV_TREE, "")
    rest = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p and p != tree]
    path = ([tree] if patched else []) + rest
    if path:
        env["PYTHONPATH"] = os.pathsep.join(path)
    else:
        env.pop("PYTHONPATH", None)
    return env


def spawn(*args, timeout=m182.CHILD_TIMEOUT_S):
    """Probe 182's spawn, started from this file, on the build the arm names."""
    args = [str(a) for a in args]
    command = [sys.executable, THIS, *args]
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL, env=child_env("ownpool" in args))
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, m182.TIMED_OUT, "", f"no exit within {timeout} s")


m182.spawn = spawn


def make_patched_tree(work):
    """A copy of the installed langgraph/pregel with the posted patch applied. Returns (tree, facts)."""
    import langgraph.pregel
    if not PATCH.is_file():
        sys.exit(f"FAIL: {PATCH} not found")
    source = Path(langgraph.pregel.__file__).resolve().parent
    if (source / "_runner.py").read_text().count(PATCH_MARKER):
        sys.exit(f"FAIL: the installed build at {source} already holds the patch; there is no stock arm")
    recorded, _ = m182.installed_loop()
    tree = Path(work) / "patched"
    shutil.copytree(source, tree / "langgraph" / "pregel", ignore=shutil.ignore_patterns("__pycache__"))
    before = {name: sha256_of(source / name) for name in PATCHED_FILES}
    done = subprocess.run(["git", "apply", "-p3", str(PATCH)], cwd=tree, capture_output=True, text=True)
    if done.returncode != 0:
        sys.exit("FAIL: the patch does not apply to the installed langgraph "
                 f"({m182.pins().get('langgraph')}): {done.stderr.strip()[-400:]}")
    after = {name: sha256_of(tree / "langgraph" / "pregel" / name) for name in PATCHED_FILES}
    unchanged = [name for name in PATCHED_FILES if before[name] == after[name]]
    if unchanged:
        sys.exit(f"FAIL: git apply left {unchanged} unchanged")
    lines = PATCH.read_text().splitlines()
    return str(tree), {
        "source": PATCH_SOURCE,
        "file": str(PATCH.relative_to(HERE.parent)) if HERE.parent in PATCH.parents else str(PATCH),
        "file_sha256": sha256_of(PATCH),
        "lines_added": sum(1 for ln in lines if ln.startswith("+") and not ln.startswith("+++")),
        "lines_removed": sum(1 for ln in lines if ln.startswith("-") and not ln.startswith("---")),
        "installed_loop_matches_wheel_record": recorded,
        "sha256_before": before,
        "sha256_after": after,
    }


# ----------------------------------------------------------- Part N: nested
def nested_child(backend, target, variant, parents, max_concurrency):
    m182.install_wait(variant)
    from langgraph.func import entrypoint, task
    saver = m182.make_saver(backend, m182.open_store(backend, target), "stock")

    @task
    def leaf(i: int) -> int:
        return i

    @task
    def parent(i: int) -> int:
        return leaf(i).result() + 100

    @entrypoint(checkpointer=saver)
    def app(n: int) -> int:
        futures = [parent(i) for i in range(n)]
        return sum(f.result() for f in futures)

    config = m182.thread_config(uuid.uuid4().hex)
    config["max_concurrency"] = int(max_concurrency)
    faulthandler.dump_traceback_later(NESTED_TIMEOUT_S, exit=True, file=sys.stderr)
    out = app.invoke(int(parents), config, durability="sync")
    faulthandler.cancel_dump_traceback_later()
    print(json.dumps({"sum": out}))


def thread_summary(dump):
    """From a faulthandler dump: for each thread, the innermost frame that is not a wait primitive."""
    frames, current = [], None
    for line in dump.splitlines():
        if line.startswith(("Thread ", "Current thread ")):
            current = []
            frames.append(current)
        elif current is not None and line.strip().startswith("File "):
            current.append(line.strip())
    tops = Counter()
    for stack in frames:
        named = [f for f in stack if "threading.py" not in f and "concurrent/futures/" not in f]
        top = (named or stack or ['File "?", line 0 in ?'])[0]
        tops[top.rsplit(" in ", 1)[-1] + " (" + os.path.basename(top.split('"')[1]) + ")"] += 1
    return {"threads": len(frames), "innermost_frames": dict(tops)}


def exp_nested(reps, block_reps, backend, dsn):
    out = {}
    for variant in VARIANTS:
        for parents, max_concurrency in NESTED_CASES:
            n = block_reps if variant == "block" else reps
            results, first_hang = Counter(), None
            for _ in range(n):
                work = tempfile.mkdtemp(prefix="rc185n_")
                try:
                    target = dsn if backend == "postgres" else os.path.join(work, "ckpt.sqlite")
                    done = spawn("--nested-child", backend, target, variant, parents, max_concurrency,
                                 timeout=NESTED_TIMEOUT_S + 20)
                finally:
                    shutil.rmtree(work, ignore_errors=True)
                expected = json.dumps({"sum": sum(i + 100 for i in range(parents))})
                if done.returncode == 0 and done.stdout.strip().splitlines()[-1:] == [expected]:
                    results["finished"] += 1
                elif HUNG_TEXT in done.stderr or done.returncode == m182.TIMED_OUT:
                    results["no_return"] += 1
                    if first_hang is None:
                        first_hang = thread_summary(done.stderr)
                else:
                    results["failed"] += 1
                    results.setdefault("first_failure", done.stderr.strip()[-300:])
            name = f"{variant}/{parents} parents + sub-tasks, max_concurrency={max_concurrency}"
            cell = {"runs": n, "finished": results["finished"], "no_return": results["no_return"],
                    "failed": results["failed"]}
            if first_hang is not None:
                cell["threads_at_first_hang"] = first_hang
            if "first_failure" in results:
                cell["first_failure"] = results["first_failure"]
            out[name] = cell
            print(f"  nest  {variant:7s} {parents} parents, max_concurrency={max_concurrency}:  "
                  f"finished {cell['finished']}/{n}, no return within {NESTED_TIMEOUT_S} s {cell['no_return']}/{n}, "
                  f"failed {cell['failed']}/{n}", flush=True)
    return out


# ------------------------------------------------------------- Part E: cost
m183.ARMS = COST_ARMS
m183.VARIANT_OF = {**m183.VARIANT_OF, "ownpool": "stock"}   # no run-time patch: the build is the arm
m183.WAITS = {**m183.WAITS, "ownpool": True}


def cost_child(arm, backend, target, warmup, runs):
    require_build("ownpool" if arm == "ownpool" else "stock")
    return m183.child(arm, backend, target, int(warmup), int(runs))


def cost_run(arm, backend, dsn, warmup, runs, workdir):
    created = None
    if backend == "sqlite":
        target, server = os.path.join(workdir, f"{arm}-{uuid.uuid4().hex[:8]}.db"), sqlite3.sqlite_version
    else:
        created, target, server = m183.fresh_database(dsn)
    try:
        done = spawn("--cost-child", arm, backend, target, warmup, runs, timeout=m183.CHILD_TIMEOUT_S)
        lines = [ln for ln in done.stdout.splitlines() if ln.startswith("{")]
        payload = json.loads(lines[-1]) if lines else {"error": done.stderr[-400:] or "no output"}
        if done.returncode != 0 and "error" not in payload:
            payload = {"error": f"exit {done.returncode}: {done.stderr[-400:]}"}
    finally:
        if created is not None:
            m183.drop_database(dsn, created)
        elif os.path.exists(target):
            os.remove(target)
    return payload, server


def order_interval(values, level=0.95):
    """Interval for the median from order statistics (sign test). No resampling, no seed.
    Returns (low, high, coverage) or (None, None, None) when the sample is too small."""
    n, ordered = len(values), sorted(values)
    cdf, k = 0.0, 0
    for j in range(n // 2 + 1):
        step = math.comb(n, j) / 2 ** n
        if 2 * (cdf + step) > 1 - level:
            break
        cdf, k = cdf + step, j + 1
    if k == 0:
        return None, None, None
    return round(ordered[k - 1], 4), round(ordered[n - k], 4), round(1 - 2 * cdf, 4)


def exp_cost(blocks, warmup, runs, seed, backend, dsn):
    rng = random.Random(seed)
    workdir = tempfile.mkdtemp(prefix="rc185e_")
    medians = {w: {a: [] for a in COST_ARMS} for w in m183.WORKLOADS}
    pooled = {w: {a: [] for a in COST_ARMS} for w in m183.WORKLOADS}
    slow, raw, orders, server = {a: [] for a in COST_ARMS}, [], [], None
    load_before = os.getloadavg()
    try:
        for block in range(blocks):
            order = list(COST_ARMS)
            rng.shuffle(order)
            orders.append(order)
            for arm in order:
                payload, server = cost_run(arm, backend, dsn, warmup, runs, workdir)
                if "error" in payload:
                    sys.exit(f"FAIL: cost, block {block + 1}, arm {arm}: {payload['error']}")
                for workload in m183.WORKLOADS:
                    durations = payload["durations_us"][workload]
                    if len(durations) != runs:
                        sys.exit(f"FAIL: cost, block {block + 1}, arm {arm}, {workload}: "
                                 f"{len(durations)} runs, expected {runs}")
                    medians[workload][arm].append(statistics.median(durations) / 1000.0)
                    pooled[workload][arm].extend(durations)
                slow[arm].append(payload["slow_write_run_ms"])
                raw.append({"block": block + 1, "arm": arm, "slow_write_run_ms": payload["slow_write_run_ms"],
                            "durations_us": payload["durations_us"]})
            print(f"  cost  block {block + 1}/{blocks} done", flush=True)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    report = m183.analyze(medians, pooled, seed)
    for workload in m183.WORKLOADS:
        for arm in COST_ARMS[1:]:
            diffs = [a - b for a, b in zip(medians[workload][arm], medians[workload]["stock"])]
            low, high, coverage = order_interval(diffs)
            report[workload]["arms"][arm]["paired_to_stock"]["difference_ms_order_interval"] = [low, high]
            report[workload]["arms"][arm]["paired_to_stock"]["order_interval_coverage"] = coverage
    for arm in COST_ARMS[1:]:
        d3 = [a - b for a, b in zip(medians["seq3"][arm], medians["seq3"]["stock"])]
        d10 = [a - b for a, b in zip(medians["seq10"][arm], medians["seq10"]["stock"])]
        low, high, coverage = order_interval([(x10 - x3) / 7.0 for x3, x10 in zip(d3, d10)])
        report["per_extra_task"][arm]["extra_ms_per_task_order_interval"] = [low, high]
        report["per_extra_task"][arm]["order_interval_coverage"] = coverage
    for workload in m183.WORKLOADS:
        arms = report[workload]["arms"]
        print(f"  cost  {workload:6s} stock p50 {arms['stock']['p50_ms']:.3f} ms")
        for arm in COST_ARMS[1:]:
            paired = arms[arm]["paired_to_stock"]
            low, high = paired["difference_ms_order_interval"]
            interval = "[n/a]" if low is None else f"[{low:+.3f}, {high:+.3f}]"
            print(f"          {arm:12s} {paired['difference_ms_median']:+.3f} ms {interval}  "
                  f"x{paired['ratio_median']:.3f}  slower in "
                  f"{paired['blocks_slower_than_stock']}/{paired['blocks']} blocks")
    for arm in COST_ARMS[1:]:
        cell = report["per_extra_task"][arm]
        low, high = cell["extra_ms_per_task_order_interval"]
        interval = "[n/a]" if low is None else f"[{low:+.3f}, {high:+.3f}]"
        print(f"  cost  per extra task, {arm:12s} {cell['extra_ms_per_task_median']:+.3f} ms {interval}")
    print("  cost  wait-active check, ms for three %d ms result writes: " % m183.SLOW_WRITE_MS
          + ", ".join(f"{a} {min(slow[a]):.0f}-{max(slow[a]):.0f}" for a in COST_ARMS), flush=True)
    return {
        "server_version": server,
        "design": {"arms": list(COST_ARMS), "workloads": list(m183.WORKLOADS), "blocks": blocks,
                   "warmup_runs": warmup, "measured_runs": runs, "seed": seed, "orders": orders,
                   "unit_of_analysis": "block; paired difference of per-block medians to stock",
                   "intervals": "difference_ms_ci95 is probe 183's bootstrap over blocks; "
                                "difference_ms_order_interval is from order statistics, no seed"},
        "wait_active_check": {"slow_write_ms": m183.SLOW_WRITE_MS,
                              "run_ms_min_max": {a: [min(slow[a]), max(slow[a])] for a in COST_ARMS}},
        "load_average_before_after": [list(load_before), list(os.getloadavg())],
        "report": report,
        "block_medians_ms": {w: {a: [round(v, 4) for v in medians[w][a]] for a in COST_ARMS}
                             for w in m183.WORKLOADS},
        "raw": raw,
    }


# -------------------------------------------------------------------- parent
def main():
    children = {"--order-child": (m182.order_child, 4), "--kill-child": (m182.kill_child, 7),
                "--pay-child": (m182.pay_child, 9), "--pool-child": (m182.pool_child, 5),
                "--nested-child": (nested_child, 5), "--cost-child": (cost_child, 5)}
    if len(sys.argv) > 1 and sys.argv[1] in children:
        run, arity = children[sys.argv[1]]
        return run(*sys.argv[2:2 + arity])
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--label", default="current")
    ap.add_argument("--backend", choices=("sqlite", "postgres"), default="sqlite")
    ap.add_argument("--pg-dsn", default=m182.PG_DSN_DEFAULT,
                    help="postgres only; default is PROBE_PG_DSN or the repository's local default")
    ap.add_argument("--parts", default="ABCDNE", help="any of the letters A B C D N E")
    ap.add_argument("--order-runs", type=int, default=300)
    ap.add_argument("--reps", type=int, default=100, help="kill cycles per natural cell of Part B")
    ap.add_argument("--pay-reps", type=int, default=50)
    ap.add_argument("--forced-reps", type=int, default=20, help="kill cycles per delayed-write cell")
    ap.add_argument("--pool-reps", type=int, default=3)
    ap.add_argument("--nested-reps", type=int, default=40)
    ap.add_argument("--nested-block-reps", type=int, default=5,
                    help="nested runs of the blocking wait, which is not expected to return")
    ap.add_argument("--blocks", type=int, default=15)
    ap.add_argument("--warmup", type=int, default=20)
    ap.add_argument("--runs", type=int, default=100)
    ap.add_argument("--seed", type=int, default=185)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    unknown = set(args.parts) - set("ABCDNE")
    if unknown or not args.parts:
        sys.exit(f"FAIL: --parts takes letters from ABCDNE, got {args.parts!r}")
    if "E" in args.parts and args.blocks < 2:
        sys.exit("FAIL: at least two blocks are needed for a paired comparison")

    started = time.time()
    work = tempfile.mkdtemp(prefix="rc185_")
    dsn, database, pg_server, pg_host = "-", None, None, None
    raw = {}
    try:
        tree, patch_facts = make_patched_tree(work)
        os.environ[ENV_TREE] = tree
        probe = subprocess.run(
            [sys.executable, "-c",
             "from langgraph.pregel import _runner; print(hasattr(_runner, %r))" % PATCH_MARKER],
            capture_output=True, text=True, env=child_env(True), cwd=work)
        if probe.stdout.strip() != "True":
            sys.exit("FAIL: a process started with the patched copy first on PYTHONPATH did not import it: "
                     + (probe.stderr.strip()[-300:] or probe.stdout.strip()))
        if args.backend == "postgres":
            database, dsn, pg_server, pg_host = m182.fresh_database(args.pg_dsn)
            setup = m182.open_store("postgres", dsn)
            m182.make_saver("postgres", setup, "stock").setup()
            setup.close()
        print(f"probe 185, label {args.label}, backend {args.backend}, parts {args.parts}: {m182.pins()}")
        print(f"  patch {patch_facts['file']} (+{patch_facts['lines_added']} / -{patch_facts['lines_removed']}), "
              f"sha256 {patch_facts['file_sha256'][:16]}", flush=True)
        if "A" in args.parts:
            raw["order"] = m182.exp_order(args.order_runs, args.backend, dsn)
        if "B" in args.parts:
            raw["kill"] = m182.exp_kill(args.reps, args.forced_reps, args.backend, dsn)
        if "C" in args.parts:
            raw["pay"] = m182.exp_pay(args.pay_reps, args.forced_reps, args.backend, dsn)
        if "D" in args.parts:
            raw["pool"] = m182.exp_pool(args.pool_reps, args.backend, dsn)
        if "N" in args.parts:
            raw["nested"] = exp_nested(args.nested_reps, args.nested_block_reps, args.backend, dsn)
        if "E" in args.parts:
            raw["cost"] = exp_cost(args.blocks, args.warmup, args.runs, args.seed, args.backend,
                                   args.pg_dsn if args.backend == "postgres" else "-")
    finally:
        if database is not None:
            m182.drop_database(args.pg_dsn, database)
        shutil.rmtree(work, ignore_errors=True)

    recorded, loop_sha = m182.installed_loop()
    receipt = {
        "probe": "185_p21_own_write_pool",
        "label": args.label,
        "parts": args.parts,
        "backend": args.backend,
        "postgres_server_version": pg_server,
        "postgres_host": pg_host,
        "sqlite_version": sqlite3.sqlite_version,
        "variants": list(VARIANTS),
        "patch": patch_facts,
        "code_reused": {"probes/182_p19_start_rule_enforced.py": sha256_of(HERE / "182_p19_start_rule_enforced.py"),
                        "probes/183_p20_wait_cost.py": sha256_of(HERE / "183_p20_wait_cost.py")},
        "margins_us": list(m182.MARGINS_US),
        "pool_timeout_seconds": m182.POOL_TIMEOUT_S,
        "nested_timeout_seconds": NESTED_TIMEOUT_S,
        "default_pool_threads": min(32, (os.cpu_count() or 1) + 4),
        "utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "cpus": os.cpu_count(),
        "pins": m182.pins(),
        "loop_matches_wheel_record": recorded,
        "loop_sha256": loop_sha,
        "reps": {"order_runs": args.order_runs, "kill": args.reps, "pay": args.pay_reps,
                 "forced": args.forced_reps, "pool": args.pool_reps, "nested": args.nested_reps,
                 "nested_block": args.nested_block_reps},
        "slow_write_ms": m182.SLOW_WRITE_MS,
        "seconds": int(time.time() - started),
        "raw": raw,
    }
    suffix = "" if args.backend == "sqlite" else "_postgres"
    out = Path(args.out) if args.out else (HERE.parent / "results" / "controls"
                                           / f"185_results_{args.label}{suffix}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(receipt, indent=1) + "\n")
    print(f"receipt: {out}")
    dead = [f"order/{v}" for v, cell in raw.get("order", {}).items() if cell.get("returncode") != 0]
    for part in ("kill", "pay"):
        dead += [f"{part}/{name}" for name, cell in raw.get(part, {}).items()
                 if cell.get("cycles") and cell.get("unusable_cycles") == cell.get("cycles")]
    if dead:
        print("FAIL: these cells produced no usable run: " + ", ".join(dead), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
