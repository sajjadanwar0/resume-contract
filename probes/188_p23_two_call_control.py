#!/usr/bin/env python3
"""Probe 188 (campaign p23): two calls on one crash state for every recovery path, 300-cycle cells, and a delayed record for DBOS.

Probe 176 showed that for LangGraph the verdict of a crash probe depends on
the call that follows the crash: invoke(None, config) resumes the run, and
passing the original input again starts a new one.  Probe 186 then measured
eight recovery paths through the documented call only.  This probe closes
three gaps that were left.  The workflow, the ledger, the kill points and the
adapters are those of probe 186, loaded from its file.

Part C, two calls.  One run is killed (k1: in s2 after its effect; k2: at the
first line of s3).  The directory that holds the store and the ledger is then
copied twice, and three new processes run:
  documented       the documented recovery call, in the original directory.
                   This is exactly a cycle of probe 186.
  documented_copy  the same call, in the first copy.
  again_copy       the call that started the run, made again on the same
                   store and the same identity, in the second copy.  This is
                   what an application does that simply runs its program
                   again.
documented and documented_copy must agree in every cycle.  If they do not,
copying changed the crash state and the again_copy arm says nothing; the
receipt counts the disagreements and the probe fails on any.
The receipt then holds, per kill point, the outcomes of each call and the
number of cycles in which the two calls left different effect counts.

Part K, more cycles.  The k2 cells of probe 186 (stock store, and each slow
store the adapter has) at --keep-reps cycles, default 300, run by probe 186's
own code.  A cell in which no completed step ran again in 300 cycles bounds
the rate below one per cent with 95 per cent confidence; 30 cycles bound it
below ten per cent.

Part D, DBOS with a delayed record (--framework dbos only).  DBOS records
the output of a step in its system database.  Here every such write is
delayed by --slow-ms (SystemDatabase.record_operation_result sleeps first, a
run-time wrapper; nothing on disk is changed).  Each delayed write appends one
line to a marker file.  The run is killed at k2 and recovered through the
documented path.  If DBOS waits for the record before the next step starts,
the marker file has two lines at the kill, for s1 and s2, and no completed
step runs again.

Predictions, written on 1 January 2027 before the first run on the author's host:
  Q7  again_copy runs every completed step again on langgraph-graph,
      langgraph-functional, langgraph-functional-async, crewai-flow and
      llamaindex, at both kill points.
  Q8  dbos: both calls leave the same counts, because the workflow ID makes
      the second start attach to the recovered run.
  Q9  autogen: both calls leave the same counts, because nothing is saved
      inside a run and the documented recovery is to run again.
  Q10 pydantic-graph: the documented call refuses (probe 186) and the second
      start runs every step again.
  Q11 Part K: langgraph-graph, crewai-flow (current release), llamaindex with
      the blocking save, and dbos keep every completed step at one run in all
      300 cycles of every k2 cell.  langgraph-functional does not.
  Q12 Part D: two marker lines at every kill, and no completed step runs
      again.
The receipt reports each outcome whether or not it matches.

The predictions were written before any run.  Small runs in a development
container followed (3 or 4 cycles per cell; langgraph 1.3.6, crewai 1.15.56,
llama-index-workflows 2.26.1, pydantic-graph 1.107.1, autogen 0.7.5, dbos
2.27.0 and 3.9.0).  The probe ran end to end on all eight paths.  documented
and documented_copy agreed in every cycle.  Q7 to Q10 and Q12 held there.
Q11 needs the 300 cycles and was not run.  The container is not the
measurement; the author's host is.

Usage (one framework per run, in an environment that has it installed)
  python probes/188_p23_two_call_control.py --framework dbos --label current
  --parts takes any of the letters C K D (default CK, and D too for dbos).
Receipt: results/controls/188_results_<framework>_<label>.json
"""
import argparse
import hashlib
import importlib.util
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
THIS = str(Path(__file__).resolve())
ARMS = (("documented", "resume"), ("documented_copy", "resume"), ("again_copy", "first"))
CONTROL_KILLS = ("k1", "k2")
DELAYED = "dbos-delayed"


def load(name, filename):
    path = HERE / filename
    if not path.is_file():
        sys.exit(f"FAIL: {path} not found; this probe runs the code of that file")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


m186 = load("rc186", "186_p22_cross_framework_kill.py")


# ------------------------------------------------------------------ children
def dbos_delayed(ctx, phase):
    """Probe 186's DBOS adapter with every step-record write delayed. One marker line per delayed write."""
    from dbos import _sys_db

    original = _sys_db.SystemDatabase.record_operation_result
    delay = m186.slow_seconds(ctx, "step_record")

    def record_operation_result(self, *args, **kwargs):
        if delay:
            time.sleep(delay)
            fd = os.open(ctx["store"] + ".delayed", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                os.write(fd, b"delayed\n")
            finally:
                os.close(fd)
        return original(self, *args, **kwargs)

    _sys_db.SystemDatabase.record_operation_result = record_operation_result
    m186.dbos(ctx, phase)


def child(framework, phase, ctx_json):
    ctx = json.loads(ctx_json)
    if framework == DELAYED:
        return dbos_delayed(ctx, phase)
    m186.ADAPTERS[framework]["run"](ctx, phase)


def spawn(framework, phase, ctx):
    """Probe 186's spawn, with this file as the child."""
    command = [sys.executable, THIS, "--child", framework, phase, json.dumps(ctx)]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=m186.CHILD_TIMEOUT_S,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {"returncode": None, "status": "no_exit", "stderr": f"no exit within {m186.CHILD_TIMEOUT_S} s"}
    payload = {}
    for line in proc.stdout.splitlines():
        if line.startswith('{"status"'):
            try:
                payload = json.loads(line)
            except ValueError:
                pass
    payload["returncode"] = proc.returncode
    if "status" not in payload:
        payload["status"] = "killed" if proc.returncode == -signal.SIGKILL else "no_status"
        payload["stderr"] = proc.stderr.strip()[-400:]
    return payload


def context(directory, kill, slow_kind=None, slow_ms=0):
    return {"ledger": os.path.join(directory, "ledger.sqlite"), "store": os.path.join(directory, "store"),
            "kill": kill, "slow_kind": slow_kind, "slow_ms": slow_ms if slow_kind else 0}


def outcome(final, status):
    return "s1={} s2={} s3={} resume={}".format(*final, status)


# ------------------------------------------------------------ Part C: two calls
def control_cycle(framework, kill):
    work = tempfile.mkdtemp(prefix="rc188c_")
    try:
        where = {"documented": os.path.join(work, "original")}
        os.mkdir(where["documented"])
        ctx = context(where["documented"], kill)
        m186.ledger_open(ctx["ledger"]).close()
        first = spawn(framework, "first", ctx)
        at_kill = m186.ledger_counts(ctx["ledger"])
        out = {"first": first, "ledger_at_kill": at_kill,
               "usable": first["returncode"] == -signal.SIGKILL and at_kill == [1, 1, 0], "arms": {}}
        if not out["usable"]:
            return out
        for arm in ("documented_copy", "again_copy"):
            where[arm] = os.path.join(work, arm)
            shutil.copytree(where["documented"], where[arm])
        for arm, phase in ARMS:
            arm_ctx = context(where[arm], "none")
            result = spawn(framework, phase, arm_ctx)
            out["arms"][arm] = {"status": result["status"], "final": m186.ledger_counts(arm_ctx["ledger"]),
                                "detail": {k: v for k, v in result.items() if k not in ("returncode", "status")}}
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)


def control_cell(framework, kill, reps):
    outcomes = {arm: Counter() for arm, _ in ARMS}
    labels = {arm: Counter() for arm, _ in ARMS}
    examples = {arm: {} for arm, _ in ARMS}
    unusable, copy_differs, calls_differ, again_reruns_completed = [], 0, 0, 0
    completed = (0,) if kill == "k1" else (0, 1)
    for _ in range(reps):
        c = control_cycle(framework, kill)
        if not c["usable"]:
            unusable.append({"first": c["first"], "ledger_at_kill": c["ledger_at_kill"]})
            continue
        for arm, _ in ARMS:
            a = c["arms"][arm]
            key = outcome(a["final"], a["status"])
            outcomes[arm][key] += 1
            for label in m186.classify(kill, a["final"], a["status"]):
                labels[arm][label] += 1
            examples[arm].setdefault(key, a["detail"])
        doc, copy, again = (c["arms"][arm] for arm, _ in ARMS)
        if (doc["final"], doc["status"]) != (copy["final"], copy["status"]):
            copy_differs += 1
        if copy["final"] != again["final"]:
            calls_differ += 1
        if any(again["final"][i] > 1 for i in completed):
            again_reruns_completed += 1
    return {"kill": kill, "cycles": reps, "usable": reps - len(unusable),
            "outcomes": {arm: dict(c) for arm, c in outcomes.items()},
            "labels": {arm: dict(c) for arm, c in labels.items()},
            "cycles_where_the_copy_changed_the_documented_outcome": copy_differs,
            "cycles_where_the_two_calls_left_different_effect_counts": calls_differ,
            "cycles_where_the_second_start_ran_a_completed_step_again": again_reruns_completed,
            "examples": examples, "unusable_examples": unusable[:3]}


# ------------------------------------------------------- Part D: DBOS, delayed
def delayed_cycle(kill, slow_ms):
    work = tempfile.mkdtemp(prefix="rc188d_")
    try:
        ctx = context(work, kill, "step_record", slow_ms)
        m186.ledger_open(ctx["ledger"]).close()
        first = spawn(DELAYED, "first", ctx)
        at_kill = m186.ledger_counts(ctx["ledger"])
        try:
            delayed_writes = Path(ctx["store"] + ".delayed").read_text().count("delayed")
        except FileNotFoundError:
            delayed_writes = 0
        out = {"first": first, "ledger_at_kill": at_kill, "delayed_writes_at_kill": delayed_writes,
               "usable": first["returncode"] == -signal.SIGKILL and at_kill == [1, 1, 0]}
        if out["usable"]:
            resume = spawn(DELAYED, "resume", context(work, "none"))
            out["resume_status"] = resume["status"]
            out["resume"] = {k: v for k, v in resume.items() if k != "returncode"}
            out["final"] = m186.ledger_counts(ctx["ledger"])
        return out
    finally:
        shutil.rmtree(work, ignore_errors=True)


def delayed_cell(kill, reps, slow_ms):
    outcomes, labels, markers, unusable, examples = Counter(), Counter(), Counter(), [], {}
    for _ in range(reps):
        c = delayed_cycle(kill, slow_ms)
        if not c["usable"]:
            unusable.append({"first": c["first"], "ledger_at_kill": c["ledger_at_kill"]})
            continue
        key = outcome(c["final"], c["resume_status"])
        outcomes[key] += 1
        markers[str(c["delayed_writes_at_kill"])] += 1
        for label in m186.classify(kill, c["final"], c["resume_status"]):
            labels[label] += 1
        examples.setdefault(key, c["resume"])
    return {"kill": kill, "slow_kind": "step_record", "slow_ms": slow_ms, "cycles": reps,
            "usable": reps - len(unusable), "outcomes": dict(outcomes), "labels": dict(labels),
            "delayed_writes_at_kill": dict(markers), "resume_examples": examples,
            "unusable_examples": unusable[:3]}


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        return child(*sys.argv[2:5])
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--framework", required=True, choices=sorted(m186.ADAPTERS))
    ap.add_argument("--label", default="current")
    ap.add_argument("--parts", default=None, help="any of the letters C K D; default CK, and D too for dbos")
    ap.add_argument("--reps", type=int, default=30, help="cycles per kill point in Part C")
    ap.add_argument("--keep-reps", type=int, default=300, help="cycles per k2 cell in Part K")
    ap.add_argument("--delay-reps", type=int, default=100, help="cycles of the delayed-record cell in Part D")
    ap.add_argument("--slow-ms", type=int, default=50)
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    parts = args.parts if args.parts is not None else ("CKD" if args.framework == "dbos" else "CK")
    if not parts or set(parts) - set("CKD"):
        sys.exit(f"FAIL: --parts takes letters from CKD, got {parts!r}")
    if "D" in parts and args.framework != "dbos":
        sys.exit("FAIL: Part D is the DBOS cell; use --framework dbos")
    adapter = m186.ADAPTERS[args.framework]
    versions = m186.pins(adapter["dists"])
    receipt = {
        "probe": "188_p23_two_call_control", "framework": args.framework, "label": args.label, "parts": parts,
        "pins": versions, "python": platform.python_version(), "platform": platform.platform(),
        "cpus": os.cpu_count(), "utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "documented_path": {k: adapter[k] for k in ("documented", "promise", "recovery")},
        "second_start": "the first-run call of probe 186's adapter, in a new process, on a copy of the crash state",
        "code_reused": {"probes/186_p22_cross_framework_kill.py":
                        hashlib.sha256((HERE / "186_p22_cross_framework_kill.py").read_bytes()).hexdigest()},
        "probe_sha256": hashlib.sha256(Path(THIS).read_bytes()).hexdigest(),
        "reps": {"control": args.reps, "keep": args.keep_reps, "delayed": args.delay_reps},
        "slow_ms": args.slow_ms,
    }
    print(f"probe 188, {args.framework}, label {args.label}, parts {parts}: {versions}", flush=True)
    if versions[adapter["dists"][0]] is None:
        sys.exit(f"FAIL: {adapter['dists'][0]} is not installed in {sys.executable}")
    available, why = adapter.get("available", lambda: (True, None))()
    receipt["recovery_api_present"] = available
    failures = []
    if not available:
        receipt["recovery_api_absent_because"] = why
        print(f"  the documented recovery API is not in this release: {why}")
    else:
        started = time.time()
        if "C" in parts:
            receipt["two_calls"] = []
            for kill in CONTROL_KILLS:
                cell = control_cell(args.framework, kill, args.reps)
                receipt["two_calls"].append(cell)
                print(f"  two calls {kill}  usable {cell['usable']}/{cell['cycles']}  "
                      f"copy changed the outcome in {cell['cycles_where_the_copy_changed_the_documented_outcome']}, "
                      f"calls differ in {cell['cycles_where_the_two_calls_left_different_effect_counts']}")
                for arm, _ in ARMS:
                    print(f"    {arm:16s} {cell['outcomes'][arm]}", flush=True)
                if cell["usable"] == 0:
                    failures.append(f"two calls {kill}: no usable cycle")
                if cell["cycles_where_the_copy_changed_the_documented_outcome"]:
                    failures.append(f"two calls {kill}: the copy changed the documented outcome")
        if "K" in parts:
            receipt["keep"] = []
            kinds = [None] + (list(adapter["slow_kinds"]) if args.slow_ms > 0 else [])
            for slow_kind in kinds:
                cell = m186.run_cell(args.framework, "k2", args.keep_reps, slow_kind, args.slow_ms)
                receipt["keep"].append(cell)
                name = "k2" + (f" slow {slow_kind}" if slow_kind else "")
                print(f"  keep {name:22s} usable {cell['usable']}/{cell['cycles']}  outcomes {cell['outcomes']}", flush=True)
                if cell["usable"] == 0:
                    failures.append(f"keep {name}: no usable cycle")
        if "D" in parts:
            cell = delayed_cell("k2", args.delay_reps, args.slow_ms)
            receipt["dbos_delayed_record"] = cell
            print(f"  delayed record k2  usable {cell['usable']}/{cell['cycles']}  outcomes {cell['outcomes']}  "
                  f"delayed writes at the kill {cell['delayed_writes_at_kill']}", flush=True)
            if cell["usable"] == 0:
                failures.append("delayed record: no usable cycle")
            if set(cell["delayed_writes_at_kill"]) == {"0"}:
                failures.append("delayed record: no write was delayed, so the wrapper is not on the path DBOS takes")
        receipt["seconds"] = int(time.time() - started)
    out = Path(args.out) if args.out else (HERE.parent / "results" / "controls"
                                           / f"188_results_{args.framework}_{args.label}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(receipt, indent=1) + "\n")
    print(f"receipt: {out}")
    for line in failures:
        print(f"FAIL: {line}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
