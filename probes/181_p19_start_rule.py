#!/usr/bin/env python3
"""Probe 181 (campaign p19): the start rule of the window model, measured on LangGraph.

formal/tla/ResumeContractWindow.tla states a start rule, DurableBeforeSuccessor:
a task starts only after the completion record of every earlier task is durable.
Its consequence is SingleLoss: no crash loses the completion of two tasks. The
model also assumes that records become durable in task order.

This probe measures all three on three tasks s1, s2, s3 that run in sequence,
in the functional API (three tasks of one entrypoint) and in the graph API
(three nodes), under sync and async durability, on SqliteSaver or PostgresSaver.

Part A, order (no crash). A saver subclass timestamps every write. For each
predecessor i in {1, 2} one run yields
    width_i = durable(i) - effect(i)        how long the completed task is unrecorded
    lag_i   = start(i+1) - durable(i)       negative: the successor started first
durable(i) is read when the commit of the result returns: on SQLite inside
Connection.commit, on Postgres when the autocommitted statement returns. The
receipt gives every lag in microseconds and counts the runs in which the
successor started earlier than that by more than 0, 50, 100 and 500
microseconds, so the count does not rest on the last microseconds of clock
slack. A stricter flag says whether the successor started before the write
had even begun.

Part B, kill. A child process is killed with SIGKILL at the first line of s3,
when s1 and s2 have both returned. The parent reads which results are durable,
then a fresh process resumes with the documented call invoke(None, config).
The ledger says which completed tasks ran again: none, s2, s1, or both.

Predictions, written on 28 December 2026 before the first run:
  P1  graph API, sync: no negative lag, and no completed task runs again.
  P2  functional API, sync and async: negative lags occur, and s2 runs again
      in some cycles.
  P3  functional API with the result write delayed by 50 ms: s1 and s2 both
      run again after one kill.
  P4  a cycle in which s2's result is durable and s1's is not would contradict
      the model's assumption that records become durable in task order.
The receipt reports each outcome whether or not it matches.

Harness 2 (29 December 2026). Harness 1 read the clock when put_writes
returned and reported one count at margin zero. On a 16-core host the median
lag was 18 to 41 microseconds, inside the slack of that reading. Harness 2
reads the clock at the commit, reports margins and raw lags, and adds the
Postgres backend. On Postgres the parent waits 0.2 s after the kill before it
reads the durable state, so a statement the server was still executing has
settled; the resume sees the same state. The fresh database is created from
template0, so a server whose template1 carries a stale collation version
(seen on 29 December 2026 after a glibc upgrade) can still be used.

Usage:
  python probes/181_p19_start_rule.py --label pinned
  python probes/181_p19_start_rule.py --label current_postgres --backend postgres
Receipt: results/controls/181_results_<label>.json
"""
import argparse
import base64
import hashlib
import json
import os
import platform
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path
from typing import TypedDict

HARNESS = 2
MARGINS_US = (0, 50, 100, 500)
SETTLE_S = 0.2
PG_DSN_DEFAULT = os.environ.get("PROBE_PG_DSN", "postgresql://postgres:pg@localhost:5432/postgres")
_tls = threading.local()
CHILD_TIMEOUT_S = 180
TIMED_OUT = 124
SLOW_WRITE_MS = 50
MARK = {1: "RCMARK-ONE", 2: "RCMARK-TWO", 3: "RCMARK-THREE"}
APIS = ("functional", "graph")
DURABILITIES = ("sync", "async")
FORCED_CELLS = (("functional", "sync"), ("graph", "sync"))


def spawn(*args):
    command = [sys.executable, os.path.abspath(__file__), *[str(a) for a in args]]
    try:
        return subprocess.run(command, capture_output=True, text=True,
                              timeout=CHILD_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, TIMED_OUT, "", f"no exit within {CHILD_TIMEOUT_S} s")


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


# --------------------------------------------------------------- effect ledger
def fire(ledger, name):
    con = sqlite3.connect(ledger, timeout=30)
    con.execute("CREATE TABLE IF NOT EXISTS effects (name TEXT)")
    con.execute("INSERT INTO effects (name) VALUES (?)", (name,))
    con.commit()
    con.close()


def fired(ledger, name):
    con = sqlite3.connect(ledger, timeout=30)
    con.execute("CREATE TABLE IF NOT EXISTS effects (name TEXT)")
    n = con.execute("SELECT COUNT(*) FROM effects WHERE name=?", (name,)).fetchone()[0]
    con.close()
    return n


def thread_config(thread_id):
    return {"configurable": {"thread_id": thread_id}}


class StampedConnection(sqlite3.Connection):
    """Reads the clock when a commit returns, in the thread that issued it."""

    def commit(self):
        super().commit()
        _tls.committed = time.perf_counter_ns()


def open_store(backend, target):
    """target is a database file for sqlite and a DSN for postgres."""
    if backend == "sqlite":
        return sqlite3.connect(target, check_same_thread=False, factory=StampedConnection)
    from psycopg import Connection
    from psycopg.rows import dict_row
    return Connection.connect(target, autocommit=True, prepare_threshold=0, row_factory=dict_row)


def fresh_database(dsn):
    """A new, empty database on the server, so the run does not meet tables another saver version made."""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    name = "rc181_" + uuid.uuid4().hex[:12]
    with psycopg.connect(dsn, autocommit=True) as admin:
        server = admin.execute("SHOW server_version").fetchone()[0]
        # template0, not the default template1: the server refuses to copy a template whose
        # collation version differs from the operating system's, and template0 carries none.
        admin.execute(f'CREATE DATABASE "{name}" TEMPLATE template0')
    parts = conninfo_to_dict(dsn)
    return name, make_conninfo(**{**parts, "dbname": name}), server, parts.get("host")


def drop_database(dsn, name):
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def result_is_durable(backend, target, thread_id, i):
    """True when the result of task i is in a durable row of the checkpointer, read on a second connection."""
    if backend == "sqlite":
        needle = sqlite3.Binary(MARK[i].encode())
        con = sqlite3.connect(target, timeout=30)
        try:
            found = 0
            for table, column in (("writes", "value"), ("checkpoints", "checkpoint")):
                try:
                    found += con.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE instr({column}, ?) > 0", (needle,)).fetchone()[0]
                except sqlite3.OperationalError:
                    pass
            return found > 0
        finally:
            con.close()
    import psycopg
    with psycopg.connect(target, autocommit=True) as con:
        found = 0
        for table in ("checkpoint_writes", "checkpoint_blobs"):
            found += con.execute(
                f"SELECT COUNT(*) FROM {table} WHERE thread_id = %s AND position(%s::bytea in blob) > 0",
                (thread_id, MARK[i].encode())).fetchone()[0]
        found += con.execute(
            "SELECT COUNT(*) FROM checkpoints WHERE thread_id = %s AND checkpoint::text LIKE %s",
            (thread_id, f"%{MARK[i]}%")).fetchone()[0]
        return found > 0


# ------------------------------------------------------------------- the flow
def build(saver, api, ledger, at_start, after_effect):
    """Three tasks in sequence. Each fires one ledger row and returns its marker."""
    from langgraph.func import entrypoint, task
    from langgraph.graph import END, START, StateGraph

    def body(i):
        at_start(i)
        fire(ledger, f"s{i}")
        after_effect(i)
        return MARK[i]

    if api == "functional":
        @task
        def s1(x: str) -> str:
            return body(1)

        @task
        def s2(x: str) -> str:
            return body(2)

        @task
        def s3(x: str) -> str:
            return body(3)

        @entrypoint(checkpointer=saver)
        def app(x: str) -> str:
            return s3(s2(s1(x).result()).result()).result()

        return app, "go"

    class GS(TypedDict, total=False):
        v1: str
        v2: str
        v3: str

    def n1(state: GS):
        return {"v1": body(1)}

    def n2(state: GS):
        return {"v2": body(2)}

    def n3(state: GS):
        return {"v3": body(3)}

    app = (StateGraph(GS).add_node("s1", n1).add_node("s2", n2).add_node("s3", n3)
           .add_edge(START, "s1").add_edge("s1", "s2").add_edge("s2", "s3").add_edge("s3", END)
           .compile(checkpointer=saver))
    return app, {}


def make_saver(backend, connection, storage, log=None):
    if backend == "sqlite":
        from langgraph.checkpoint.sqlite import SqliteSaver as Base
    else:
        from langgraph.checkpoint.postgres import PostgresSaver as Base

    class ProbeSaver(Base):
        """Timestamps every write (Part A) or delays the result write (forced cells of Part B)."""

        def put_writes(self, config, writes, *args, **kwargs):
            if storage == "slow_task_writes":
                time.sleep(SLOW_WRITE_MS / 1000.0)
            _tls.committed = None
            began = time.perf_counter_ns()
            out = super().put_writes(config, writes, *args, **kwargs)
            self._note(writes, began, time.perf_counter_ns())
            return out

        def put(self, config, checkpoint, *args, **kwargs):
            _tls.committed = None
            began = time.perf_counter_ns()
            out = super().put(config, checkpoint, *args, **kwargs)
            self._note(checkpoint.get("channel_values"), began, time.perf_counter_ns())
            return out

        def _note(self, written, began, returned):
            """Both clocks are read before the written value is searched, so the search costs no measured time."""
            if log is None:
                return
            committed = getattr(_tls, "committed", None)
            text = repr(written)
            for i, marker in MARK.items():
                if marker in text:
                    log.append((i, began, returned if committed is None else committed, committed is not None))

    return ProbeSaver(connection)


# ------------------------------------------------------------ Part A: order
def order_child(api, durability, runs, backend, dsn):
    """One process, `runs` complete executions, each on a fresh thread and, on sqlite, a fresh database."""
    rows = []
    work = tempfile.mkdtemp(prefix="rc181o_")
    shared = open_store(backend, dsn) if backend == "postgres" else None
    try:
        for r in range(int(runs)):
            db, ledger = os.path.join(work, f"c{r}.sqlite"), os.path.join(work, f"l{r}.sqlite")
            log, stamp = [], {}
            connection = shared if shared is not None else open_store(backend, db)
            saver = make_saver(backend, connection, "stock", log)
            app, first_input = build(
                saver, api, ledger,
                lambda i: stamp.__setitem__(("start", i), time.perf_counter_ns()),
                lambda i: stamp.__setitem__(("effect", i), time.perf_counter_ns()))
            app.invoke(first_input, thread_config(uuid.uuid4().hex), durability=durability)
            if shared is None:
                connection.close()
            for i in (1, 2):
                mine = [entry for entry in log if entry[0] == i]
                first = min(mine, key=lambda entry: entry[2]) if mine else None
                rows.append({
                    "i": i,
                    "effect": stamp[("effect", i)],
                    "next_start": stamp[("start", i + 1)],
                    "write_began": min(entry[1] for entry in mine) if mine else None,
                    "durable": first[2] if first else None,
                    "at_commit": first[3] if first else None,
                })
            for path in (db, ledger):
                for suffix in ("", "-wal", "-shm"):
                    try:
                        os.remove(path + suffix)
                    except FileNotFoundError:
                        pass
    finally:
        if shared is not None:
            shared.close()
        shutil.rmtree(work, ignore_errors=True)
    print(json.dumps(rows))


def quantile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 3)


def exp_order(runs, backend, dsn):
    out = {}
    for api in APIS:
        for durability in DURABILITIES:
            done = spawn("--order-child", api, durability, runs, backend, dsn)
            cell = {"returncode": done.returncode, "runs": runs}
            if done.returncode != 0:
                cell["stderr_tail"] = done.stderr.strip()[-300:]
                out[f"{api}/{durability}"] = cell
                print(f"  order {api:10s} {durability:5s}  FAILED: {cell['stderr_tail'][-160:]}", flush=True)
                continue
            rows = json.loads(done.stdout.strip().splitlines()[-1])
            for i in (1, 2):
                mine = [r for r in rows if r["i"] == i]
                recorded = [r for r in mine if r["durable"] is not None]
                widths = [(r["durable"] - r["effect"]) / 1e6 for r in recorded]
                lags_us = [int(round((r["next_start"] - r["durable"]) / 1e3)) for r in recorded]
                cell[f"after_s{i}"] = {
                    "n": len(mine),
                    "no_write_before_return": len(mine) - len(recorded),
                    "clock_read_at_commit": sum(1 for r in recorded if r["at_commit"]),
                    "successor_started_before_durable_by_more_than_us":
                        {str(m): sum(1 for lag in lags_us if lag < -m) for m in MARGINS_US},
                    "successor_started_before_write_began":
                        sum(1 for r in recorded if r["next_start"] < r["write_began"]),
                    "width_ms": {"p50": quantile(widths, 0.50), "p95": quantile(widths, 0.95),
                                 "max": quantile(widths, 1.0)},
                    "lag_us": sorted(lags_us),
                }
            out[f"{api}/{durability}"] = cell
            a, b = cell["after_s1"], cell["after_s2"]
            ma, mb = (c["successor_started_before_durable_by_more_than_us"] for c in (a, b))
            print(f"  order {api:10s} {durability:5s}  successor first by >0/>50/>100/>500 us: "
                  f"s2 {ma['0']}/{ma['50']}/{ma['100']}/{ma['500']} of {a['n']}, "
                  f"s3 {mb['0']}/{mb['50']}/{mb['100']}/{mb['500']} of {b['n']}   "
                  f"width p50 {a['width_ms']['p50']} ms, max {a['width_ms']['max']} ms", flush=True)
    return out


# ------------------------------------------------------------- Part B: kill
def kill_child(backend, target, thread_id, ledger, api, durability, storage, phase):
    saver = make_saver(backend, open_store(backend, target), storage)

    def at_start(i):
        if phase == "first" and i == 3:
            os.kill(os.getpid(), signal.SIGKILL)

    app, first_input = build(saver, api, ledger, at_start, lambda i: None)
    if phase == "first":
        app.invoke(first_input, thread_config(thread_id), durability=durability)
        return
    print(json.dumps({"result": repr(app.invoke(None, thread_config(thread_id), durability=durability))[:80]}))


def one_kill_cycle(api, durability, storage, backend, dsn):
    work = tempfile.mkdtemp(prefix="rc181k_")
    try:
        ledger = os.path.join(work, "ledger.sqlite")
        target = dsn if backend == "postgres" else os.path.join(work, "ckpt.sqlite")
        thread_id = uuid.uuid4().hex
        first = spawn("--kill-child", backend, target, thread_id, ledger, api, durability, storage, "first")
        if backend == "postgres":
            time.sleep(SETTLE_S)
        at_crash = {i: fired(ledger, f"s{i}") for i in (1, 2, 3)}
        durable = {i: result_is_durable(backend, target, thread_id, i) for i in (1, 2)}
        resumed = spawn("--kill-child", backend, target, thread_id, ledger, api, durability, storage, "resume")
        after = {i: fired(ledger, f"s{i}") for i in (1, 2, 3)}
        return {
            "first_returncode": first.returncode,
            "resume_returncode": resumed.returncode,
            "resume_stderr_tail": resumed.stderr.strip()[-200:],
            "at_crash": at_crash, "durable": durable, "after": after,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def summarize_kill(cycles):
    outcomes, states, broken, mismatch = Counter(), Counter(), 0, 0
    for c in cycles:
        if (c["first_returncode"] != -signal.SIGKILL or c["resume_returncode"] != 0
                or c["at_crash"] != {1: 1, 2: 1, 3: 0} or c["after"][3] != 1):
            broken += 1
            continue
        again = {i: c["after"][i] - c["at_crash"][i] for i in (1, 2)}
        outcomes[{(0, 0): "none", (0, 1): "s2_only", (1, 0): "s1_only", (1, 1): "both"}
                 .get((again[1], again[2]), "other")] += 1
        states["s1_%s/s2_%s" % ("durable" if c["durable"][1] else "lost",
                                "durable" if c["durable"][2] else "lost")] += 1
        if any((again[i] == 1) != (not c["durable"][i]) for i in (1, 2)):
            mismatch += 1
    return {"cycles": len(cycles), "unusable_cycles": broken, "ran_again": dict(outcomes),
            "durable_state_at_kill": dict(states),
            "cycles_where_rerun_differs_from_durable_state": mismatch}


def exp_kill(reps, forced_reps, backend, dsn):
    out = {}
    plan = [(api, d, "stock", reps) for api in APIS for d in DURABILITIES]
    plan += [(api, d, "slow_task_writes", forced_reps) for (api, d) in FORCED_CELLS]
    for api, durability, storage, n in plan:
        cycles = [one_kill_cycle(api, durability, storage, backend, dsn) for _ in range(n)]
        cell = summarize_kill(cycles)
        bad = [c for c in cycles if c["resume_returncode"] != 0]
        if bad:
            cell["first_resume_error"] = bad[0]["resume_stderr_tail"]
        out[f"{api}/{durability}/{storage}"] = cell
        print(f"  kill  {api:10s} {durability:5s} {storage:16s} ran again: {cell['ran_again']}  "
              f"unusable {cell['unusable_cycles']}  rerun!=durable-state {cell['cycles_where_rerun_differs_from_durable_state']}",
              flush=True)
    return out


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--order-child":
        return order_child(*sys.argv[2:7])
    if len(sys.argv) > 1 and sys.argv[1] == "--kill-child":
        return kill_child(*sys.argv[2:10])
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True, help="goes into the receipt file name, e.g. pinned or current")
    ap.add_argument("--reps", type=int, default=100, help="kill cycles per natural cell")
    ap.add_argument("--forced-reps", type=int, default=20, help="kill cycles per delayed-write cell")
    ap.add_argument("--order-runs", type=int, default=300, help="timed executions per cell, no crash")
    ap.add_argument("--backend", choices=("sqlite", "postgres"), default="sqlite")
    ap.add_argument("--pg-dsn", default=PG_DSN_DEFAULT,
                    help="postgres only; default is PROBE_PG_DSN or the repository's local default")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parents[1] / "results" / "controls"))
    args = ap.parse_args()

    recorded, loop_sha = installed_loop()
    started = time.time()
    dsn, database, pg_server, pg_host = "-", None, None, None
    if args.backend == "postgres":
        database, dsn, pg_server, pg_host = fresh_database(args.pg_dsn)
        setup_connection = open_store("postgres", dsn)
        make_saver("postgres", setup_connection, "stock").setup()
        setup_connection.close()
    print(f"probe 181, harness {HARNESS}, label {args.label}, backend {args.backend}: {pins()}", flush=True)
    try:
        raw = {"order": exp_order(args.order_runs, args.backend, dsn),
               "kill": exp_kill(args.reps, args.forced_reps, args.backend, dsn)}
    finally:
        if database is not None:
            drop_database(args.pg_dsn, database)
    receipt = {
        "probe": "181_p19_start_rule",
        "harness": HARNESS,
        "label": args.label,
        "backend": args.backend,
        "postgres_server_version": pg_server,
        "postgres_host": pg_host,
        "margins_us": list(MARGINS_US),
        "settle_seconds_before_reading_durable_state": SETTLE_S if args.backend == "postgres" else 0,
        "utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "cpus": os.cpu_count(),
        "pins": pins(),
        "loop_matches_wheel_record": recorded,
        "loop_sha256": loop_sha,
        "reps": args.reps, "forced_reps": args.forced_reps, "order_runs": args.order_runs,
        "slow_write_ms": SLOW_WRITE_MS,
        "seconds": int(time.time() - started),
        "raw": raw,
    }
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"181_results_{args.label}.json"
    path.write_text(json.dumps(receipt, indent=1) + "\n")
    print(f"receipt: {path}")


if __name__ == "__main__":
    main()
