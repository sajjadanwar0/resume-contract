#!/usr/bin/env python3
"""Probe 178 -- which on_events subscription makes a CrewAI restore re-run a completed method.

Probe 115b (July 2026) measured the re-run under on_events=["*"] only. This probe
scopes that result. A flow with two steps runs under a CheckpointConfig. Step one
completes. Step two raises, which stands in for a crash. A fresh process then
resumes from the newest checkpoint that records step one as completed, through
both documented calls:

    TwoStep.from_checkpoint(CheckpointConfig(restore_from=path)).kickoff()
    TwoStep().kickoff(from_checkpoint=CheckpointConfig(restore_from=path))

Part 1 (trigger): for four on_events values and both calls, --reps cycles each.
Recorded per cell: how often step one ran again, how many checkpoints the load
itself wrote, and the call chain that overwrote checkpoint_completed_methods.

Part 2 (first-run race): --race first runs under ["method_execution_finished"].
Recorded: how many left no checkpoint file, and how many of those printed the
"dictionary changed size during iteration" panic.

Every first run and every resume runs in its own interpreter with no terminal.
No model call. Telemetry and tracing are switched off. Progress goes to stderr.
A first run that leaves no usable checkpoint is counted and repeated, up to
eight times per cycle.

Usage:
  python probes/178_p18_crewai_restore_trigger.py --label pinned
  python probes/178_p18_crewai_restore_trigger.py --label current
Receipt: results/controls/178_results_<label>.json
"""
import argparse
import json
import os
import platform
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path

SWITCHES = {
    "CREWAI_DISABLE_TELEMETRY": "true",
    "CREWAI_DISABLE_TRACKING": "true",
    "OTEL_SDK_DISABLED": "true",
    "CREWAI_TRACING_ENABLED": "false",
    "CREWAI_TESTING": "true",
}
os.environ.update(SWITCHES)

from crewai import CheckpointConfig
from crewai.flow.flow import Flow, listen, start
from pydantic import BaseModel

HARNESS = 1
CASES = {
    "default": None,
    "method_execution_finished": ["method_execution_finished"],
    "method_execution_finished+flow_created": ["method_execution_finished", "flow_created"],
    "wildcard": ["*"],
}
CALLS = ("from_checkpoint_then_kickoff", "kickoff_from_checkpoint")
PANIC = "dictionary changed size during iteration"
FIRST_RUN_TRIES = 8
CHILD_SECONDS = 180
RUNS = {"step_one": 0}
CRASH = {"armed": False}
MARK = "RESULT:"


class State(BaseModel):
    counter: int = 0


class TwoStep(Flow[State]):
    @start()
    def step_one(self):
        RUNS["step_one"] += 1
        self.state.counter += 1

    @listen(step_one)
    def step_two(self):
        if CRASH["armed"]:
            raise RuntimeError("stand-in for a crash in step two")
        self.state.counter += 10


def files(location):
    return sorted(Path(location).glob("**/*.json"), key=lambda p: (p.stat().st_mtime_ns, p.name))


def settle(location):
    """Checkpoint handlers may run on worker threads: wait until no new file has appeared for 1.5 s."""
    try:
        from crewai.events.event_bus import crewai_event_bus
        crewai_event_bus.flush(timeout=30.0)
    except Exception:
        pass
    seen, quiet_since, deadline = -1, time.monotonic(), time.monotonic() + 20
    while time.monotonic() < deadline:
        count = len(files(location))
        if count != seen:
            seen, quiet_since = count, time.monotonic()
        elif time.monotonic() - quiet_since >= 1.5:
            break
        time.sleep(0.25)


def first_run(location, case):
    events = CASES[case]
    config = CheckpointConfig(location=location) if events is None else CheckpointConfig(location=location, on_events=events)
    CRASH["armed"] = True
    try:
        TwoStep(checkpoint=config).kickoff()
    except Exception:
        pass
    settle(location)
    return {}


def resume(checkpoint, location, call):
    import crewai.state.runtime as runtime

    overwrites, original = [], runtime._sync_checkpoint_fields

    def traced(entity, *args, **kwargs):
        before = getattr(entity, "checkpoint_completed_methods", None)
        result = original(entity, *args, **kwargs)
        after = getattr(entity, "checkpoint_completed_methods", None)
        if isinstance(entity, Flow) and before and not after:
            frames = [f for f in traceback.extract_stack()[:-1] if "crewai" in f.filename and "178_p18" not in f.filename]
            overwrites.append(" > ".join(f"{f.name} ({Path(f.filename).name}:{f.lineno})" for f in frames[-8:]))
        return result

    runtime._sync_checkpoint_fields = traced
    config = CheckpointConfig(restore_from=checkpoint)
    written_by_load = None
    if call == CALLS[0]:
        before = len(files(location))
        flow = TwoStep.from_checkpoint(config)
        settle(location)
        written_by_load = len(files(location)) - before
        flow.kickoff()
    else:
        TwoStep().kickoff(from_checkpoint=config)
    settle(location)
    return {"step_one_ran_again": RUNS["step_one"] > 0, "written_by_load": written_by_load,
            "overwrite": overwrites[:1]}


def child(argv):
    try:
        out = first_run(argv[1], argv[2]) if argv[0] == "first" else resume(argv[1], argv[2], argv[3])
    except Exception as exc:
        out = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    print(f"\n{MARK}{json.dumps(out)}", flush=True)
    os._exit(0)


def run(*args):
    """One child interpreter, no terminal. Returns (result, stderr)."""
    try:
        proc = subprocess.run([sys.executable, os.path.abspath(__file__), "--child", *map(str, args)],
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=CHILD_SECONDS)
    except subprocess.TimeoutExpired:
        return {"error": "child_timed_out"}, ""
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith(MARK):
            return json.loads(line[len(MARK):]), proc.stderr
    return {"error": proc.stderr.strip()[-300:] or "no result line"}, proc.stderr


def records_step_one(path):
    try:
        body = json.loads(path.read_text())
    except Exception:
        return False
    return any("step_one" in (entity.get("checkpoint_completed_methods") or []) for entity in body.get("entities") or [])


def say(text):
    print(text, file=sys.stderr, flush=True)


def trigger_cell(case, call, reps):
    cell = {"cycles": 0, "step_one_ran_again": 0, "step_one_not_run_again": 0, "no_usable_checkpoint": 0,
            "errors": [], "first_runs": 0, "first_runs_without_usable_checkpoint": 0,
            "checkpoints_after_first_run": [], "written_by_load": [], "overwrite_chains": []}
    for rep in range(reps):
        usable, location = [], None
        tries = 1 if case == "default" else FIRST_RUN_TRIES
        for _ in range(tries):
            location = tempfile.mkdtemp(prefix="rc178_")
            run("first", location, case)
            cell["first_runs"] += 1
            written = files(location)
            usable = [p for p in written if records_step_one(p)]
            if usable:
                cell["checkpoints_after_first_run"].append(len(written))
                break
            cell["first_runs_without_usable_checkpoint"] += 1
        cell["cycles"] += 1
        if not usable:
            cell["no_usable_checkpoint"] += 1
            continue
        out, _ = run("resume", usable[-1], location, call)
        if "error" in out:
            cell["errors"].append(out["error"][:200])
            continue
        cell["step_one_ran_again" if out["step_one_ran_again"] else "step_one_not_run_again"] += 1
        if out["written_by_load"] is not None:
            cell["written_by_load"].append(out["written_by_load"])
        for chain in out["overwrite"]:
            if chain not in cell["overwrite_chains"]:
                cell["overwrite_chains"].append(chain)
    return cell


def race(count):
    out = {"first_runs": 0, "no_checkpoint_file": 0, "of_those_with_panic": 0, "of_those_without_panic": 0,
           "panic_text": PANIC, "other_stderr_tails": []}
    for n in range(count):
        location = tempfile.mkdtemp(prefix="rc178_race_")
        _, stderr = run("first", location, "method_execution_finished")
        out["first_runs"] += 1
        if not files(location):
            out["no_checkpoint_file"] += 1
            if PANIC in stderr:
                out["of_those_with_panic"] += 1
            else:
                out["of_those_without_panic"] += 1
                if len(out["other_stderr_tails"]) < 3:
                    out["other_stderr_tails"].append(stderr.strip()[-300:])
        if (n + 1) % 10 == 0:
            say(f"  race: {n + 1}/{count} first runs, {out['no_checkpoint_file']} without a checkpoint")
    return out


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        child(sys.argv[2:])
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True, help="pinned | current (goes into the receipt file name)")
    ap.add_argument("--reps", type=int, default=20, help="cycles per on_events value and resume call")
    ap.add_argument("--race", type=int, default=100, help="first runs for the checkpoint-write race count")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parents[1] / "results" / "controls"))
    args = ap.parse_args()
    started = time.monotonic()
    result = {
        "probe": "178_p18_crewai_restore_trigger", "harness": HARNESS, "label": args.label,
        "crewai_version": version("crewai"), "python": sys.version.split()[0],
        "platform": platform.platform(), "host": socket.gethostname(), "cpus": os.cpu_count(),
        "utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "reps": args.reps, "race_first_runs": args.race, "switches": SWITCHES,
        "on_events": CASES, "trigger": {}, "race": None,
    }
    say(f"probe 178, crewai {result['crewai_version']}, {args.reps} cycles per cell, {args.race} race runs")
    for case in CASES:
        result["trigger"][case] = {}
        for call in CALLS:
            t = time.monotonic()
            cell = trigger_cell(case, call, args.reps)
            result["trigger"][case][call] = cell
            say(f"  {case:40s} {call:30s} re-run {cell['step_one_ran_again']}/{cell['cycles']}, "
                f"not re-run {cell['step_one_not_run_again']}, no usable checkpoint {cell['no_usable_checkpoint']}, "
                f"errors {len(cell['errors'])}  ({time.monotonic() - t:.0f} s)")
    result["race"] = race(args.race)
    result["seconds"] = round(time.monotonic() - started, 1)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"178_results_{args.label}.json"
    target.write_text(json.dumps(result, indent=2) + "\n")
    say(f"wrote {target}")
    print(f"crewai {result['crewai_version']}: step one ran again (cycles of {args.reps})")
    for case in CASES:
        cells = [result["trigger"][case][call] for call in CALLS]
        print(f"  {case:40s} " + "   ".join(f"{c['step_one_ran_again']}/{c['cycles']}" for c in cells)
              + f"   no usable checkpoint {sum(c['no_usable_checkpoint'] for c in cells)}")
    r = result["race"]
    print(f"  first runs that left no checkpoint: {r['no_checkpoint_file']}/{r['first_runs']} "
          f"({r['of_those_with_panic']} with the panic)")


if __name__ == "__main__":
    main()
