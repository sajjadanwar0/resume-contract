#!/usr/bin/env python3
"""Probe 187 (campaign p23): the effect form of the start rule, measured, and one event trace per execution.

Probes 181, 182 and 185 measured an entry: under durability="sync" the body of
the next task of LangGraph's functional API is entered before the result write
of the previous task is durable.  The contract states its start rule over
effects: the effect of a task fires only when the record of its predecessor is
durable.  An early entry is the stronger violation and comes first
(formal/tla/StartRuleEntry.tla), but it is not the same event.  Until now the
effect form was read off kill cycles in which both records were lost.  This
probe measures it directly, twice, and records what every execution did as a
trace of events.

Workflow: three tasks s1, s2, s3 of one entrypoint, in sequence, functional
API, durability="sync".  Each task makes one effect and returns a marker.

Effect kinds
  ledger  one row in a SQLite ledger, committed.  This is the effect of probes
          182, 185 and 186.  Its commit costs about what one store write costs.
  append  one line appended to a file with one write() call.  This is about the
          shortest effect that survives the death of the process.

Arms (the run-time waits of probe 182, loaded from its file)
  stock   the installed build.
  block   put_writes waits for the saver call.
  chain   the task future resolves after the saver call.

Part A, clocks, no crash.  One clock per process.  Per run and per pair
(s1, s2), (s2, s3) the probe reads three instants: the entry of the successor,
the return of the successor's effect call, and the commit return of the
predecessor's result write.  It counts the runs in which the entry, and the
runs in which the finished effect, come earlier than the durable instant by
more than 0, 50, 100 and 500 microseconds.

Part B, kill, no clocks.  SIGKILL from inside a task:
  f2  in s2, right after its effect call returned
  f3  in s3, right after its effect call returned
  e3  at the first line of s3 (the kill point of probe 182)
Then the store is read on a second connection (on PostgreSQL after a pause of
at least 0.2 s and five round trips, because a statement that the dead client
had already sent can still commit).  A cycle shows the effect form when the
effect of a task is there and the record of its predecessor is not.
This reads two durable facts and no clock.  Then the documented resume,
invoke(None, config), runs in a new process and the effects are counted again.
Each kill point runs with the stock store and with the result write delayed by
50 ms.

Traces.  Every execution of Parts A and B is also recorded as events:
  E i  the body of task i is entered
  F i  the effect call of task i returned
  T i  the body of task i is about to return
  R i  the commit of the result write of task i returned
  K    the process was killed (placed after the last event of that process)
In Part B each event is one write() to an append-only file, so an event whose
write returned survives the kill.  The receipt holds, per cell, how many
executions had each sequence of events.  probes/189_p23_formal_checks.py
replays every distinct sequence against formal/tla/StartRuleEntry.tla.

Two rules decide ties, and both favor the reference model:
  * the durable instant of a record is moved earlier by a margin (0 and 100
    microseconds are both reported), but not before the return of its task;
  * a record that the store holds after the kill but whose commit return was
    not logged is placed right after the return of its task, the earliest
    point at which it can have become durable.
A logged commit that the store does not hold after the kill, or a held record
of a task whose return was never logged, is a disagreement between the log and
the store and makes the run fail.  Eight hand-written cases check the two
rules before every measurement.

Predictions, written on 1 January 2027 before the first run on the author's host:
  P12 block and chain: no entry and no effect precedes the predecessor's
      durable record at any margin (Part A).  No kill cycle finds an effect
      whose predecessor has no record (Part B), with or without the delay.
  P13 stock, append effect: the successor's effect is made before the
      predecessor's record is durable in most runs on both backends (Part A),
      and most f2 and f3 kill cycles find an effect whose predecessor has no
      record.  In those f2 cycles the completed task s1 runs again.
  P14 stock, ledger effect: the effect form shows in a large share of runs on
      PostgreSQL and in few or none on SQLite, where the effect's own commit
      takes as long as the record's.
  P15 stock: every run of Part A has an early entry of s2 and of s3 at margin
      0 (probes 181 and 182 found 300 of 300).
  P16 every usable kill cycle reruns exactly the completed tasks whose record
      was not durable.
  P17 traces: every sequence of block and chain is a behavior of the reference
      model.  Every stock sequence is a behavior of the model with
      FaultEarlyEnter.  No sequence is rejected by both.  (Checked by probe
      189.)
The receipt reports each outcome whether or not it matches.

The predictions were written before any run.  Small runs in a development
container followed (4 CPUs, Python 3.13, SQLite and a local PostgreSQL 16
with a round trip of 0.09 ms; 30 runs and 3 to 6 kill cycles per cell).
There P12, P16 and P17 held.  P13 held in Part A (19 to 24 of 30 runs) and
not in the kill cycles (1 of 6).  P14 did not hold: with the ledger effect
the effect form showed in 0 or 1 of 30 runs on both backends.  P15 did not
hold: the entry came first in 12 to 30 of 30 runs, depending on the pair and
the backend.  The container is not the measurement; the author's host is.

What the clocks can and cannot show.  R is the return of the commit: the
moment the store has acknowledged the write, which is the only thing a
framework can wait for.  A write that is still in flight can survive a kill
of the process.  SqliteSaver runs in WAL mode, where a frame that has been
written survives although the commit has not returned, and a statement that
PostgreSQL has received commits although the client is dead.  So Part A
counts entries and effects before the acknowledgment.  That bounds from above
what a process kill at that moment loses, by up to the latency of one commit,
and it is the relevant count for a loss of the machine or of the database
server.  Part B reads no clock and gives the count for a process kill.  In the
container, 23 of 48 stock kill cycles on SQLite and 18 of 48 on PostgreSQL
left a record in the store whose commit return had not been logged.  The
second tie rule places such a record as early as possible, so the traces
understate early entries.  R is also read by the committing thread after it
has the interpreter lock back, a delay of microseconds that the margins cover.

Usage
  python probes/187_p23_effect_order_trace.py --label current
  python probes/187_p23_effect_order_trace.py --label current --backend postgres
  python probes/187_p23_effect_order_trace.py --label remote --backend postgres --pg-dsn postgresql://...
  --parts takes any of the letters A B (default AB).
Receipt: results/controls/187_results_<label>[_postgres].json
"""
import argparse
import hashlib
import importlib.util
import json
import os
import platform
import shutil
import signal
import sqlite3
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
VARIANTS = ("stock", "block", "chain")
STORAGES = ("stock", "slow_task_writes")
EFFECTS = ("ledger", "append")
KILLS = ("f2", "f3", "e3")
MARGINS_US = (0, 50, 100, 500)
TRACE_MARGINS_US = (0, 100)
CHILD_TIMEOUT_S = 180
TIMED_OUT = 124
SETTLE_S = 0.2
SETTLE = {"seconds": SETTLE_S}
AT_KILL = {"f2": {1: 1, 2: 1, 3: 0}, "f3": {1: 1, 2: 1, 3: 1}, "e3": {1: 1, 2: 1, 3: 0}}
COMPLETED = {"f2": (1,), "f3": (1, 2), "e3": (1, 2)}
KIND_ORDER = {"E": 0, "F": 1, "T": 2, "R": 3}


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
MARK = m182.MARK


def spawn(*args, timeout=CHILD_TIMEOUT_S):
    command = [sys.executable, THIS, *[str(a) for a in args]]
    try:
        return subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, TIMED_OUT, "", f"no exit within {timeout} s")


# ------------------------------------------------------------------ effects
def make_effect(kind, path, name):
    if kind == "ledger":
        m182.fire(path, name)
        return
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, (name + "\n").encode())
    finally:
        os.close(fd)


def effect_count(kind, path, name):
    if kind == "ledger":
        return m182.fired(path, name)
    try:
        return Path(path).read_text().split().count(name)
    except FileNotFoundError:
        return 0


# ------------------------------------------------------------------- events
class FileEvents:
    """One write() per event on an append-only file. An event whose write returned survives SIGKILL."""

    def __init__(self, path):
        self.fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)

    def __call__(self, kind, task, stamp):
        os.write(self.fd, f"{stamp} {kind} {task}\n".encode())


def read_events(path):
    try:
        lines = Path(path).read_text().splitlines()
    except FileNotFoundError:
        return []
    out = []
    for line in lines:
        parts = line.split()
        if len(parts) == 3:
            out.append((int(parts[0]), parts[1], int(parts[2])))
    return out


def segment(events, margin_us, durable=None):
    """The events of one process in canonical order, as tokens, with the two tie rules applied.

    durable: for the process that was killed, {task: the store held its record after the kill}.
    Returns (tokens, records placed from the store, disagreements between the log and the store).
    A disagreement is a logged commit that the store does not hold, or a held record of a task
    whose return was never logged.
    """
    events = sorted(events)
    returned_at = {}
    for stamp, kind, task in events:
        if kind == "T":
            returned_at.setdefault(task, stamp)
    rows, recorded = [], set()
    for stamp, kind, task in events:
        if kind == "R":
            if task in recorded:
                continue
            recorded.add(task)
            floor = returned_at.get(task)
            stamp = stamp - margin_us * 1000
            if floor is not None and stamp <= floor:
                stamp = floor + 1
        rows.append((stamp, KIND_ORDER[kind], kind, task))
    placed, disagree = 0, 0
    for task, held in sorted((durable or {}).items()):
        if held and task not in recorded:
            if task in returned_at:
                rows.append((returned_at[task] + 1, KIND_ORDER["R"], "R", task))
                placed += 1
            else:
                disagree += 1
        if not held and task in recorded:
            disagree += 1
    rows.sort()
    return [f"{kind}{task}" for _, _, kind, task in rows], placed, disagree


def self_test():
    """The two tie rules on hand-written events (stamps in ns). Runs before every measurement."""
    head = [(100, "E", 1), (200, "F", 1), (300, "T", 1), (1000, "E", 2)]
    cases = [
        ("the entry came first", head + [(1050, "R", 1)], 0, None, "E1 F1 T1 E2 R1", 0, 0),
        ("the margin moves the record before the entry, not before the return",
         head + [(1050, "R", 1)], 1, None, "E1 F1 T1 R1 E2", 0, 0),
        ("the margin is too small to change the order", head + [(5000, "R", 1)], 1, None, "E1 F1 T1 E2 R1", 0, 0),
        ("a second commit of the same record is dropped",
         head + [(1050, "R", 1), (1100, "R", 1)], 0, None, "E1 F1 T1 E2 R1", 0, 0),
        ("events are ordered by their stamp, not by their position in the file",
         [(1050, "R", 1), (1000, "E", 2), (300, "T", 1), (200, "F", 1), (100, "E", 1)], 0, None,
         "E1 F1 T1 E2 R1", 0, 0),
        ("a held record with no logged commit goes right after the return", head, 0, {1: True},
         "E1 F1 T1 R1 E2", 1, 0),
        ("a logged commit that the store does not hold is a disagreement",
         head + [(1050, "R", 1)], 0, {1: False}, "E1 F1 T1 E2 R1", 0, 1),
        ("a held record of a task that never returned is a disagreement", head, 0, {2: True},
         "E1 F1 T1 E2", 0, 1),
    ]
    for name, events, margin_us, durable, tokens, placed, disagree in cases:
        got = segment(events, margin_us, durable)
        if (" ".join(got[0]), got[1], got[2]) != (tokens, placed, disagree):
            sys.exit(f"FAIL: self-test '{name}': got {' '.join(got[0])!r}, placed {got[1]}, disagreements {got[2]}; "
                     f"expected {tokens!r}, placed {placed}, disagreements {disagree}")
    return len(cases)


# ------------------------------------------------------------ saver and flow
def make_traced_saver(backend, connection, storage, emit):
    if backend == "sqlite":
        from langgraph.checkpoint.sqlite import SqliteSaver as Base
    else:
        from langgraph.checkpoint.postgres import PostgresSaver as Base

    class TracedSaver(Base):
        """Emits R i when the result write of task i is committed. The clock is read before the value is searched."""

        def put_writes(self, config, writes, *args, **kwargs):
            if storage == "slow_task_writes":
                time.sleep(m182.SLOW_WRITE_MS / 1000.0)
            m182._tls.committed = None
            out = super().put_writes(config, writes, *args, **kwargs)
            returned = time.perf_counter_ns()
            committed = getattr(m182._tls, "committed", None)
            text = repr(writes)
            for i, marker in MARK.items():
                if marker in text:
                    emit("R", i, returned if committed is None else committed)
            return out

    return TracedSaver(connection)


def build_flow(saver, effect_kind, effect_path, emit, kill_at):
    """Three tasks of one entrypoint, in sequence. The entrypoint returns a neutral value,
    so a marker reaches the store only through the result write of its own task."""
    from langgraph.func import entrypoint, task

    def body(i):
        emit("E", i, time.perf_counter_ns())
        if kill_at == f"e{i}":
            os.kill(os.getpid(), signal.SIGKILL)
        make_effect(effect_kind, effect_path, f"s{i}")
        emit("F", i, time.perf_counter_ns())
        if kill_at == f"f{i}":
            os.kill(os.getpid(), signal.SIGKILL)
        emit("T", i, time.perf_counter_ns())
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
        s3(s2(s1(x).result()).result()).result()
        return "done"

    return app


# ------------------------------------------------------------ Part A: clocks
def order_child(variant, effect_kind, runs, backend, dsn):
    """One process, `runs` complete executions, each on a fresh thread and, on sqlite, a fresh database."""
    m182.install_wait(variant)
    rows, shapes = [], {str(m): Counter() for m in TRACE_MARGINS_US}
    work = tempfile.mkdtemp(prefix="rc187o_")
    shared = m182.open_store(backend, dsn) if backend == "postgres" else None
    try:
        for r in range(int(runs)):
            db = os.path.join(work, f"c{r}.sqlite")
            effect_path = os.path.join(work, f"e{r}")
            events = []

            def emit(kind, task, stamp, events=events):
                events.append((stamp, kind, task))

            connection = shared if shared is not None else m182.open_store(backend, db)
            app = build_flow(make_traced_saver(backend, connection, "stock", emit),
                             effect_kind, effect_path, emit, "none")
            app.invoke("go", m182.thread_config(uuid.uuid4().hex), durability="sync")
            if shared is None:
                connection.close()
            at = {}
            for stamp, kind, task in sorted(events):
                at.setdefault((kind, task), stamp)
            for i in (1, 2):
                rows.append({"i": i, "durable": at.get(("R", i)), "returned": at.get(("T", i)),
                             "next_entry": at.get(("E", i + 1)), "next_effect": at.get(("F", i + 1)),
                             "effect_ns": at[("F", i)] - at[("E", i)]})
            for margin in TRACE_MARGINS_US:
                tokens, _, _ = segment(events, margin)
                shapes[str(margin)][" ".join(tokens)] += 1
            for path in (db, effect_path):
                for suffix in ("", "-wal", "-shm", "-journal"):
                    try:
                        os.remove(path + suffix)
                    except FileNotFoundError:
                        pass
    finally:
        if shared is not None:
            shared.close()
        shutil.rmtree(work, ignore_errors=True)
    print(json.dumps({"rows": rows, "shapes": {m: dict(c) for m, c in shapes.items()}}))


def quantile(values, q):
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 3)


def exp_order(runs, backend, dsn):
    out = {}
    for effect_kind in EFFECTS:
        for variant in VARIANTS:
            name = f"{variant}/{effect_kind}"
            done = spawn("--order-child", variant, effect_kind, runs, backend, dsn, timeout=max(CHILD_TIMEOUT_S, runs * 2))
            cell = {"returncode": done.returncode, "runs": runs}
            if done.returncode != 0:
                cell["stderr_tail"] = done.stderr.strip()[-300:]
                out[name] = cell
                print(f"  order {name:14s} FAILED: {cell['stderr_tail'][-160:]}", flush=True)
                continue
            payload = json.loads(done.stdout.strip().splitlines()[-1])
            cell["trace_shapes"] = payload["shapes"]
            for i in (1, 2):
                mine = [r for r in payload["rows"] if r["i"] == i]
                full = [r for r in mine if None not in (r["durable"], r["next_entry"], r["next_effect"])]
                entry_lag = [int(round((r["next_entry"] - r["durable"]) / 1e3)) for r in full]
                effect_lag = [int(round((r["next_effect"] - r["durable"]) / 1e3)) for r in full]
                cell[f"after_s{i}"] = {
                    "n": len(mine),
                    "runs_without_all_three_instants": len(mine) - len(full),
                    "successor_entered_before_record_durable_by_more_than_us":
                        {str(m): sum(1 for lag in entry_lag if lag < -m) for m in MARGINS_US},
                    "successor_effect_made_before_record_durable_by_more_than_us":
                        {str(m): sum(1 for lag in effect_lag if lag < -m) for m in MARGINS_US},
                    "effect_call_ms": {"p50": quantile([r["effect_ns"] / 1e6 for r in mine], 0.50),
                                       "p95": quantile([r["effect_ns"] / 1e6 for r in mine], 0.95)},
                    "record_after_return_ms": {
                        "p50": quantile([(r["durable"] - r["returned"]) / 1e6 for r in full], 0.50),
                        "p95": quantile([(r["durable"] - r["returned"]) / 1e6 for r in full], 0.95)},
                    "entry_lag_us": sorted(entry_lag),
                    "effect_lag_us": sorted(effect_lag),
                }
            out[name] = cell
            a, b = cell["after_s1"], cell["after_s2"]
            ea, eb = (c["successor_entered_before_record_durable_by_more_than_us"] for c in (a, b))
            fa, fb = (c["successor_effect_made_before_record_durable_by_more_than_us"] for c in (a, b))
            print(f"  order {name:14s} entry first >0/>100 us: s2 {ea['0']}/{ea['100']}, s3 {eb['0']}/{eb['100']} of {a['n']}   "
                  f"effect first >0/>100 us: s2 {fa['0']}/{fa['100']}, s3 {fb['0']}/{fb['100']}   "
                  f"effect call p50 {a['effect_call_ms']['p50']} ms, record p50 {a['record_after_return_ms']['p50']} ms",
                  flush=True)
    return out


# -------------------------------------------------------------- Part B: kill
def kill_child(backend, target, thread_id, effect_kind, effect_path, log_path, variant, storage, kill_at, phase):
    m182.install_wait(variant)
    emit = FileEvents(log_path)
    saver = make_traced_saver(backend, m182.open_store(backend, target), storage, emit)
    app = build_flow(saver, effect_kind, effect_path, emit, kill_at if phase == "first" else "none")
    if phase == "first":
        app.invoke("go", m182.thread_config(thread_id), durability="sync")
        return
    print(json.dumps({"result": repr(app.invoke(None, m182.thread_config(thread_id), durability="sync"))[:80]}))


def one_kill_cycle(variant, storage, kill_at, effect_kind, backend, dsn):
    work = tempfile.mkdtemp(prefix="rc187k_")
    try:
        effect_path = os.path.join(work, "effects.sqlite" if effect_kind == "ledger" else "effects.log")
        target = dsn if backend == "postgres" else os.path.join(work, "ckpt.sqlite")
        thread_id = uuid.uuid4().hex
        logs = [os.path.join(work, "first.events"), os.path.join(work, "resume.events")]
        first = spawn("--kill-child", backend, target, thread_id, effect_kind, effect_path, logs[0],
                      variant, storage, kill_at, "first")
        if backend == "postgres":
            time.sleep(SETTLE["seconds"])
        at_kill = {i: effect_count(effect_kind, effect_path, f"s{i}") for i in (1, 2, 3)}
        durable = {i: m182.is_durable(backend, target, thread_id, MARK[i]) for i in (1, 2)}
        resumed = spawn("--kill-child", backend, target, thread_id, effect_kind, effect_path, logs[1],
                        variant, storage, kill_at, "resume")
        after = {i: effect_count(effect_kind, effect_path, f"s{i}") for i in (1, 2, 3)}
        return {"first_returncode": first.returncode, "resume_returncode": resumed.returncode,
                "resume_stderr_tail": resumed.stderr.strip()[-200:],
                "at_kill": at_kill, "durable": durable, "after": after,
                "events_first": read_events(logs[0]), "events_resume": read_events(logs[1])}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def summarize_kill(kill_at, cycles):
    outcomes, states, broken, mismatch = Counter(), Counter(), 0, 0
    pair12 = pair23 = either = entry23 = placed_total = disagree_total = 0
    in_flight = Counter()
    shapes = {str(m): Counter() for m in TRACE_MARGINS_US}
    completed = COMPLETED[kill_at]
    for c in cycles:
        if (c["first_returncode"] != -signal.SIGKILL or c["resume_returncode"] != 0
                or c["at_kill"] != AT_KILL[kill_at]):
            broken += 1
            continue
        again = {i: c["after"][i] - c["at_kill"][i] for i in (1, 2, 3)}
        outcomes["+".join(f"s{i}" for i in completed if again[i] == 1) or "none"] += 1
        if any(again[i] not in (0, 1) for i in completed):
            outcomes["a_completed_task_ran_more_than_once_more"] += 1
        states["/".join("s%d_%s" % (i, "durable" if c["durable"][i] else "lost") for i in completed)] += 1
        if any((again[i] == 1) != (not c["durable"][i]) for i in completed):
            mismatch += 1
        in_flight["s%d_final_%d" % (3 if kill_at != "f2" else 2, c["after"][3 if kill_at != "f2" else 2])] += 1
        a = c["at_kill"][2] >= 1 and not c["durable"][1]
        b = c["at_kill"][3] >= 1 and not c["durable"][2]
        pair12, pair23, either = pair12 + a, pair23 + b, either + (a or b)
        if kill_at == "e3" and not c["durable"][2]:
            entry23 += 1
        for margin in TRACE_MARGINS_US:
            head, placed, disagree = segment(c["events_first"], margin, c["durable"])
            tail, _, _ = segment(c["events_resume"], margin)
            shapes[str(margin)][" ".join(head + ["K"] + tail)] += 1
        placed_total += placed
        disagree_total += disagree
    return {"kill": kill_at, "cycles": len(cycles), "unusable_cycles": broken,
            "effect_in_place_and_predecessor_record_not_durable": {
                "s2_without_record_of_s1": pair12, "s3_without_record_of_s2": pair23, "either": either},
            "s3_entered_and_record_of_s2_not_durable": entry23 if kill_at == "e3" else None,
            "completed_tasks_that_ran_again": dict(outcomes),
            "durable_state_at_kill": dict(states),
            "cycles_where_rerun_differs_from_durable_state": mismatch,
            "task_killed_in_flight": dict(in_flight),
            "records_placed_from_the_store": placed_total,
            "disagreements_between_log_and_store": disagree_total,
            "trace_shapes": {m: dict(c) for m, c in shapes.items()}}


def exp_kill(reps, forced_reps, kills, backend, dsn):
    out = {}
    for effect_kind in EFFECTS:
        for kill_at in kills:
            for storage, n in (("stock", reps), ("slow_task_writes", forced_reps)):
                for variant in VARIANTS:
                    if n <= 0:
                        continue
                    cycles = [one_kill_cycle(variant, storage, kill_at, effect_kind, backend, dsn) for _ in range(n)]
                    cell = summarize_kill(kill_at, cycles)
                    bad = [c for c in cycles if c["resume_returncode"] != 0]
                    if bad:
                        cell["first_resume_error"] = bad[0]["resume_stderr_tail"]
                    name = f"{variant}/{storage}/{kill_at}/{effect_kind}"
                    out[name] = cell
                    w = cell["effect_in_place_and_predecessor_record_not_durable"]
                    print(f"  kill  {name:40s} effect without predecessor record: {w['either']} of "
                          f"{cell['cycles'] - cell['unusable_cycles']} (s2 {w['s2_without_record_of_s1']}, "
                          f"s3 {w['s3_without_record_of_s2']})  ran again {cell['completed_tasks_that_ran_again']}  "
                          f"unusable {cell['unusable_cycles']}  rerun!=durable {cell['cycles_where_rerun_differs_from_durable_state']}",
                          flush=True)
    return out


def sha256_of(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def round_trip_ms(dsn, n=30):
    """The time of one SELECT 1 on an open connection: what one statement costs before the server does any work."""
    import psycopg
    with psycopg.connect(dsn, autocommit=True) as con:
        con.execute("SELECT 1").fetchone()
        samples = []
        for _ in range(n):
            began = time.perf_counter_ns()
            con.execute("SELECT 1").fetchone()
            samples.append((time.perf_counter_ns() - began) / 1e6)
    return {"n": n, "min": round(min(samples), 3), "p50": quantile(samples, 0.50), "max": round(max(samples), 3)}


def main():
    children = {"--order-child": (order_child, 5), "--kill-child": (kill_child, 10)}
    if len(sys.argv) > 1 and sys.argv[1] in children:
        run, arity = children[sys.argv[1]]
        return run(*sys.argv[2:2 + arity])
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--label", default="current")
    ap.add_argument("--backend", choices=("sqlite", "postgres"), default="sqlite")
    ap.add_argument("--pg-dsn", default=m182.PG_DSN_DEFAULT,
                    help="postgres only; default is PROBE_PG_DSN or the repository's local default")
    ap.add_argument("--parts", default="AB", help="any of the letters A B")
    ap.add_argument("--order-runs", type=int, default=300)
    ap.add_argument("--reps", type=int, default=100, help="kill cycles per cell with the stock store")
    ap.add_argument("--forced-reps", type=int, default=20, help="kill cycles per cell with the delayed result write")
    ap.add_argument("--kills", default=",".join(KILLS), help="kill points, any of f2,f3,e3")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    if not args.parts or set(args.parts) - set("AB"):
        sys.exit(f"FAIL: --parts takes letters from AB, got {args.parts!r}")
    kills = tuple(k for k in args.kills.split(",") if k)
    if not kills or set(kills) - set(KILLS):
        sys.exit(f"FAIL: --kills takes f2, f3, e3, got {args.kills!r}")

    checked = self_test()
    started = time.time()
    dsn, database, pg_server, pg_host, round_trip = "-", None, None, None, None
    raw = {}
    try:
        if args.backend == "postgres":
            database, dsn, pg_server, pg_host = m182.fresh_database(args.pg_dsn)
            round_trip = round_trip_ms(dsn)
            # A statement the dead client had already sent can still commit. Wait several round trips before reading.
            SETTLE["seconds"] = max(SETTLE_S, 5 * round_trip["max"] / 1000.0)
            print(f"  postgres {pg_server} at {pg_host}: one SELECT 1 takes {round_trip['p50']} ms (p50 of {round_trip['n']}); "
                  f"the store is read {SETTLE['seconds']:.2f} s after each kill", flush=True)
            setup = m182.open_store("postgres", dsn)
            m182.make_saver("postgres", setup, "stock").setup()
            setup.close()
        print(f"probe 187, label {args.label}, backend {args.backend}, parts {args.parts}: {m182.pins()}", flush=True)
        print(f"  self-test of the tie rules: {checked} of {checked} cases", flush=True)
        if "A" in args.parts:
            raw["order"] = exp_order(args.order_runs, args.backend, dsn)
        if "B" in args.parts:
            raw["kill"] = exp_kill(args.reps, args.forced_reps, kills, args.backend, dsn)
    finally:
        if database is not None:
            m182.drop_database(args.pg_dsn, database)

    recorded, loop_sha = m182.installed_loop()
    receipt = {
        "probe": "187_p23_effect_order_trace",
        "label": args.label, "parts": args.parts, "backend": args.backend,
        "postgres_server_version": pg_server, "postgres_host": pg_host,
        "postgres_round_trip_ms": round_trip,
        "seconds_between_kill_and_store_read": SETTLE["seconds"] if args.backend == "postgres" else 0,
        "sqlite_version": sqlite3.sqlite_version,
        "variants": list(VARIANTS), "effects": list(EFFECTS), "kills": list(kills),
        "margins_us": list(MARGINS_US), "trace_margins_us": list(TRACE_MARGINS_US),
        "clock": "time.perf_counter_ns, one process per segment",
        "code_reused": {"probes/182_p19_start_rule_enforced.py": sha256_of(HERE / "182_p19_start_rule_enforced.py")},
        "probe_sha256": sha256_of(THIS),
        "utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "python": platform.python_version(), "platform": platform.platform(), "cpus": os.cpu_count(),
        "pins": m182.pins(), "loop_matches_wheel_record": recorded, "loop_sha256": loop_sha,
        "reps": {"order_runs": args.order_runs, "kill": args.reps, "forced": args.forced_reps},
        "slow_write_ms": m182.SLOW_WRITE_MS, "seconds": int(time.time() - started), "raw": raw,
    }
    suffix = "" if args.backend == "sqlite" else "_postgres"
    out = Path(args.out) if args.out else (HERE.parent / "results" / "controls"
                                           / f"187_results_{args.label}{suffix}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(receipt, indent=1) + "\n")
    print(f"receipt: {out}")
    dead = [f"order/{n}" for n, cell in raw.get("order", {}).items() if cell.get("returncode") != 0]
    dead += [f"kill/{n}" for n, cell in raw.get("kill", {}).items()
             if cell["cycles"] and cell["unusable_cycles"] == cell["cycles"]]
    disagree = [f"kill/{n}" for n, cell in raw.get("kill", {}).items() if cell["disagreements_between_log_and_store"]]
    if dead:
        print("FAIL: these cells produced no usable run: " + ", ".join(dead), file=sys.stderr)
    if disagree:
        print("FAIL: the event log and the store disagree in: " + ", ".join(disagree), file=sys.stderr)
    return 1 if dead or disagree else 0


if __name__ == "__main__":
    sys.exit(main())
