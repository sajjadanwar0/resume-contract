#!/usr/bin/env python3
"""Probe 176 -- documented-path controls for the LangGraph cells.

The LangGraph crash, fork and validity verdicts in this artifact were each
measured through one call shape. This probe measures them again through the
call shape LangGraph's own documentation gives, next to the shape the earlier
probes used, so the two can be told apart. LLM-free, pure Python, SqliteSaver,
external SQLite effect ledger, every crash and every resume in its own
interpreter.

  E1 crash_resume  A completed @task after a crash, resumed two ways: by
                   passing the original input again (the call probes 118,
                   126, 128, 130, 133, 136, 137, 142 and 160 make) and by
                   passing None (the resume call the functional-API guide
                   gives). Three crash states: an exception, a SIGKILL held
                   behind a barrier until the completed task's write is
                   durable, and a SIGKILL that lands while that write is
                   still in flight. The last two are the two durable states
                   recovery determinism compares.
  E2 sync_window   SIGKILL at the first line of the next step, no barrier,
                   then the documented resume. Crossed over the API
                   (functional tasks | graph nodes), the durability mode
                   (sync | async) and the storage write latency: the stock
                   saver, put_writes delayed (the task-result record alone is
                   slow), and put and put_writes both delayed (all storage is
                   slow). Each cycle ends in one of three outcomes: the
                   completed step is not run again, it is run again, or no
                   record was durable and there is nothing to resume. The
                   stock-saver cells are a race by construction and are
                   reported as observed counts, never as a verdict. The graph
                   cells kill at the first line of the next node, which under
                   sync durability is after the checkpoint has been waited
                   for; the earlier crash point is E5.
  E3 fork_paths    A second, different answer at an interrupt, six ways:
                   Command(resume=...) twice on the raw config of the
                   interrupt checkpoint (the call probes 113, 126, 127 and
                   130 make), the same with the interrupt-keyed resume map,
                   a late Command(resume=...) on the raw config, the
                   documented fork (update_state, then resume on the config
                   it returns) with and without a state edit, and the
                   documented replay (invoke(None, config), then resume).
  E4 validity      A pydantic state schema: an invalid graph input, an
                   invalid node output at the end of the graph, and an
                   invalid node output that a following node receives.
  E5 superseding_put
                   The crash point of LangGraph issue 8039: a three-step
                   graph, SIGKILL at the entry of put() for the checkpoint
                   that follows step 2, then the documented resume. Natural
                   scheduling, and each order forced by an 80 ms delay on
                   put_writes or on put. The construction follows the
                   reproduction posted in that issue.

The probe removes every LANGCHAIN_* and LANGSMITH_* variable from its own
environment before LangGraph is imported, and its children inherit that, so
tracing can neither slow the race cells nor upload these runs; the receipt
lists the names that were removed, never their values. Children get no
terminal on stdin, and one that has not exited after two minutes is killed
and counted as child_timed_out. Progress goes to stderr: one line per
finished cell, and every 20 seconds inside a long one, with the time left.

Before measuring, the probe compares the installed langgraph/pregel/_loop.py
with the hash in the wheel's own RECORD and refuses to run on a modified
copy, unless --allow-modified-loop says the modification is the point.

Usage:
  python probes/176_p18_documented_path_controls.py --label pinned
  python probes/176_p18_documented_path_controls.py --label current --reps 100
Receipts: results/controls/176_results_<label>.json and 176_stable_<label>.json
"""
import argparse
import base64
import hashlib
import json
import os
import platform
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from collections import Counter
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, distribution, version
from pathlib import Path
from typing import List, TypedDict

TRACING_PREFIXES = ("LANGCHAIN_", "LANGSMITH_")
TRACING_SWITCHES = {"LANGCHAIN_TRACING_V2": "false", "LANGSMITH_TRACING": "false"}
TRACING_VARIABLES_REMOVED = sorted(
    name for name in os.environ
    if name.startswith(TRACING_PREFIXES) and os.environ[name] != TRACING_SWITCHES.get(name))
for _name in [name for name in os.environ if name.startswith(TRACING_PREFIXES)]:
    del os.environ[_name]
os.environ.update(TRACING_SWITCHES)

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.func import entrypoint, task
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import BaseModel

PROBE = "176_p18_documented_path_controls"
HARNESS = 2
THREAD = {"configurable": {"thread_id": "t"}}
BARRIER_TIMEOUT_S = 10.0
CHILD_TIMEOUT_S = 120
TIMED_OUT = 124
SLOW_WRITE_MS = 50
SLOW_CELL_REPS = 10
STORAGE_MODES = ("stock", "slow_task_writes", "slow_all_writes")
RACE_DELAY_S = 0.08
PUT_ORDERS = ("natural", "task_writes_delayed", "checkpoint_delayed")


def spawn(*args):
    """One child interpreter, with no terminal on stdin; it inherits the cleaned environment.

    A child that has not exited within the time limit is killed and reported
    with the return code TIMED_OUT, so one stuck cycle cannot end the run.
    """
    command = [sys.executable, os.path.abspath(__file__), *[str(a) for a in args]]
    try:
        return subprocess.run(command, capture_output=True, text=True,
                              timeout=CHILD_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(command, TIMED_OUT, "", f"no exit within {CHILD_TIMEOUT_S} s")


def clock(seconds):
    seconds = int(seconds)
    return f"{seconds // 60}m{seconds % 60:02d}s"


class Progress:
    def __init__(self, total):
        self.total, self.done = total, 0
        self.started = self.last_line = time.monotonic()

    def cycle(self, cell, index, of):
        self.done += 1
        now = time.monotonic()
        if index == of or now - self.last_line >= 20:
            self.last_line = now
            elapsed = now - self.started
            left = elapsed / self.done * (self.total - self.done)
            print(f"  [{100 * self.done // self.total:3d}%] {cell} {index}/{of}  "
                  f"{clock(elapsed)} elapsed, about {clock(left)} left", file=sys.stderr, flush=True)


def planned_cycles(reps):
    slow = min(reps, SLOW_CELL_REPS)
    crash_resume = 2 * len(CRASH_STATES)
    sync_window = 4 * (reps + (len(STORAGE_MODES) - 1) * slow)
    superseding_put = reps + (len(PUT_ORDERS) - 1) * slow
    return crash_resume + sync_window + superseding_put


def installed_loop():
    """The installed pregel loop: whether it is byte-for-byte the file the wheel recorded, and its sha256."""
    try:
        files = distribution("langgraph").files or []
        entry = next(f for f in files if str(f) == "langgraph/pregel/_loop.py")
        digest = hashlib.sha256(Path(entry.locate()).read_bytes()).digest()
        recorded = entry.hash.value == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        return recorded, digest.hex()
    except Exception:
        return None, None


def replaced_receipt(path):
    """What the receipt this run overwrites said about itself, so a re-measurement leaves a trace."""
    try:
        old = json.loads(Path(path).read_text())
        return {key: old.get(key) for key in ("utc", "host", "harness", "reps", "seconds")}
    except Exception:
        return None


def pins():
    out = {}
    for pkg in ("langgraph", "langgraph-checkpoint", "langgraph-checkpoint-sqlite", "pydantic"):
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


def durable_rows(db, table):
    """Rows in one of the checkpointer's own tables, read on a second connection."""
    con = sqlite3.connect(db, timeout=30)
    try:
        return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    except sqlite3.OperationalError:
        return 0
    finally:
        con.close()


class SlowSaver(SqliteSaver):
    """A SqliteSaver whose writes take longer, as slow storage would.

    slow_task_writes delays put_writes (the record of a completed task);
    slow_all_writes delays put (the checkpoint) as well.
    """

    mode = "stock"

    def put(self, *args, **kwargs):
        if self.mode == "slow_all_writes":
            time.sleep(SLOW_WRITE_MS / 1000.0)
        return super().put(*args, **kwargs)

    def put_writes(self, *args, **kwargs):
        time.sleep(SLOW_WRITE_MS / 1000.0)
        return super().put_writes(*args, **kwargs)


# ------------------------------------------------------- E1 / E2 child process
def child(db, ledger, api, crash, phase, resume_with, durability, storage):
    """One OS process. crash: exc | kill_barrier | kill_now. phase: first | resume."""
    connection = sqlite3.connect(db, check_same_thread=False)
    if storage == "stock":
        saver = SqliteSaver(connection)
    else:
        saver = SlowSaver(connection)
        saver.mode = storage

    def crash_point():
        if phase != "first":
            return
        if crash == "exc":
            raise RuntimeError("simulated crash in s2")
        if crash == "kill_barrier":
            deadline = time.monotonic() + BARRIER_TIMEOUT_S
            while durable_rows(db, "writes") < 1 and time.monotonic() < deadline:
                time.sleep(0.005)
            Path(ledger + ".barrier").write_text(
                "durable" if durable_rows(db, "writes") >= 1 else "timeout")
        os.kill(os.getpid(), signal.SIGKILL)

    if api == "functional":
        @task
        def s1(x: int) -> int:
            fire(ledger, "s1")
            return x + 1

        @task
        def s2(x: int) -> int:
            crash_point()
            fire(ledger, "s2")
            return x + 10

        @entrypoint(checkpointer=saver)
        def app(x: int) -> int:
            return s2(s1(x).result()).result()

        first_input = 1
    else:
        class GS(TypedDict):
            x: int

        def n1(state: GS):
            fire(ledger, "s1")
            return {"x": state["x"] + 1}

        def n2(state: GS):
            crash_point()
            fire(ledger, "s2")
            return {"x": state["x"] + 10}

        app = (StateGraph(GS).add_node("s1", n1).add_node("s2", n2)
               .add_edge(START, "s1").add_edge("s1", "s2").add_edge("s2", END)
               .compile(checkpointer=saver))
        first_input = {"x": 1}

    if phase == "first":
        try:
            app.invoke(first_input, THREAD, durability=durability)
        except RuntimeError:
            pass
        return
    argument = None if resume_with == "none" else first_input
    print(json.dumps({"result": app.invoke(argument, THREAD, durability=durability)}))


def run_child(*args):
    return spawn("--child", *args)


def one_crash_cycle(api, crash, resume_with, durability, storage):
    work = tempfile.mkdtemp(prefix="rc176_")
    try:
        db, ledger = os.path.join(work, "ckpt.sqlite"), os.path.join(work, "ledger.sqlite")
        first = run_child(db, ledger, api, crash, "first", resume_with, durability, storage)
        s1_at_crash = fired(ledger, "s1")
        write_rows = durable_rows(db, "writes")
        checkpoint_rows = durable_rows(db, "checkpoints")
        barrier = None
        if os.path.exists(ledger + ".barrier"):
            barrier = Path(ledger + ".barrier").read_text()
        resumed = run_child(db, ledger, api, crash, "resume", resume_with, durability, storage)
        return {
            "first_returncode": first.returncode,
            "barrier": barrier,
            "s1_at_crash": s1_at_crash,
            "write_rows_at_crash": write_rows,
            "checkpoint_rows_at_crash": checkpoint_rows,
            "resume_returncode": resumed.returncode,
            "resume_stdout": resumed.stdout.strip()[-120:],
            "resume_stderr_tail": resumed.stderr.strip()[-240:],
            "s1_after_resume": fired(ledger, "s1"),
            "s2_after_resume": fired(ledger, "s2"),
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


CRASH_STATES = {
    "exception": ("exc", "stock"),
    "sigkill_write_durable": ("kill_barrier", "stock"),
    "sigkill_write_lost": ("kill_now", "slow_task_writes"),
}


def exp_crash_resume(progress):
    cells = {}
    for state, (crash, storage) in CRASH_STATES.items():
        for resume_with in ("same_input", "none"):
            cells[f"{state}/{resume_with}"] = one_crash_cycle("functional", crash, resume_with, "sync", storage)
            progress.cycle("E1 crash_resume", len(cells), 2 * len(CRASH_STATES))
    return cells


def timed_out(cycle):
    return TIMED_OUT in (cycle["first_returncode"], cycle["resume_returncode"])


def outcome_of(cycle):
    if timed_out(cycle):
        return "child_timed_out"
    runs = (cycle["s1_after_resume"], cycle["s2_after_resume"])
    if runs == (1, 1):
        return "not_rerun"
    if runs == (2, 1):
        return "completed_step_rerun"
    if runs == (1, 0):
        return "nothing_to_resume"
    return f"other_s1_{runs[0]}_s2_{runs[1]}"


def exp_sync_window(reps, progress):
    cells = {}
    for api in ("functional", "graph"):
        for durability in ("sync", "async"):
            for storage in STORAGE_MODES:
                cell_reps = reps if storage == "stock" else min(reps, SLOW_CELL_REPS)
                outcomes, by_write = Counter(), Counter()
                for index in range(1, cell_reps + 1):
                    c = one_crash_cycle(api, "kill_now", "none", durability, storage)
                    progress.cycle(f"E2 {api}/{durability}/{storage}", index, cell_reps)
                    outcome = outcome_of(c)
                    outcomes[outcome] += 1
                    if api == "functional":
                        write = "durable" if c["write_rows_at_crash"] >= 1 else "lost"
                        by_write[f"task_write_{write}/{outcome}"] += 1
                    checkpoint = "durable" if c["checkpoint_rows_at_crash"] >= 1 else "absent"
                    by_write[f"any_checkpoint_{checkpoint}/{outcome}"] += 1
                cells[f"{api}/{durability}/{storage}"] = {
                    "reps": cell_reps, "outcomes": dict(sorted(outcomes.items())),
                    "by_durable_state_at_kill": dict(sorted(by_write.items()))}
    return cells


# ------------------------------------------------- E5 the superseding put
def child_superseding_put(db, ledger, phase, order):
    """One OS process: SIGKILL at put() entry for the checkpoint that follows step 2."""

    class RacingSaver(SqliteSaver):
        def put_writes(self, config, writes, task_id, task_path=""):
            if phase == "first" and order == "task_writes_delayed":
                time.sleep(RACE_DELAY_S)
            return super().put_writes(config, writes, task_id, task_path)

        def put(self, config, checkpoint, metadata, new_versions):
            if phase == "first":
                if order == "checkpoint_delayed":
                    time.sleep(RACE_DELAY_S)
                if checkpoint.get("channel_values", {}).get("sent") == 2:
                    os.kill(os.getpid(), signal.SIGKILL)
            return super().put(config, checkpoint, metadata, new_versions)

    class Sent(TypedDict):
        sent: int

    def worker(state: Sent):
        fire(ledger, f"step{state['sent'] + 1}")
        return {"sent": state["sent"] + 1}

    def route(state: Sent):
        return "worker" if state["sent"] < 3 else END

    builder = StateGraph(Sent)
    builder.add_node("worker", worker)
    builder.add_edge(START, "worker")
    builder.add_conditional_edges("worker", route)
    graph = builder.compile(checkpointer=RacingSaver(sqlite3.connect(db, check_same_thread=False)))
    graph.invoke({"sent": 0} if phase == "first" else None, THREAD, durability="sync")


def one_superseding_put_cycle(order):
    work = tempfile.mkdtemp(prefix="rc176_")
    try:
        db, ledger = os.path.join(work, "ckpt.sqlite"), os.path.join(work, "ledger.sqlite")
        first = spawn("--child-put", db, ledger, "first", order)
        write_rows = durable_rows(db, "writes")
        checkpoint_rows = durable_rows(db, "checkpoints")
        resumed = spawn("--child-put", db, ledger, "resume", order)
        return {
            "first_returncode": first.returncode,
            "write_rows_at_crash": write_rows,
            "checkpoint_rows_at_crash": checkpoint_rows,
            "resume_returncode": resumed.returncode,
            "resume_stderr_tail": resumed.stderr.strip()[-240:],
            "step_runs": [fired(ledger, f"step{n}") for n in (1, 2, 3)],
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def exp_superseding_put(reps, progress):
    names = {(1, 1, 1): "not_rerun", (1, 2, 1): "completed_step_rerun"}
    cells = {}
    for order in PUT_ORDERS:
        cell_reps = reps if order == "natural" else min(reps, SLOW_CELL_REPS)
        outcomes, killed, write_rows = Counter(), 0, Counter()
        for index in range(1, cell_reps + 1):
            c = one_superseding_put_cycle(order)
            progress.cycle(f"E5 superseding_put/{order}", index, cell_reps)
            runs = tuple(c["step_runs"])
            outcomes["child_timed_out" if timed_out(c)
                     else names.get(runs, "other_steps_" + "_".join(str(n) for n in runs))] += 1
            killed += c["first_returncode"] == -signal.SIGKILL
            write_rows[str(c["write_rows_at_crash"])] += 1
        cells[order] = {"reps": cell_reps, "killed_as_injected": killed,
                        "outcomes": dict(sorted(outcomes.items())),
                        "write_rows_at_crash": dict(sorted(write_rows.items()))}
    return cells


# ------------------------------------------------------------------ E3 forks
def interrupt_app(work):
    seen = []

    class S(TypedDict):
        value: int

    def node(state: S):
        allow = interrupt("Allow to add?")
        seen.append(allow)
        return {"value": state["value"] + (1 if allow else 0)}

    saver = SqliteSaver(sqlite3.connect(os.path.join(work, "ckpt.sqlite"), check_same_thread=False))
    app = (StateGraph(S).add_node("node", node).add_edge(START, "node")
           .add_edge("node", END).compile(checkpointer=saver))
    return app, seen


def value_of(result):
    return result.get("value") if isinstance(result, dict) else None


def pending_interrupt_id(app):
    snapshot = app.get_state(THREAD)
    found = list(getattr(snapshot, "interrupts", ()) or ())
    for pending in snapshot.tasks:
        found.extend(pending.interrupts)
    return found[0].id


def fork_raw_config_twice(work):
    """The earlier probes' shape: both answers sent to the interrupt checkpoint's own config."""
    app, seen = interrupt_app(work)
    app.invoke({"value": 0}, THREAD)
    at_interrupt = app.get_state(THREAD).config
    first = app.invoke(Command(resume=True), at_interrupt)
    second = app.invoke(Command(resume=False), at_interrupt)
    return {"first": value_of(first), "second": value_of(second), "node_saw": seen,
            "second_answer_honored": value_of(second) == 0}


def fork_raw_config_resume_map(work):
    app, seen = interrupt_app(work)
    app.invoke({"value": 0}, THREAD)
    at_interrupt = app.get_state(THREAD).config
    interrupt_id = pending_interrupt_id(app)
    first = app.invoke(Command(resume={interrupt_id: True}), at_interrupt)
    second = app.invoke(Command(resume={interrupt_id: False}), at_interrupt)
    return {"first": value_of(first), "second": value_of(second), "node_saw": seen,
            "second_answer_honored": value_of(second) == 0}


def fork_raw_config_late(work):
    app, seen = interrupt_app(work)
    app.invoke({"value": 0}, THREAD)
    at_interrupt = app.get_state(THREAD).config
    first = app.invoke(Command(resume=True), THREAD)
    second = app.invoke(Command(resume=False), at_interrupt)
    return {"first": value_of(first), "second": value_of(second), "node_saw": seen,
            "second_answer_honored": value_of(second) == 0}


def fork_documented_update_state(work):
    app, seen = interrupt_app(work)
    app.invoke({"value": 0}, THREAD)
    at_interrupt = app.get_state(THREAD).config
    first = app.invoke(Command(resume=True), THREAD)
    fork_config = app.update_state(at_interrupt, values=None)
    second = app.invoke(Command(resume=False), fork_config)
    return {"first": value_of(first), "second": value_of(second), "node_saw": seen,
            "second_answer_honored": value_of(second) == 0}


def fork_documented_update_state_edit(work):
    app, seen = interrupt_app(work)
    app.invoke({"value": 0}, THREAD)
    at_interrupt = app.get_state(THREAD).config
    first = app.invoke(Command(resume=True), THREAD)
    fork_config = app.update_state(at_interrupt, values={"value": 100})
    second = app.invoke(Command(resume=False), fork_config)
    return {"first": value_of(first), "second": value_of(second), "node_saw": seen,
            "second_answer_honored": value_of(second) == 100}


def fork_documented_replay(work):
    app, seen = interrupt_app(work)
    app.invoke({"value": 0}, THREAD)
    at_interrupt = app.get_state(THREAD).config
    first = app.invoke(Command(resume=True), THREAD)
    replay = app.invoke(None, at_interrupt)
    paused_again = isinstance(replay, dict) and "__interrupt__" in replay
    second = app.invoke(Command(resume=False), THREAD)
    return {"first": value_of(first), "replay_paused_again": paused_again,
            "second": value_of(second), "node_saw": seen,
            "second_answer_honored": value_of(second) == 0}


FORK_SHAPES = (fork_raw_config_twice, fork_raw_config_resume_map, fork_raw_config_late,
               fork_documented_update_state, fork_documented_update_state_edit,
               fork_documented_replay)


def exp_fork_paths():
    out = {}
    for shape in FORK_SHAPES:
        work = tempfile.mkdtemp(prefix="rc176_")
        try:
            out[shape.__name__] = shape(work)
        except Exception:
            out[shape.__name__] = {"error": traceback.format_exc().strip().splitlines()[-1][:240]}
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return out


# --------------------------------------------------------------- E4 validity
def exp_validity():
    class S(BaseModel):
        items: List[str] = []

    def bad(state: S):
        return {"items": state.items + [None]}

    def after(state: S):
        return {}

    def compiled(work, with_next_node):
        saver = SqliteSaver(sqlite3.connect(os.path.join(work, "ckpt.sqlite"), check_same_thread=False))
        g = StateGraph(S).add_node("bad", bad).add_edge(START, "bad")
        if with_next_node:
            g = g.add_node("after", after).add_edge("bad", "after").add_edge("after", END)
        else:
            g = g.add_edge("bad", END)
        return g.compile(checkpointer=saver)

    def has_none(values):
        items = values.get("items") if isinstance(values, dict) else getattr(values, "items", None)
        return bool(items) and None in items

    def error_name(call):
        try:
            return None, call()
        except Exception as exc:
            return type(exc).__name__, None

    out = {}
    for name, with_next, graph_input in (
            ("invalid_graph_input", False, {"items": [None]}),
            ("invalid_output_last_node", False, {"items": []}),
            ("invalid_output_then_next_node", True, {"items": []})):
        work = tempfile.mkdtemp(prefix="rc176_")
        try:
            app = compiled(work, with_next)
            invoke_error, _ = error_name(lambda: app.invoke(graph_input, THREAD))
            state_error, state_bad = error_name(lambda: has_none(app.get_state(THREAD).values))
            history_error, history_bad = error_name(
                lambda: any(has_none(s.values) for s in app.get_state_history(THREAD)))
            out[name] = {"invoke_error": invoke_error,
                         "get_state_error": state_error, "invalid_value_in_state": state_bad,
                         "get_state_history_error": history_error,
                         "invalid_value_in_history": history_bad}
        except Exception:
            out[name] = {"error": traceback.format_exc().strip().splitlines()[-1][:240]}
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return out


# ------------------------------------------------------------------- receipt
def stable_view(raw):
    e1, e2, e3, e4 = raw["crash_resume"], raw["sync_window"], raw["fork_paths"], raw["validity"]
    e5 = raw["superseding_put"]
    functional = [(k.split("/"), n) for cell, d in e2.items() if cell.startswith("functional/")
                  for k, n in d["by_durable_state_at_kill"].items() if k.startswith("task_write_")]
    return {
        "e1_s1_runs": {cell: c["s1_after_resume"] for cell, c in e1.items()},
        "e1_write_durable_at_crash": {cell: c["write_rows_at_crash"] >= 1 for cell, c in e1.items()},
        "e1_kill_barrier_states": sorted(
            {str(c["barrier"]) for cell, c in e1.items() if cell.startswith("sigkill_write_durable")}),
        "e1_same_input_reruns_completed_task": all(
            c["s1_after_resume"] == 2 for cell, c in e1.items() if cell.endswith("same_input")),
        "e1_documented_resume_reruns_durable_task": any(
            c["s1_after_resume"] != 1 for cell, c in e1.items()
            if cell.endswith("none") and not cell.startswith("sigkill_write_lost")),
        "e1_two_durable_states_recover_alike": {
            resume_with: (e1[f"sigkill_write_durable/{resume_with}"]["s1_after_resume"]
                          == e1[f"sigkill_write_lost/{resume_with}"]["s1_after_resume"])
            for resume_with in ("same_input", "none")},
        "e2_functional_durable_task_write_is_never_rerun": all(
            k[1] == "not_rerun" for k, _ in functional if k[0] == "task_write_durable"),
        "e2_functional_lost_task_write_is_never_skipped": all(
            k[1] != "not_rerun" for k, _ in functional if k[0] == "task_write_lost"),
        "e2_slow_storage_outcomes": {
            cell: sorted(d["outcomes"]) for cell, d in e2.items() if not cell.endswith("/stock")},
        "e3_second_answer_honored": {shape: r.get("second_answer_honored") for shape, r in e3.items()},
        "e4_invoke_error": {case: r.get("invoke_error") for case, r in e4.items()},
        "e4_invalid_value_in_state": {case: r.get("invalid_value_in_state") for case, r in e4.items()},
        "e4_get_state_history_error": {case: r.get("get_state_history_error") for case, r in e4.items()},
        "e5_forced_order_outcomes": {
            order: sorted(d["outcomes"]) for order, d in e5.items() if order != "natural"},
        "e5_two_orders_recover_alike": (
            sorted(e5["task_writes_delayed"]["outcomes"]) == sorted(e5["checkpoint_delayed"]["outcomes"])),
    }


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        child(*sys.argv[2:10])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "--child-put":
        child_superseding_put(*sys.argv[2:6])
        return
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True, help="goes into the receipt file name, e.g. pinned or current")
    ap.add_argument("--reps", type=int, default=50,
                    help="SIGKILL repetitions per race cell (4 in E2, 1 in E5); forced cells run 10")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parents[1] / "results" / "controls"))
    ap.add_argument("--allow-modified-loop", action="store_true",
                    help="run even when langgraph/pregel/_loop.py differs from the wheel's record")
    args = ap.parse_args()

    pristine, loop_sha256 = installed_loop()
    if pristine is not True and not args.allow_modified_loop:
        print("FAIL: langgraph/pregel/_loop.py does not match the hash in the wheel's RECORD, so this "
              "environment runs a modified LangGraph. 176_documented_path_controls.sh puts back a copy "
              "that its first version changed; any other change needs LangGraph installed again here.",
              file=sys.stderr)
        sys.exit(4)

    progress = Progress(planned_cycles(args.reps))
    print(f"  {progress.total} kill-and-resume cycles planned, {args.reps} per race cell",
          file=sys.stderr, flush=True)
    raw = {
        "crash_resume": exp_crash_resume(progress),
        "sync_window": exp_sync_window(args.reps, progress),
        "superseding_put": exp_superseding_put(args.reps, progress),
        "fork_paths": exp_fork_paths(),
        "validity": exp_validity(),
    }
    seconds = time.monotonic() - progress.started
    result = {
        "probe": PROBE,
        "harness": HARNESS,
        "host": socket.gethostname(),
        "utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "backend": "sqlite",
        "label": args.label,
        "seconds": round(seconds),
        "seconds_per_cycle": round(seconds / progress.total, 2),
        "tracing_variables_removed": TRACING_VARIABLES_REMOVED,
        "langgraph_loop_matches_wheel_record": pristine,
        "langgraph_loop_sha256": loop_sha256,
        "python": platform.python_version(),
        "cpu_count": os.cpu_count(),
        "pins": pins(),
        "reps": args.reps,
        "slow_write_ms": SLOW_WRITE_MS,
        "slow_cell_reps": SLOW_CELL_REPS,
        "race_delay_s": RACE_DELAY_S,
        "raw": raw,
        "stable": stable_view(raw),
    }
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    result["replaces"] = replaced_receipt(out / f"176_results_{args.label}.json")
    (out / f"176_results_{args.label}.json").write_text(json.dumps(result, indent=2, default=str) + "\n")
    (out / f"176_stable_{args.label}.json").write_text(json.dumps(
        {k: result[k] for k in ("probe", "host", "utc", "backend", "label", "pins", "stable")},
        indent=2, default=str) + "\n")
    print(f"wrote {out}/176_results_{args.label}.json and 176_stable_{args.label}.json", file=sys.stderr)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
