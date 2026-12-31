#!/usr/bin/env python3
"""Probe 177 -- event-configuration controls for the CrewAI checkpoint-restore cell.

Probe 115b measures Flow.from_checkpoint + kickoff() on checkpoints written
with on_events=["*"] and restores the newest file. This probe repeats the same
two-method flow under three event configurations (the library default, the
single event the checkpointing guide uses for flows, and the wildcard) and,
for every checkpoint file each configuration writes, records:

  file     what the file itself holds (trigger, completed methods, counter);
  load     what RuntimeState.from_checkpoint hands back for that file, read
           when the call returns and again once the event handlers it set
           off have finished, and whether loading wrote a new checkpoint;
  restore  what Flow.from_checkpoint + kickoff() then executes.

A fourth step takes one wildcard-written file that records the first method
as completed, rewrites only the on_events list stored inside it, and loads
each variant, to find which subscription makes the load drop what the file
holds. The first run, every load and every restore each run in their own
interpreter. LLM-free, pure Python, exception-based crash in the second method.

CrewAI's telemetry, tracing and first-run trace prompt are switched off for
the probe and its children, and children get no terminal on stdin: on a
terminal that prompt waits 20 seconds for an answer nobody can see. In the
1.15.2 and 1.15.54 sources each of the five switches is read only by the
telemetry and tracing modules. A child that gives no result within the time
limit is recorded as an error and the probe moves on. Progress goes to
stderr, one line per child with its duration.

Usage:
  python probes/177_p18_crewai_event_config_controls.py --label pinned
  python probes/177_p18_crewai_event_config_controls.py --label current
Receipts: results/controls/177_results_<label>.json and 177_stable_<label>.json
"""
import argparse
import json
import os
import platform
import shutil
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

PROBE = "177_p18_crewai_event_config_controls"
HARNESS = 2
MARK = "RC177_JSON:"
CHILD_TIMEOUT_S = 120
SETTLE_S = 1.0
EFFECTS = {"s1": 0, "s2": 0}
CRASH = {"armed": False}
CONFIGS = {
    "library_default": None,
    "method_execution_finished": ["method_execution_finished"],
    "wildcard": ["*"],
}
SUBSCRIPTIONS = (["flow_created"], ["flow_started"], ["method_execution_started"],
                 ["method_execution_finished"], ["*"])


class State(BaseModel):
    id: str = ""
    counter: int = 0


class TwoStep(Flow[State]):
    @start()
    def s1(self):
        EFFECTS["s1"] += 1
        self.state.counter += 1

    @listen(s1)
    def s2(self):
        if CRASH["armed"]:
            CRASH["armed"] = False
            raise RuntimeError("simulated crash in s2")
        EFFECTS["s2"] += 1
        self.state.counter += 10


# ------------------------------------------------------------ child processes
def settle_event_handlers():
    """Let handlers the event bus runs on worker threads finish before anything is read."""
    try:
        from crewai.events.event_bus import crewai_event_bus
        crewai_event_bus.flush(timeout=30.0)
    except Exception:
        pass
    time.sleep(SETTLE_S)


def child_first(location, config_name):
    events = CONFIGS[config_name]
    config = (CheckpointConfig(location=location) if events is None
              else CheckpointConfig(location=location, on_events=events))
    CRASH["armed"] = True
    try:
        TwoStep(checkpoint=config).kickoff()
        outcome = "completed"
    except Exception as exc:
        outcome = type(exc).__name__
    settle_event_handlers()
    return {"first_run": outcome, "s1_runs": EFFECTS["s1"]}


def child_load(checkpoint):
    import crewai.state.runtime as runtime

    calls = []
    original = getattr(runtime, "_sync_checkpoint_fields", None)
    if original is not None:
        def traced(entity, *args, **kwargs):
            before = getattr(entity, "checkpoint_completed_methods", None)
            result = original(entity, *args, **kwargs)
            after = getattr(entity, "checkpoint_completed_methods", None)
            if isinstance(entity, Flow):
                frames = traceback.extract_stack()[-8:-1]
                calls.append({
                    "completed_before": sorted(before) if before else None,
                    "completed_after": sorted(after) if after else None,
                    "stack": [f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in reversed(frames)]})
            return result
        runtime._sync_checkpoint_fields = traced
    state = runtime.RuntimeState.from_checkpoint(
        CheckpointConfig(restore_from=checkpoint), context={"from_checkpoint": True})
    flows = [e for e in state.root if isinstance(e, Flow)]
    entity = flows[0] if flows else None

    def held():
        completed = getattr(entity, "checkpoint_completed_methods", None)
        stored_state = getattr(entity, "checkpoint_state", None) or {}
        return sorted(completed) if completed else None, stored_state.get("counter")

    at_return = held()
    settle_event_handlers()
    completed, counter = held()
    return {"loaded_completed_at_return": at_return[0], "loaded_counter_at_return": at_return[1],
            "loaded_completed": completed, "loaded_counter": counter,
            "field_sync_calls_during_load": calls}


def child_restore(checkpoint):
    restored = TwoStep.from_checkpoint(CheckpointConfig(restore_from=checkpoint))
    before = {"completed": sorted(str(m) for m in restored._completed_methods),
              "counter": restored.state.counter}
    restored.kickoff()
    out = {"before_kickoff": before, "s1_runs_on_restore": EFFECTS["s1"],
           "s2_runs_on_restore": EFFECTS["s2"], "counter_after_restore": restored.state.counter}
    settle_event_handlers()
    return out


def child_main(argv):
    mode = argv[0]
    try:
        if mode == "first":
            out = child_first(argv[1], argv[2])
        elif mode == "load":
            out = child_load(argv[1])
        else:
            out = child_restore(argv[1])
    except Exception as exc:
        out = {"error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    sys.stdout.flush()
    print(f"\n{MARK}{json.dumps(out, default=str)}", flush=True)
    os._exit(0)


def run_child(what, *args):
    """One child interpreter, no terminal on stdin; reports what it did and how long it took."""
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [sys.executable, os.path.abspath(__file__), "--child", *[str(a) for a in args]],
            capture_output=True, text=True, timeout=CHILD_TIMEOUT_S, stdin=subprocess.DEVNULL)
        out = next((json.loads(line[len(MARK):]) for line in reversed(proc.stdout.splitlines())
                    if line.startswith(MARK)), None)
        if out is None:
            out = {"error": f"no result line; returncode {proc.returncode}; {proc.stderr.strip()[-200:]}"}
    except subprocess.TimeoutExpired:
        out = {"error": f"no result within {CHILD_TIMEOUT_S} s"}
    out["seconds"] = round(time.monotonic() - started, 1)
    flag = "  ERROR " + out["error"][:80] if "error" in out else ""
    print(f"  {what}  {out['seconds']} s{flag}", file=sys.stderr, flush=True)
    return out


# ------------------------------------------------------------------ the study
def checkpoint_files(location):
    return sorted(Path(location).glob("**/*.json"), key=lambda p: (p.stat().st_mtime_ns, p.name))


def flow_entity(body):
    for entity in body.get("entities") or []:
        if "checkpoint_completed_methods" in entity or "checkpoint_state" in entity:
            return entity
    return {}


def file_facts(path):
    body = json.loads(Path(path).read_text())
    entity = flow_entity(body)
    completed = entity.get("checkpoint_completed_methods")
    return {"trigger": body.get("trigger"),
            "file_completed": sorted(completed) if completed else None,
            "file_counter": (entity.get("checkpoint_state") or {}).get("counter"),
            "file_on_events": (entity.get("checkpoint") or {}).get("on_events")}


def run_config(root, config_name):
    location = Path(root) / config_name
    location.mkdir(parents=True)
    first = run_child(f"{config_name}: first run", "first", location, config_name)
    files = checkpoint_files(location)
    rows = []
    for number, path in enumerate(files, start=1):
        row = file_facts(path)
        count_before = len(checkpoint_files(location))
        row["load"] = run_child(f"{config_name}: load {number}/{len(files)}", "load", path)
        new_files = checkpoint_files(location)[count_before:]
        row["checkpoints_written_by_load"] = [file_facts(p)["trigger"] for p in new_files]
        row["restore"] = run_child(f"{config_name}: restore {number}/{len(files)}", "restore", path)
        rows.append(row)
    return {"first": first, "checkpoints_written": len(files), "files": rows}, files


def run_subscription_matrix(root, wildcard_files):
    source = next((p for p in wildcard_files if file_facts(p)["file_completed"]), None)
    if source is None:
        return {"error": "the wildcard run wrote no checkpoint that records a completed method"}
    out = {"source_trigger": file_facts(source)["trigger"], "variants": {}}
    for events in SUBSCRIPTIONS:
        body = json.loads(source.read_text())
        for entity in body.get("entities") or []:
            if isinstance(entity.get("checkpoint"), dict):
                entity["checkpoint"]["on_events"] = events
                entity["checkpoint"]["location"] = str(Path(root) / "matrix_out")
        variant = Path(root) / f"matrix_{'_'.join(events).replace('*', 'wildcard')}.json"
        variant.write_text(json.dumps(body))
        out["variants"][",".join(events)] = run_child(
            f"subscription {','.join(events)}: load", "load", variant)
    return out


def stable_view(raw):
    out = {"configs": {}}
    for name, result in raw["configs"].items():
        recorded = [r for r in result["files"] if r["file_completed"]]
        out["configs"][name] = {
            "first_run": result["first"].get("first_run"),
            "checkpoints_written": result["checkpoints_written"],
            "load_keeps_completed_methods": (
                all(r["load"].get("loaded_completed") == r["file_completed"] for r in recorded)
                if recorded else None),
            "load_writes_a_checkpoint": (
                any(r["checkpoints_written_by_load"] for r in recorded) if recorded else None),
            "restore_reruns_completed_method": (
                any(r["restore"].get("s1_runs_on_restore", 0) > 0 for r in recorded)
                if recorded else None),
            "restore_s1_runs": sorted({r["restore"].get("s1_runs_on_restore") for r in recorded}, key=str),
        }
    matrix = raw["subscription_matrix"]
    out["load_keeps_completed_methods_by_subscription"] = {
        events: variant.get("loaded_completed") is not None
        for events, variant in matrix.get("variants", {}).items()}
    return out


def replaced_receipt(path):
    """What the receipt this run overwrites said about itself, so a re-measurement leaves a trace."""
    try:
        old = json.loads(Path(path).read_text())
        return {key: old.get(key) for key in ("utc", "host", "harness", "seconds")}
    except Exception:
        return None


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        child_main(sys.argv[2:])
        return
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True, help="pinned | current (goes into the receipt file name)")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parents[1] / "results" / "controls"))
    args = ap.parse_args()

    started = time.monotonic()
    root = tempfile.mkdtemp(prefix="rc177_")
    try:
        configs, wildcard_files = {}, []
        for name in CONFIGS:
            configs[name], files = run_config(root, name)
            if name == "wildcard":
                wildcard_files = files
        raw = {"configs": configs, "subscription_matrix": run_subscription_matrix(root, wildcard_files)}
    finally:
        shutil.rmtree(root, ignore_errors=True)
    result = {
        "probe": PROBE,
        "harness": HARNESS,
        "host": socket.gethostname(),
        "utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "label": args.label,
        "seconds": round(time.monotonic() - started),
        "switches": SWITCHES,
        "python": platform.python_version(),
        "pins": {"crewai": version("crewai")},
        "raw": raw,
        "stable": stable_view(raw),
    }
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    result["replaces"] = replaced_receipt(out / f"177_results_{args.label}.json")
    (out / f"177_results_{args.label}.json").write_text(json.dumps(result, indent=2, default=str) + "\n")
    (out / f"177_stable_{args.label}.json").write_text(json.dumps(
        {k: result[k] for k in ("probe", "host", "utc", "label", "pins", "stable")},
        indent=2, default=str) + "\n")
    print(f"wrote {out}/177_results_{args.label}.json and 177_stable_{args.label}.json", file=sys.stderr)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
