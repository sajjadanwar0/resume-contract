#!/usr/bin/env python3
"""Probe 189 (campaign p23): the formal checks of phase 23, and the replay of recorded traces against the model.

  proofs  TLAPS.  formal/tla/StartRuleEntryProofs.tla proves the entry form of
          the start rule for every number of tasks and of crashes: in the
          reference, EntryRule, Link, EffectRule, PrefixClosed and OneOpen
          hold in every reachable state; in every configuration, a state that
          violates the effect rule violates the entry rule.
          Passes when tlapm exits 0 with "All N obligations proved" and the
          proof file has no OMITTED step.

  entry   TLC.  PrefixClosed and OneOpen (formal/tla/StartRuleEntryFacts.tla)
          hold in the reference and fail with FaultEarlyEnter, at three tasks
          and two crashes.  This shows the two proved facts are not vacuous.

  rdo     TLC.  formal/tla/RDOrder.tla composes two runs that are killed at
          the same code point.  Four configurations (write barrier on or off,
          hand-over wait on or off) by three invariants.  The expected
          footprint is in the module header and in EXPECTED_RDO below.

  replay  TLC.  Every distinct event sequence in the receipts of probe 187
          (results/controls/187_results_*.json) is replayed against
          formal/tla/StartRuleEntry.tla through formal/tla/TraceReplay.tla,
          once with FaultEarlyEnter FALSE (the reference) and once with TRUE.
          A sequence is a behavior of a model when TLC can take all its events
          in order; TLC reports that as a violation of NotAccepted, and the
          witness is kept.  For a rejected sequence the driver records the
          first event the model cannot take.
          Before any recorded sequence is replayed, eight hand-written
          sequences with known verdicts are replayed.  If one of them gets
          another verdict the driver stops: the replay itself is broken.

Each part writes a receipt and exits non-zero when a check does not match its
expected footprint.  In replay, a recorded sequence that neither model has is
such a mismatch: the model or the harness is wrong, and the run says which
sequence.  A sequence of a patched arm that only the fault model has is
reported as prediction P17 not holding and does not change the exit status.

Tools
  TLC    java and tla2tools.jar: $TLA2TOOLS_JAR, or tools/tla2tools.jar
  TLAPS  tlapm: $TLAPM_CMD, or tlapm on PATH, or ~/tlapm/bin/tlapm

Usage
  python probes/189_p23_formal_checks.py all
  python probes/189_p23_formal_checks.py proofs | entry | rdo | replay
  python probes/189_p23_formal_checks.py replay --receipts results/controls/187_results_current.json
Receipts
  formal/tla/tlaps/tlaps_start_rule_entry_receipt.json
  formal/tla/p23/p23_matrix.json (with one .cfg and .out per TLC run)
  results/controls/189_replay.json
"""
import argparse
import concurrent.futures
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TLA = REPO / "formal" / "tla"
OUT_TLC = TLA / "p23"
THEOREMS = ["EntryGivesEffectAlways", "LinkInitiation", "LinkConsecution", "LinkAlways", "EffectNeedsEntry",
            "Initiation", "Consecution", "Sufficiency", "EntrySafety"]
EXPECTED_ENTRY = {("reference", "PrefixClosed"): "holds", ("reference", "OneOpen"): "holds",
                  ("earlyenter", "PrefixClosed"): "violated", ("earlyenter", "OneOpen"): "violated"}
RDO_ROWS = {"stock": (False, False), "barrier": (True, False),
            "handoverwait": (False, True), "barrier_handoverwait": (True, True)}
EXPECTED_RDO = {
    ("stock", "RDd"): "holds", ("stock", "RDoPut"): "violated", ("stock", "RDoHandOver"): "violated",
    ("barrier", "RDd"): "holds", ("barrier", "RDoPut"): "holds", ("barrier", "RDoHandOver"): "violated",
    ("handoverwait", "RDd"): "holds", ("handoverwait", "RDoPut"): "violated", ("handoverwait", "RDoHandOver"): "holds",
    ("barrier_handoverwait", "RDd"): "holds", ("barrier_handoverwait", "RDoPut"): "holds",
    ("barrier_handoverwait", "RDoHandOver"): "holds",
}
# (name, sequence, behavior of the reference, behavior of the fault model, first event the reference cannot take)
CONTROLS = [
    ("in_order", "E1 F1 T1 R1 E2 F2 T2 R2 E3 F3 T3 R3", True, True, None),
    ("early_entry", "E1 F1 T1 E2 R1 F2 T2 R2 E3 F3 T3 R3", False, True, 4),
    ("crash_resume_in_order", "E1 F1 T1 R1 E2 F2 K E2 F2 T2 R2 E3 F3 T3 R3", True, True, None),
    ("effect_before_entry", "F1 E1 T1 R1", False, False, 1),
    ("record_before_return", "E1 F1 R1 T1", False, False, 3),
    ("record_twice", "E1 F1 T1 R1 R1", False, False, 5),
    ("recorded_task_runs_again", "E1 F1 T1 R1 E2 F2 K E1 F1 T1", False, False, 8),
    ("resume_skips_unrecorded_task", "E1 F1 T1 E2 F2 K E2 F2 T2", False, False, 4),
]
TOKEN = re.compile(r"^(?:([EFTR])([1-9][0-9]*)|K)$")


def say(text):
    print(text, flush=True)


def sha256_of(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# -------------------------------------------------------------------- tools
def find_jar():
    for candidate in (os.environ.get("TLA2TOOLS_JAR"), REPO / "tools" / "tla2tools.jar"):
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    sys.exit("FAIL: tla2tools.jar not found. Set TLA2TOOLS_JAR=/path/to/tla2tools.jar or put it in tools/.")


def find_tlapm():
    candidates = [os.environ.get("TLAPM_CMD"), shutil.which("tlapm"), Path.home() / "tlapm" / "bin" / "tlapm",
                  "/opt/tlapm/bin/tlapm", "/usr/local/tlapm/bin/tlapm", "/usr/local/bin/tlapm"]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    sys.exit("FAIL: tlapm not found. Set TLAPM_CMD=/path/to/tlapm "
             "(releases: https://github.com/tlaplus/tlapm/releases, 1.6.0-pre).")


def tlc(jar, workdir, module, cfg_name):
    """One TLC run in workdir. Returns (verdict, output); verdict is holds, violated:<invariant> or error."""
    done = subprocess.run(
        ["java", "-XX:+UseParallelGC", "-cp", jar, "tlc2.TLC", "-deadlock", "-config", cfg_name,
         "-workers", "1", "-metadir", str(Path(workdir) / "states"), module + ".tla"],
        cwd=workdir, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    out = done.stdout + done.stderr
    violated = re.search(r"Invariant (\w+) is violated", out)
    if violated:
        return "violated:" + violated.group(1), out
    if "Model checking completed. No error has been found." in out:
        return "holds", out
    return "error", out


def tlc_version(out):
    found = re.search(r"TLC2 Version[^\n]*", out)
    return found.group(0).strip() if found else None


def need(*names):
    missing = [n for n in names if not (TLA / n).is_file()]
    if missing:
        sys.exit("FAIL: missing " + ", ".join(str(TLA / n) for n in missing))


def load_matrix():
    path = OUT_TLC / "p23_matrix.json"
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_matrix(part, content):
    OUT_TLC.mkdir(parents=True, exist_ok=True)
    matrix = load_matrix()
    matrix[part] = content
    (OUT_TLC / "p23_matrix.json").write_text(json.dumps(matrix, indent=1, sort_keys=True) + "\n")


# ------------------------------------------------------------------- proofs
def part_proofs():
    need("StartRuleEntry.tla", "StartRuleEntryFacts.tla", "StartRuleEntryProofs.tla")
    proofs = TLA / "StartRuleEntryProofs.tla"
    text = proofs.read_text()
    code = re.sub(r"\(\*.*?\*\)", "", text, flags=re.S)
    if re.search(r"\bOMITTED\b", code):
        sys.exit("FAIL: OMITTED proof steps in StartRuleEntryProofs.tla")
    absent = [t for t in THEOREMS if not re.search(r"^THEOREM %s ==" % t, code, flags=re.M)]
    if absent:
        sys.exit("FAIL: theorems not found in StartRuleEntryProofs.tla: " + ", ".join(absent))
    tlapm = find_tlapm()
    version = subprocess.run([tlapm, "--version"], capture_output=True, text=True).stdout.strip().splitlines()[:1]
    work = tempfile.mkdtemp(prefix="rc189p_")
    try:
        for name in ("StartRuleEntry.tla", "StartRuleEntryFacts.tla", "StartRuleEntryProofs.tla"):
            shutil.copy(TLA / name, work)
        began = time.time()
        done = subprocess.run([tlapm, "--cleanfp", "-I", ".", "StartRuleEntryProofs.tla"], cwd=work,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL)
        seconds = int(time.time() - began)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    log = done.stdout + done.stderr
    (TLA / "tlaps").mkdir(parents=True, exist_ok=True)
    (TLA / "tlaps" / "tlapm_start_rule_entry.log").write_text(log)
    proved = re.search(r"All (\d+) obligations proved", log)
    if done.returncode != 0 or not proved:
        tail = [line for line in log.splitlines() if "obligation" in line or "ERROR" in line][-5:]
        sys.exit("FAIL: tlapm exit %d; see formal/tla/tlaps/tlapm_start_rule_entry.log\n  %s"
                 % (done.returncode, "\n  ".join(tail)))
    receipt = {
        "utc": utc(), "tlapm_version": version[0] if version else None,
        "obligations_proved": int(proved.group(1)), "obligations_failed": 0, "duration_seconds": seconds,
        "host": f"{platform.system()} {platform.machine()}",
        "spec_sha256": sha256_of(TLA / "StartRuleEntry.tla"),
        "facts_sha256": sha256_of(TLA / "StartRuleEntryFacts.tla"),
        "proofs_sha256": sha256_of(proofs),
        "theorems": THEOREMS,
        "scope": "EntryGivesEffectAlways, LinkAlways, EffectNeedsEntry: every configuration. "
                 "Initiation, Consecution, Sufficiency, EntrySafety: FaultEarlyEnter FALSE. "
                 "Any number of tasks and of crashes.",
    }
    (TLA / "tlaps" / "tlaps_start_rule_entry_receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    say(f"proofs: all {receipt['obligations_proved']} obligations proved in {seconds} s "
        f"(tlapm {receipt['tlapm_version']})")
    return 0


# ------------------------------------------------------------- entry and rdo
def matrix_part(part, module, extra_modules, rows, invariants, expected):
    """rows: {row name: constants text}. Runs every row by every invariant and compares with `expected`."""
    need(module + ".tla", *extra_modules)
    jar = find_jar()
    OUT_TLC.mkdir(parents=True, exist_ok=True)
    cells, version, wrong = [], None, []
    work = tempfile.mkdtemp(prefix="rc189m_")
    try:
        for name in (module + ".tla", *extra_modules):
            shutil.copy(TLA / name, work)
        for row, constants in rows.items():
            for invariant in invariants:
                stem = f"{module}__{row}__{invariant}"
                cfg = f"SPECIFICATION Spec\nCONSTANTS\n{constants}INVARIANTS\n  {invariant}\n"
                (Path(work) / (stem + ".cfg")).write_text(cfg)
                verdict, out = tlc(jar, work, module, stem + ".cfg")
                version = version or tlc_version(out)
                (OUT_TLC / (stem + ".cfg")).write_text(cfg)
                (OUT_TLC / (stem + ".out")).write_text(out)
                short = "violated" if verdict == f"violated:{invariant}" else verdict
                states = re.search(r"(\d+) states generated, (\d+) distinct states found", out)
                cell = {"module": module, "row": row, "invariant": invariant, "verdict": short,
                        "expected": expected[(row, invariant)],
                        "states_generated": int(states.group(1)) if states else None,
                        "distinct_states": int(states.group(2)) if states else None}
                cells.append(cell)
                if short != cell["expected"]:
                    wrong.append(f"{row}/{invariant}: {short}, expected {cell['expected']}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    save_matrix(part, {
        "utc": utc(), "tlc_version": version,
        "invocation": "tlc2.TLC -deadlock -config <cfg> -workers 1 <Module>.tla",
        "module_sha256": {name: sha256_of(TLA / name) for name in (module + ".tla", *extra_modules)},
        "runs": len(cells), "cells_matching_expected_footprint": len(cells) - len(wrong), "cells": cells})
    say(f"{part}: {len(cells) - len(wrong)} of {len(cells)} TLC runs match the expected footprint ({version})")
    for line in wrong:
        print(f"FAIL: {part} {line}", file=sys.stderr)
    return 1 if wrong else 0


def part_entry():
    rows = {name: f"  NTasks = 3\n  MaxCrashes = 2\n  FaultEarlyEnter = {fault}\n"
            for name, fault in (("reference", "FALSE"), ("earlyenter", "TRUE"))}
    return matrix_part("entry", "StartRuleEntryFacts", ("StartRuleEntry.tla",), rows,
                       ("PrefixClosed", "OneOpen"), EXPECTED_ENTRY)


def part_rdo():
    rows = {name: "  Barrier = %s\n  HandOverWait = %s\n" % tuple(str(v).upper() for v in flags)
            for name, flags in RDO_ROWS.items()}
    return matrix_part("rdo", "RDOrder", (), rows, ("RDd", "RDoPut", "RDoHandOver"), EXPECTED_RDO)


# ------------------------------------------------------------------- replay
def parse(sequence):
    """'E1 F1 K E1' -> ([("E", 1), ("F", 1), ("K", 0), ("E", 1)], number of kills). None when malformed."""
    events = []
    for token in sequence.split():
        found = TOKEN.match(token)
        if not found:
            return None, 0
        events.append(("K", 0) if token == "K" else (found.group(1), int(found.group(2))))
    return events, sum(1 for kind, _ in events if kind == "K")


def replay_one(jar, sequence, fault):
    """Returns (accepted, index of the first event that could not be taken or None, TLC version, witness lines)."""
    events, kills = parse(sequence)
    if not events:
        return None, None, None, "malformed sequence"
    work = tempfile.mkdtemp(prefix="rc189r_")
    try:
        for name in ("StartRuleEntry.tla", "TraceReplay.tla"):
            shutil.copy(TLA / name, work)
        tuples = ", ".join('<<"%s", %d>>' % event for event in events)
        (Path(work) / "MC.tla").write_text(
            "---- MODULE MC ----\nEXTENDS TraceReplay\nTraceDef == << %s >>\n====\n" % tuples)
        (Path(work) / "MC.cfg").write_text(
            "SPECIFICATION TSpec\nCONSTANTS\n  NTasks = 3\n  MaxCrashes = %d\n  FaultEarlyEnter = %s\n"
            "  Trace <- TraceDef\nINVARIANT NotAccepted\n" % (kills, "TRUE" if fault else "FALSE"))
        verdict, out = tlc(jar, work, "MC", "MC.cfg")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    reached = max([int(n) for n in re.findall(r'<<"replayed", (\d+)>>', out)] or [0])
    if verdict == "violated:NotAccepted":
        return True, None, tlc_version(out), None
    if verdict == "holds":
        return False, reached + 1, tlc_version(out), None
    return None, None, tlc_version(out), out[-600:]


def classify(jar, sequences, workers):
    """{sequence: {"reference": bool, "fault": bool, "reference_stops_at": n, "fault_stops_at": n}}"""
    jobs = [(s, fault) for s in sequences for fault in (False, True)]
    out, version = {s: {} for s in sequences}, None
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for (sequence, fault), result in zip(jobs, pool.map(lambda job: replay_one(jar, *job), jobs)):
            accepted, stops_at, seen, error = result
            version = version or seen
            if accepted is None:
                sys.exit(f"FAIL: TLC gave no verdict on {sequence!r} (fault {fault}): {error}")
            key = "fault" if fault else "reference"
            out[sequence][key] = accepted
            out[sequence][key + "_stops_at"] = stops_at
    return out, version


def token_at(sequence, index):
    tokens = sequence.split()
    return tokens[index - 1] if index and 0 < index <= len(tokens) else None


def part_replay(receipt_paths, workers, out_path=None):
    need("StartRuleEntry.tla", "TraceReplay.tla")
    jar = find_jar()
    verdicts, version = classify(jar, [c[1] for c in CONTROLS], workers)
    broken = []
    for name, sequence, in_reference, in_fault, stops_at in CONTROLS:
        got = verdicts[sequence]
        if (got["reference"], got["fault"]) != (in_reference, in_fault) or \
                (stops_at is not None and got["reference_stops_at"] != stops_at):
            broken.append(f"{name}: reference {got['reference']} (stops at {got['reference_stops_at']}), "
                          f"fault {got['fault']}; expected reference {in_reference} (stops at {stops_at}), fault {in_fault}")
    if broken:
        for line in broken:
            print(f"FAIL: control sequence {line}", file=sys.stderr)
        sys.exit("FAIL: the replay gives a wrong verdict on a hand-written sequence; nothing recorded was replayed")
    say(f"replay: {len(CONTROLS)} of {len(CONTROLS)} control sequences get their known verdict ({version})")

    paths = [Path(p) for p in receipt_paths] if receipt_paths else \
        sorted((REPO / "results" / "controls").glob("187_results_*.json"))
    if not paths:
        sys.exit("FAIL: no receipt of probe 187 found in results/controls; run probe 187 first")
    loaded, distinct = [], set()
    for path in paths:
        receipt = json.loads(path.read_text())
        if receipt.get("probe") != "187_p23_effect_order_trace":
            sys.exit(f"FAIL: {path} is not a receipt of probe 187")
        cells = []
        for part in ("order", "kill"):
            for cell_name, cell in receipt["raw"].get(part, {}).items():
                for margin, shapes in cell.get("trace_shapes", {}).items():
                    cells.append((part, cell_name, margin, shapes))
                    distinct.update(shapes)
        loaded.append((path, receipt, cells))
    malformed = sorted(s for s in distinct if parse(s)[0] is None)
    if malformed:
        sys.exit(f"FAIL: malformed sequence in a receipt: {malformed[0]!r}")
    began = time.time()
    verdicts, version = classify(jar, sorted(distinct), workers)
    say(f"replay: {len(distinct)} distinct sequences, {2 * len(distinct)} TLC runs in {int(time.time() - began)} s")

    def class_of(sequence):
        v = verdicts[sequence]
        return "reference" if v["reference"] else ("fault_only" if v["fault"] else "neither")

    summary, neither, p17_fails = [], [], []
    for path, receipt, cells in loaded:
        per = {}
        for part, cell_name, margin, shapes in cells:
            variant = cell_name.split("/")[0]
            counts = per.setdefault((variant, margin), Counter())
            for sequence, n in shapes.items():
                counts[class_of(sequence)] += n
                counts["executions"] += n
                if class_of(sequence) == "neither":
                    neither.append({"receipt": path.name, "cell": f"{part}/{cell_name}", "margin_us": margin,
                                    "executions": n, "sequence": sequence,
                                    "fault_model_stops_at": verdicts[sequence]["fault_stops_at"],
                                    "event": token_at(sequence, verdicts[sequence]["fault_stops_at"])})
        rows = []
        for (variant, margin), counts in sorted(per.items()):
            row = {"variant": variant, "margin_us": int(margin), "executions": counts["executions"],
                   "behavior_of_the_reference": counts["reference"],
                   "behavior_of_the_fault_model_only": counts["fault_only"],
                   "behavior_of_neither": counts["neither"]}
            rows.append(row)
            say(f"  {path.name}  {variant:5s} margin {int(margin):3d} us: {row['executions']} executions, "
                f"reference {row['behavior_of_the_reference']}, fault model only "
                f"{row['behavior_of_the_fault_model_only']}, neither {row['behavior_of_neither']}")
            if variant != "stock" and (counts["fault_only"] or counts["neither"]):
                p17_fails.append(f"{path.name} {variant} margin {margin}")
        summary.append({"receipt": path.name, "receipt_sha256": sha256_of(path), "label": receipt.get("label"),
                        "backend": receipt.get("backend"), "pins": receipt.get("pins"), "rows": rows})
    stops = Counter()
    for sequence in distinct:
        v = verdicts[sequence]
        if not v["reference"] and v["fault"]:
            stops[token_at(sequence, v["reference_stops_at"])] += 1
    out = {
        "probe": "189_p23_formal_checks", "part": "replay", "utc": utc(), "tlc_version": version,
        "invocation": "tlc2.TLC -deadlock -config MC.cfg -workers 1 MC.tla, with NTasks = 3 and MaxCrashes = kills in the sequence",
        "module_sha256": {n: sha256_of(TLA / n) for n in ("StartRuleEntry.tla", "TraceReplay.tla")},
        "probe_sha256": sha256_of(__file__),
        "controls": [{"name": n, "sequence": s, "behavior_of_the_reference": r, "behavior_of_the_fault_model": f,
                      "reference_stops_at": verdicts_at} for n, s, r, f, verdicts_at in CONTROLS],
        "distinct_sequences": len(distinct),
        "receipts": summary,
        "event_at_which_the_reference_stops_in_fault_only_sequences": dict(stops),
        "sequences_of_neither_model": neither,
        "p17_holds": not neither and not p17_fails,
        "p17_fails_in": p17_fails,
        "sequences": {s: {"behavior_of_the_reference": verdicts[s]["reference"],
                          "behavior_of_the_fault_model": verdicts[s]["fault"],
                          "reference_stops_at": verdicts[s]["reference_stops_at"],
                          "reference_stops_at_event": token_at(s, verdicts[s]["reference_stops_at"])}
                      for s in sorted(distinct)},
    }
    target = Path(out_path) if out_path else REPO / "results" / "controls" / "189_replay.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(out, indent=1) + "\n")
    say(f"receipt: {target}")
    if p17_fails:
        say("P17 does not hold: a patched arm has a sequence the reference does not have, in " + "; ".join(p17_fails))
    if neither:
        for item in neither[:10]:
            print(f"FAIL: neither model has {item['sequence']!r} ({item['receipt']}, {item['cell']}, "
                  f"{item['executions']} executions); the fault model stops at event {item['fault_model_stops_at']} "
                  f"({item['event']})", file=sys.stderr)
        return 2
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("part", choices=("all", "proofs", "entry", "rdo", "replay"))
    ap.add_argument("--receipts", nargs="*", default=None, help="replay: receipts of probe 187 (default: all in results/controls)")
    ap.add_argument("--out", default=None, help="replay: where to write the receipt (default: results/controls/189_replay.json)")
    ap.add_argument("--workers", type=int, default=max(1, min(8, (os.cpu_count() or 2) // 2)),
                    help="replay: TLC processes at a time")
    args = ap.parse_args()
    parts = ("proofs", "entry", "rdo", "replay") if args.part == "all" else (args.part,)
    status = 0
    for part in parts:
        if part == "proofs":
            status = max(status, part_proofs())
        elif part == "entry":
            status = max(status, part_entry())
        elif part == "rdo":
            status = max(status, part_rdo())
        else:
            status = max(status, part_replay(args.receipts, args.workers, args.out))
    return status


if __name__ == "__main__":
    sys.exit(main())
