#!/usr/bin/env python3
"""Probe 182 (campaign p19): the start rule enforced. A control for probe 181,
its price, and one consequence of the violation.

Probe 181 found that in LangGraph's functional API, under durability="sync",
the next task starts before the result write of the previous task is durable,
and that after a kill the completed tasks whose result was not durable run
again. If the early start is the cause, a hand-over that waits for the write
must remove the reruns. This probe applies two such waits at run time (nothing
on disk is touched) and measures the functional API under "sync" with each.

  stock   the installed build.
  block   PregelLoop.put_writes waits for the saver call before it returns.
          This is the change posted on LangGraph issue 8039 on 29 December 2026
          (comment 8197491141), with the wait at the end of the method.
  chain   the future handed to the caller of a task resolves when the saver
          call for that task has finished. No pool thread waits.

Part A, order and price (no crash). Three tasks s1, s2, s3 in sequence. The
clocks are those of probe 181, harness 2: the durable instant is read when the
commit of the result returns, and the receipt counts the runs in which the
successor started earlier than that by more than 0, 50, 100 and 500
microseconds. Added here: the wall time of one execution, per variant.

Part B, kill. SIGKILL at the first line of s3, then the documented resume
invoke(None, config) in a fresh process. Which completed tasks ran again.

Part C, pay. Step "model" returns a fresh value on every run, as a model call
or a generated idempotency key does. Step "pay" sends one payment under
key = sha256("pay:" + value) to a receiver that appends one line per attempt.
The process is killed inside "pay", right after the payment, and resumed. A
rerun of "pay" is the ordinary at-least-once window, and a receiver that keeps
one payment per key absorbs it. If "model" ran again as well, the second
payment carries another value. A receiver that keys on the value sees two
unrelated payments; a receiver that keys on an order id keeps the first value
while the resumed run goes on with the second. LangGraph's fault-tolerance
guide recommends this shape for a key that has no business id: produce it in
an earlier step of its own, so that it is saved before the side effect runs,
and use sync durability. The guide's example is written with nodes.
The two steps are written as two tasks of one entrypoint (all variants) and as
two graph nodes (stock only, the comparison). The effect is delayed by 0, 1
and 5 ms to see how long after the hand-over the loss can still happen. The
fault is a process kill, so an appended line that write() has returned is
kept; the receiver file is not fsynced. The two-task scenario is the one in
the comment named above (its llm_window.py); this is a separate implementation
on this probe's harness, on both backends, with the effect delay and the
graph comparison added.

Part D, pool. One entrypoint starts many tasks in parallel: 16 tasks with
max_concurrency=4, and 64 tasks on the default pool, which Python caps at 32
threads. A run either finishes or has not exited after 15 s.

Predictions, written on 30 December 2026 before the first run on the author's host:
  P5  block and chain: no successor starts before the previous result is
      durable, at any margin, and no completed task runs again, with or
      without the 50 ms write delay.
  P6  functional API, stock: two keys occur in every cycle when the result
      write is delayed, and without any delay in some cycles at effect delay
      0. They become rarer as the effect delay grows past the write latency.
      block and chain: never two keys. Graph API, stock: never two keys.
  P7  block: the parallel runs of Part D do not finish. stock and chain do.
      This one is a replication, not a prediction: it was first seen on
      30 December 2026 on a 2-CPU host with the change applied on disk.
The receipt reports each outcome whether or not it matches.

Usage:
  python probes/182_p19_start_rule_enforced.py --label current
  python probes/182_p19_start_rule_enforced.py --label current_postgres --backend postgres
  --parts takes any of the letters A, B, C, D (default ABCD), to run some parts only.
Receipt: results/controls/182_results_<label>.json
"""
import argparse
import asyncio
import base64
import concurrent.futures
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

VARIANTS = ("stock", "block", "chain")
MARGINS_US = (0, 50, 100, 500)
SETTLE_S = 0.2
PG_DSN_DEFAULT = os.environ.get("PROBE_PG_DSN", "postgresql://postgres:pg@localhost:5432/postgres")
_tls = threading.local()
CHILD_TIMEOUT_S = 180
POOL_TIMEOUT_S = 15
TIMED_OUT = 124
SLOW_WRITE_MS = 50
EFFECT_DELAYS_MS = (0, 1, 5)
MARK = {1: "RCMARK-ONE", 2: "RCMARK-TWO", 3: "RCMARK-THREE"}
MODEL_MARK = "RCMODEL-"
POOL_CASES = (("max_concurrency=4, 16 tasks", 16, "4"), ("default pool, 64 tasks", 64, "default"))


def spawn(*args, timeout=CHILD_TIMEOUT_S):
    command = [sys.executable, os.path.abspath(__file__), *[str(a) for a in args]]
    try:
        return subprocess.run(command, capture_output=True, text=True,
                              timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, TIMED_OUT, "", f"no exit within {timeout} s")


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


def deliver(receiver, key, amount):
    """One appended line per payment attempt."""
    fd = os.open(receiver, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, f"{key} {amount}\n".encode())
    finally:
        os.close(fd)


def deliveries(receiver):
    try:
        return [line.split() for line in Path(receiver).read_text().splitlines()]
    except FileNotFoundError:
        return []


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
    """A new, empty database on the server, created from template0 (see probe 181)."""
    import psycopg
    from psycopg.conninfo import conninfo_to_dict, make_conninfo
    name = "rc182_" + uuid.uuid4().hex[:12]
    with psycopg.connect(dsn, autocommit=True) as admin:
        server = admin.execute("SHOW server_version").fetchone()[0]
        admin.execute(f'CREATE DATABASE "{name}" TEMPLATE template0')
    parts = conninfo_to_dict(dsn)
    return name, make_conninfo(**{**parts, "dbname": name}), server, parts.get("host")


def drop_database(dsn, name):
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def is_durable(backend, target, thread_id, marker):
    """True when a durable row of the checkpointer holds the marker, read on a second connection."""
    if backend == "sqlite":
        needle = sqlite3.Binary(marker.encode())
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
                (thread_id, marker.encode())).fetchone()[0]
        found += con.execute(
            "SELECT COUNT(*) FROM checkpoints WHERE thread_id = %s AND checkpoint::text LIKE %s",
            (thread_id, f"%{marker}%")).fetchone()[0]
        return found > 0


def make_saver(backend, connection, storage, log=None):
    if backend == "sqlite":
        from langgraph.checkpoint.sqlite import SqliteSaver as Base
    else:
        from langgraph.checkpoint.postgres import PostgresSaver as Base

    class ProbeSaver(Base):
        """Timestamps every write (Part A) or delays the result write (forced cells)."""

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


# ------------------------------------------------------------------ the flows
def build_sequence(saver, ledger, at_start, after_effect):
    """Three tasks of one entrypoint, in sequence. Each fires one ledger row and returns its marker."""
    from langgraph.func import entrypoint, task

    def body(i):
        at_start(i)
        fire(ledger, f"s{i}")
        after_effect(i)
        return MARK[i]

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

    return app


def build_pay(saver, api, receiver, effect_delay_ms, kill_after_payment):
    """A value that differs on every run, then one payment keyed by that value."""
    from typing import TypedDict

    from langgraph.func import entrypoint, task
    from langgraph.graph import END, START, StateGraph

    def fresh_value():
        return MODEL_MARK + uuid.uuid4().hex

    def send_payment(amount):
        key = hashlib.sha256(("pay:" + amount).encode()).hexdigest()[:16]
        if effect_delay_ms:
            time.sleep(effect_delay_ms / 1000.0)
        deliver(receiver, key, amount)
        if kill_after_payment:
            os.kill(os.getpid(), signal.SIGKILL)
        return key

    if api == "functional":
        @task
        def model(x: str) -> str:
            return fresh_value()

        @task
        def pay(amount: str) -> str:
            return send_payment(amount)

        @entrypoint(checkpointer=saver)
        def app(x: str) -> str:
            return pay(model(x).result()).result()

        return app, "go"

    class PayState(TypedDict, total=False):
        value: str
        key: str

    def model_node(state: PayState):
        return {"value": fresh_value()}

    def pay_node(state: PayState):
        return {"key": send_payment(state["value"])}

    app = (StateGraph(PayState).add_node("model", model_node).add_node("pay", pay_node)
           .add_edge(START, "model").add_edge("model", "pay").add_edge("pay", END)
           .compile(checkpointer=saver))
    return app, {}


def build_fan_out(saver):
    from langgraph.func import entrypoint, task

    @task
    def unit(i: int) -> int:
        return i

    @entrypoint(checkpointer=saver)
    def app(n: int) -> int:
        futures = [unit(i) for i in range(n)]
        return sum(f.result() for f in futures)

    return app


# ----------------------------------------------------- Part A: order and price
def order_child(variant, runs, backend, dsn):
    """One process, `runs` complete executions, each on a fresh thread and, on sqlite, a fresh database."""
    install_wait(variant)
    rows, elapsed = [], []
    work = tempfile.mkdtemp(prefix="rc182o_")
    shared = open_store(backend, dsn) if backend == "postgres" else None
    try:
        for r in range(int(runs)):
            db, ledger = os.path.join(work, f"c{r}.sqlite"), os.path.join(work, f"l{r}.sqlite")
            log, stamp = [], {}
            connection = shared if shared is not None else open_store(backend, db)
            saver = make_saver(backend, connection, "stock", log)
            app = build_sequence(
                saver, ledger,
                lambda i: stamp.__setitem__(("start", i), time.perf_counter_ns()),
                lambda i: stamp.__setitem__(("effect", i), time.perf_counter_ns()))
            began = time.perf_counter_ns()
            app.invoke("go", thread_config(uuid.uuid4().hex), durability="sync")
            elapsed.append(time.perf_counter_ns() - began)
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
    print(json.dumps({"rows": rows, "elapsed_ns": elapsed}))


def quantile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 3)


def exp_order(runs, backend, dsn):
    out = {}
    for variant in VARIANTS:
        done = spawn("--order-child", variant, runs, backend, dsn)
        cell = {"returncode": done.returncode, "runs": runs}
        if done.returncode != 0:
            cell["stderr_tail"] = done.stderr.strip()[-300:]
            out[variant] = cell
            print(f"  order {variant:5s}  FAILED: {cell['stderr_tail'][-160:]}", flush=True)
            continue
        payload = json.loads(done.stdout.strip().splitlines()[-1])
        rows, elapsed_ms = payload["rows"], [ns / 1e6 for ns in payload["elapsed_ns"]]
        cell["execution_ms"] = {"p50": quantile(elapsed_ms, 0.50), "p95": quantile(elapsed_ms, 0.95)}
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
        out[variant] = cell
        a, b = cell["after_s1"], cell["after_s2"]
        ma, mb = (c["successor_started_before_durable_by_more_than_us"] for c in (a, b))
        print(f"  order {variant:5s}  successor first by >0/>50/>100/>500 us: "
              f"s2 {ma['0']}/{ma['50']}/{ma['100']}/{ma['500']} of {a['n']}, "
              f"s3 {mb['0']}/{mb['50']}/{mb['100']}/{mb['500']} of {b['n']}   "
              f"one execution p50 {cell['execution_ms']['p50']} ms, p95 {cell['execution_ms']['p95']} ms",
              flush=True)
    return out


# ------------------------------------------------------------- Part B: kill
def kill_child(backend, target, thread_id, ledger, variant, storage, phase):
    install_wait(variant)
    saver = make_saver(backend, open_store(backend, target), storage)

    def at_start(i):
        if phase == "first" and i == 3:
            os.kill(os.getpid(), signal.SIGKILL)

    app = build_sequence(saver, ledger, at_start, lambda i: None)
    if phase == "first":
        app.invoke("go", thread_config(thread_id), durability="sync")
        return
    print(json.dumps({"result": repr(app.invoke(None, thread_config(thread_id), durability="sync"))[:80]}))


def one_kill_cycle(variant, storage, backend, dsn):
    work = tempfile.mkdtemp(prefix="rc182k_")
    try:
        ledger = os.path.join(work, "ledger.sqlite")
        target = dsn if backend == "postgres" else os.path.join(work, "ckpt.sqlite")
        thread_id = uuid.uuid4().hex
        first = spawn("--kill-child", backend, target, thread_id, ledger, variant, storage, "first")
        if backend == "postgres":
            time.sleep(SETTLE_S)
        at_crash = {i: fired(ledger, f"s{i}") for i in (1, 2, 3)}
        durable = {i: is_durable(backend, target, thread_id, MARK[i]) for i in (1, 2)}
        resumed = spawn("--kill-child", backend, target, thread_id, ledger, variant, storage, "resume")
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
    plan = [(v, "stock", reps) for v in VARIANTS] + [(v, "slow_task_writes", forced_reps) for v in VARIANTS]
    for variant, storage, n in plan:
        cycles = [one_kill_cycle(variant, storage, backend, dsn) for _ in range(n)]
        cell = summarize_kill(cycles)
        bad = [c for c in cycles if c["resume_returncode"] != 0]
        if bad:
            cell["first_resume_error"] = bad[0]["resume_stderr_tail"]
        out[f"{variant}/{storage}"] = cell
        print(f"  kill  {variant:5s} {storage:16s} ran again: {cell['ran_again']}  "
              f"unusable {cell['unusable_cycles']}  rerun!=durable-state {cell['cycles_where_rerun_differs_from_durable_state']}",
              flush=True)
    return out


# -------------------------------------------------------------- Part C: pay
def pay_child(backend, target, thread_id, receiver, api, variant, storage, effect_delay_ms, phase):
    install_wait(variant)
    saver = make_saver(backend, open_store(backend, target), storage)
    app, first_input = build_pay(saver, api, receiver, int(effect_delay_ms), phase == "first")
    if phase == "first":
        app.invoke(first_input, thread_config(thread_id), durability="sync")
        return
    print(json.dumps({"result": repr(app.invoke(None, thread_config(thread_id), durability="sync"))[:80]}))


def one_pay_cycle(api, variant, storage, effect_delay_ms, backend, dsn):
    work = tempfile.mkdtemp(prefix="rc182p_")
    try:
        receiver = os.path.join(work, "receiver.txt")
        target = dsn if backend == "postgres" else os.path.join(work, "ckpt.sqlite")
        thread_id = uuid.uuid4().hex
        first = spawn("--pay-child", backend, target, thread_id, receiver, api, variant, storage, effect_delay_ms, "first")
        if backend == "postgres":
            time.sleep(SETTLE_S)
        at_crash = deliveries(receiver)
        model_durable = is_durable(backend, target, thread_id, MODEL_MARK)
        resumed = spawn("--pay-child", backend, target, thread_id, receiver, api, variant, storage, effect_delay_ms, "resume")
        return {
            "first_returncode": first.returncode,
            "resume_returncode": resumed.returncode,
            "resume_stderr_tail": resumed.stderr.strip()[-200:],
            "payments_at_crash": len(at_crash),
            "model_result_durable_at_kill": model_durable,
            "keys_after": [line[0] for line in deliveries(receiver)],
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def summarize_pay(cycles):
    outcomes, broken, mismatch, durable = Counter(), 0, 0, 0
    for c in cycles:
        if (c["first_returncode"] != -signal.SIGKILL or c["resume_returncode"] != 0
                or c["payments_at_crash"] != 1 or len(c["keys_after"]) != 2):
            broken += 1
            continue
        two_keys = len(set(c["keys_after"])) == 2
        outcomes["two_keys" if two_keys else "same_key_twice"] += 1
        durable += 1 if c["model_result_durable_at_kill"] else 0
        if two_keys != (not c["model_result_durable_at_kill"]):
            mismatch += 1
    return {"cycles": len(cycles), "unusable_cycles": broken, "outcomes": dict(outcomes),
            "model_result_durable_at_kill": durable,
            "cycles_where_outcome_differs_from_durable_state": mismatch}


def exp_pay(reps, forced_reps, backend, dsn):
    out = {}
    plan = [("functional", "stock", "stock", delay, reps) for delay in EFFECT_DELAYS_MS]
    plan += [("functional", v, "stock", 0, reps) for v in VARIANTS if v != "stock"]
    plan += [("graph", "stock", "stock", 0, reps)]
    plan += [("functional", v, "slow_task_writes", 0, forced_reps) for v in VARIANTS]
    plan += [("graph", "stock", "slow_task_writes", 0, forced_reps)]
    for api, variant, storage, delay, n in plan:
        cycles = [one_pay_cycle(api, variant, storage, delay, backend, dsn) for _ in range(n)]
        cell = summarize_pay(cycles)
        bad = [c for c in cycles if c["resume_returncode"] != 0]
        if bad:
            cell["first_resume_error"] = bad[0]["resume_stderr_tail"]
        out[f"{api}/{variant}/{storage}/effect+{delay}ms"] = cell
        print(f"  pay   {api:10s} {variant:5s} {storage:16s} effect+{delay}ms  {cell['outcomes']}  "
              f"unusable {cell['unusable_cycles']}  outcome!=durable-state {cell['cycles_where_outcome_differs_from_durable_state']}",
              flush=True)
    return out


# ------------------------------------------------------------- Part D: pool
def pool_child(backend, target, variant, tasks, max_concurrency):
    install_wait(variant)
    app = build_fan_out(make_saver(backend, open_store(backend, target), "stock"))
    config = thread_config(uuid.uuid4().hex)
    if max_concurrency != "default":
        config["max_concurrency"] = int(max_concurrency)
    print(json.dumps({"sum": app.invoke(int(tasks), config, durability="sync")}))


def exp_pool(reps, backend, dsn):
    out = {}
    for variant in VARIANTS:
        for name, tasks, max_concurrency in POOL_CASES:
            results = Counter()
            for _ in range(reps):
                work = tempfile.mkdtemp(prefix="rc182d_")
                try:
                    target = dsn if backend == "postgres" else os.path.join(work, "ckpt.sqlite")
                    done = spawn("--pool-child", backend, target, variant, tasks, max_concurrency,
                                 timeout=POOL_TIMEOUT_S)
                finally:
                    shutil.rmtree(work, ignore_errors=True)
                expected = json.dumps({"sum": tasks * (tasks - 1) // 2})
                if done.returncode == TIMED_OUT:
                    results["no_exit"] += 1
                elif done.returncode == 0 and done.stdout.strip().splitlines()[-1:] == [expected]:
                    results["finished"] += 1
                else:
                    results["failed"] += 1
            out[f"{variant}/{name}"] = {"runs": reps, **results}
            print(f"  pool  {variant:5s} {name:28s} finished {results['finished']}/{reps}, "
                  f"no exit within {POOL_TIMEOUT_S} s {results['no_exit']}/{reps}, failed {results['failed']}/{reps}",
                  flush=True)
    return out


def main():
    children = {"--order-child": (order_child, 4), "--kill-child": (kill_child, 7),
                "--pay-child": (pay_child, 9), "--pool-child": (pool_child, 5)}
    if len(sys.argv) > 1 and sys.argv[1] in children:
        run, arity = children[sys.argv[1]]
        return run(*sys.argv[2:2 + arity])
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True, help="goes into the receipt file name, e.g. current or current_postgres")
    ap.add_argument("--reps", type=int, default=100, help="kill cycles per natural cell of Part B")
    ap.add_argument("--pay-reps", type=int, default=50, help="kill cycles per natural cell of Part C")
    ap.add_argument("--forced-reps", type=int, default=20, help="kill cycles per delayed-write cell")
    ap.add_argument("--order-runs", type=int, default=300, help="timed executions per variant, no crash")
    ap.add_argument("--pool-reps", type=int, default=3, help="runs per variant and case of Part D")
    ap.add_argument("--parts", default="ABCD", help="which parts to run, any of the letters A B C D")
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
    print(f"probe 182, label {args.label}, backend {args.backend}: {pins()}", flush=True)
    try:
        raw = {}
        if "A" in args.parts:
            raw["order"] = exp_order(args.order_runs, args.backend, dsn)
        if "B" in args.parts:
            raw["kill"] = exp_kill(args.reps, args.forced_reps, args.backend, dsn)
        if "C" in args.parts:
            raw["pay"] = exp_pay(args.pay_reps, args.forced_reps, args.backend, dsn)
        if "D" in args.parts:
            raw["pool"] = exp_pool(args.pool_reps, args.backend, dsn)
    finally:
        if database is not None:
            drop_database(args.pg_dsn, database)
    receipt = {
        "probe": "182_p19_start_rule_enforced",
        "label": args.label,
        "parts": args.parts,
        "backend": args.backend,
        "postgres_server_version": pg_server,
        "postgres_host": pg_host,
        "variants": list(VARIANTS),
        "margins_us": list(MARGINS_US),
        "effect_delays_ms": list(EFFECT_DELAYS_MS),
        "settle_seconds_before_reading_durable_state": SETTLE_S if args.backend == "postgres" else 0,
        "pool_timeout_seconds": POOL_TIMEOUT_S,
        "default_pool_threads": min(32, (os.cpu_count() or 1) + 4),
        "utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "python": platform.python_version(),
        "platform": platform.platform(),
        "cpus": os.cpu_count(),
        "pins": pins(),
        "loop_matches_wheel_record": recorded,
        "loop_sha256": loop_sha,
        "reps": args.reps, "pay_reps": args.pay_reps, "forced_reps": args.forced_reps,
        "order_runs": args.order_runs, "pool_reps": args.pool_reps,
        "slow_write_ms": SLOW_WRITE_MS,
        "seconds": int(time.time() - started),
        "raw": raw,
    }
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"182_results_{args.label}.json"
    path.write_text(json.dumps(receipt, indent=1) + "\n")
    print(f"receipt: {path}")


if __name__ == "__main__":
    main()
