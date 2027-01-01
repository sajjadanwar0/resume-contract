#!/usr/bin/env python3
"""Probe 186 (P22): one crash method on every framework.

Earlier kill probes used a different workflow and a different kill point per
framework, so their rows could not be read against each other.  This probe
runs one workflow and two kill points on each framework's documented
recovery path.

The workflow has three steps in sequence, s1, s2, s3.  Each step makes one
effect: a row in a SQLite ledger, written with synchronous=FULL.  The ledger
is outside the framework, so it counts what really ran.

Kill points (SIGKILL sent by the step to its own process):
  k1  in-step     in s2, right after its effect and before it returns.
                  The window model allows one repeat of s2 here (W1) and no
                  repeat of s1.
  k2  hand-over   at the first line of s3, before its effect.  s1 and s2
                  have returned.  Under the start rule (W2) neither runs
                  again.
  none            no kill; every effect must be there once.

After the kill a new process resumes through the path the framework
documents, and the ledger is read again.  The outcome of a cycle is the
three effect counts plus how the resume ended.

Frameworks and the path used for each (see ADAPTERS for the source of each):
  langgraph-graph       StateGraph, SqliteSaver, durability="sync";
                        resume: invoke(None, config)
  langgraph-functional  @entrypoint/@task, SqliteSaver, durability="sync";
                        resume: invoke(None, config)
  langgraph-functional-async
                        the same with async tasks, AsyncSqliteSaver, ainvoke.
                        Also answers a claim made in LangGraph PR 9965: that
                        the input checkpoint may be missing after a crash, so
                        the resume fails with EmptyInputError.
  crewai-flow           Flow with CheckpointConfig (JSON files, one after each
                        finished method); resume: Flow.from_checkpoint(newest)
  llamaindex            Workflow; the caller snapshots Context.to_dict() when a
                        step finishes, as the durable-workflows page shows;
                        resume: run(ctx=Context.from_dict(...))
  pydantic-graph        BaseNode graph with FileStatePersistence;
                        resume: iter_from_persistence.  This API exists only
                        below version 2; on 2.x the probe records that it is
                        gone and stops.
  autogen               AssistantAgent with three tool calls in one run and a
                        scripted model; the caller saves state after the run,
                        which is the only save point the API offers;
                        resume: load_state if a state file exists, then run.
  dbos                  @DBOS.workflow with three @DBOS.step; resume:
                        DBOS.launch() in a new process recovers the workflow.

Slow store (--slow-ms N, default 50): for adapters whose store is an object
the caller passes in, further sets of k2 cycles delay one kind of durable
write by N ms.  LangGraph savers have two kinds: task_writes (put_writes, the
result of a step) and checkpoints (put, which also holds the input).  The
CrewAI provider and the pydantic-graph persistence have one kind, store.
If the framework waits for the write before the next step starts, the delay
changes nothing.  If it does not, the kill finds the write missing.
LlamaIndex has no store object; its one kind, async_save, makes the caller's
own snapshot write awaitable (as with an async database client) and N ms
slow, where the documented example calls a blocking save.

Predictions, written on 31 December 2026 before the first run on the author's host:
  Q1  k1: no framework repeats s1.  Every framework that resumes repeats s2
      at most once.
  Q2  k2, langgraph-functional: s2 runs again in some cycles with the stock
      store and in all cycles with the slow store (probes 181, 182).
  Q3  k2, langgraph-graph and dbos: no completed step runs again.
  Q4  k2, pydantic-graph: the resume refuses, so s3 never runs.
  Q5  k2, llamaindex: s2 runs again in most cycles, because the snapshot is
      taken by the caller after the next step has started.
  Q6  autogen: any kill inside the run leaves no state, so the caller's rerun
      repeats every step that had finished.
The receipt reports each outcome whether or not it matches.

Seen in small runs on a two-core development container before this text was
frozen, so these are not predictions:
  * Q5 did not hold there: with the blocking save of the documented example,
    the LlamaIndex snapshot after s2 was on disk before s3 started.
  * langgraph-functional, sync and async: with slow checkpoints the resume
    failed with EmptyInputError, so the input checkpoint is not waited for.
  * crewai-flow 1.15.2 repeated s2 in some k2 cycles and left no checkpoint
    with the slow store; 1.15.56 did neither.

Usage (one framework per run, in an environment that has it installed)
  python probes/186_p22_cross_framework_kill.py --framework dbos --label current
Receipt: results/controls/186_results_<framework>_<label>.json
"""
import argparse
import asyncio
import hashlib
import json
import os
import platform
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

THIS = str(Path(__file__).resolve())
STEPS = ("s1", "s2", "s3")
KILLS = ("none", "k1", "k2")
CHILD_TIMEOUT_S = 120
os.environ.setdefault("CREWAI_DISABLE_TELEMETRY", "true")
os.environ.setdefault("OTEL_SDK_DISABLED", "true")
os.environ.setdefault("CREWAI_TRACING_ENABLED", "false")


# ------------------------------------------------------------------ ledger
def ledger_open(path):
    conn = sqlite3.connect(path, timeout=60)
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("CREATE TABLE IF NOT EXISTS effects (n INTEGER PRIMARY KEY AUTOINCREMENT, step TEXT, pid INTEGER)")
    conn.commit()
    return conn


def ledger_counts(path):
    conn = ledger_open(path)
    rows = dict(conn.execute("SELECT step, COUNT(*) FROM effects GROUP BY step").fetchall())
    conn.close()
    return [rows.get(s, 0) for s in STEPS]


def body(ctx, name):
    """The body of every step on every framework: kill point k2, the effect, kill point k1."""
    kill = ctx["kill"]
    if kill == "k2" and name == "s3":
        os.kill(os.getpid(), signal.SIGKILL)
    conn = ledger_open(ctx["ledger"])
    conn.execute("INSERT INTO effects (step, pid) VALUES (?, ?)", (name, os.getpid()))
    conn.commit()
    conn.close()
    if kill == "k1" and name == "s2":
        os.kill(os.getpid(), signal.SIGKILL)
    return name


def slow(ctx, kind):
    """Delays one durable write, if this cycle slows writes of this kind."""
    if ctx.get("slow_ms") and ctx.get("slow_kind") == kind:
        time.sleep(ctx["slow_ms"] / 1000.0)


def slow_seconds(ctx, kind):
    return ctx["slow_ms"] / 1000.0 if ctx.get("slow_ms") and ctx.get("slow_kind") == kind else 0.0


def done(status, **more):
    print(json.dumps({"status": status, **more}), flush=True)


def refused(exc):
    done("resume_refused", error_type=type(exc).__name__, error=str(exc)[:300])


# ------------------------------------------------------- LangGraph adapters
def lg_saver(ctx):
    from langgraph.checkpoint.sqlite import SqliteSaver

    class Slow(SqliteSaver):
        def put(self, *a, **k):
            slow(ctx, "checkpoints")
            return super().put(*a, **k)

        def put_writes(self, *a, **k):
            slow(ctx, "task_writes")
            return super().put_writes(*a, **k)

    return (Slow if ctx.get("slow_ms") else SqliteSaver)(sqlite3.connect(ctx["store"], check_same_thread=False))


def lg_graph(ctx, phase):
    from typing import TypedDict
    from langgraph.graph import END, START, StateGraph

    class S(TypedDict, total=False):
        log: str

    builder = StateGraph(S)
    for name in STEPS:
        builder.add_node(name, lambda state, name=name: {"log": body(ctx, name)})
    builder.add_edge(START, "s1")
    builder.add_edge("s1", "s2")
    builder.add_edge("s2", "s3")
    builder.add_edge("s3", END)
    app = builder.compile(checkpointer=lg_saver(ctx))
    config = {"configurable": {"thread_id": "t"}}
    try:
        app.invoke({"log": ""} if phase == "first" else None, config, durability="sync")
    except Exception as exc:
        return refused(exc)
    done("completed")


def lg_functional(ctx, phase):
    from langgraph.func import entrypoint, task

    @task
    def s1():
        return body(ctx, "s1")

    @task
    def s2():
        return body(ctx, "s2")

    @task
    def s3():
        return body(ctx, "s3")

    @entrypoint(checkpointer=lg_saver(ctx))
    def app(x):
        return [s1().result(), s2().result(), s3().result()]

    config = {"configurable": {"thread_id": "t"}}
    try:
        app.invoke("go" if phase == "first" else None, config, durability="sync")
    except Exception as exc:
        return refused(exc)
    done("completed")


def lg_functional_async(ctx, phase):
    async def main():
        import aiosqlite
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
        from langgraph.func import entrypoint, task

        class Slow(AsyncSqliteSaver):
            async def aput(self, *a, **k):
                await asyncio.sleep(slow_seconds(ctx, "checkpoints"))
                return await super().aput(*a, **k)

            async def aput_writes(self, *a, **k):
                await asyncio.sleep(slow_seconds(ctx, "task_writes"))
                return await super().aput_writes(*a, **k)

        # The effect runs in a worker thread, so the event loop stays free while a
        # step works, as it does when a real step awaits I/O.
        @task
        async def s1():
            return await asyncio.to_thread(body, ctx, "s1")

        @task
        async def s2():
            return await asyncio.to_thread(body, ctx, "s2")

        @task
        async def s3():
            return await asyncio.to_thread(body, ctx, "s3")

        async with aiosqlite.connect(ctx["store"]) as conn:
            saver = (Slow if ctx.get("slow_ms") else AsyncSqliteSaver)(conn)

            @entrypoint(checkpointer=saver)
            async def app(x):
                return [await s1(), await s2(), await s3()]

            config = {"configurable": {"thread_id": "t"}}
            try:
                await app.ainvoke("go" if phase == "first" else None, config, durability="sync")
            except Exception as exc:
                return refused(exc)
            done("completed")

    asyncio.run(main())


# ----------------------------------------------------------- CrewAI adapter
def crewai_flow(ctx, phase):
    from crewai import CheckpointConfig
    from crewai.flow.flow import Flow, listen, start
    from crewai.state.provider.json_provider import JsonProvider

    class SlowJson(JsonProvider):
        def checkpoint(self, *a, **k):
            slow(ctx, "store")
            return super().checkpoint(*a, **k)

        async def acheckpoint(self, *a, **k):
            await asyncio.sleep(slow_seconds(ctx, "store"))
            return await super().acheckpoint(*a, **k)

    class Three(Flow):
        @start()
        def s1(self):
            return body(ctx, "s1")

        @listen(s1)
        def s2(self):
            return body(ctx, "s2")

        @listen(s2)
        def s3(self):
            return body(ctx, "s3")

    location = ctx["store"] + ".d"
    provider = SlowJson() if ctx.get("slow_ms") else JsonProvider()
    if phase == "first":
        Three(checkpoint=CheckpointConfig(location=location, provider=provider,
                                          on_events=["method_execution_finished"])).kickoff()
        return done("completed")
    files = sorted(Path(location).rglob("*.json"), key=lambda p: p.stat().st_mtime) if Path(location).is_dir() else []
    if not files:
        return done("no_snapshot", detail="the first run left no checkpoint file")
    try:
        Three.from_checkpoint(CheckpointConfig(restore_from=str(files[-1]), location=location,
                                               provider=JsonProvider())).kickoff()
    except Exception as exc:
        return refused(exc)
    done("completed", checkpoints_found=len(files))


# ------------------------------------------------------- LlamaIndex adapter
def llamaindex(ctx, phase):
    from workflows import Context, Workflow, step
    from workflows.events import Event, StartEvent, StepState, StepStateChanged, StopEvent

    class E1(Event):
        pass

    class E2(Event):
        pass

    # A snapshot names event classes by module and name, and the restore imports
    # them from there.  The classes are defined here so that only this adapter
    # imports the framework; they are published under the names a module-level
    # definition would have.
    for cls in (E1, E2):
        cls.__qualname__ = cls.__name__
        globals()[cls.__name__] = cls

    class Three(Workflow):
        @step
        async def s1(self, ev: StartEvent) -> E1:
            body(ctx, "s1")
            return E1()

        @step
        async def s2(self, ev: E1) -> E2:
            body(ctx, "s2")
            return E2()

        @step
        async def s3(self, ev: E2) -> StopEvent:
            body(ctx, "s3")
            return StopEvent(result="ok")

    snap = Path(ctx["store"] + ".json")

    def save(text):
        tmp = snap.with_suffix(".tmp")
        with open(tmp, "w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, snap)

    async def main():
        wf = Three(timeout=60)
        if phase == "first":
            handler = wf.run()
        else:
            if not snap.exists():
                return done("no_snapshot", detail="no snapshot was written before the kill")
            try:
                handler = wf.run(ctx=Context.from_dict(wf, json.loads(snap.read_text())))
            except Exception as exc:
                return refused(exc)
        try:
            async for ev in handler.stream_events(expose_internal=True):
                if isinstance(ev, StepStateChanged) and ev.step_state == StepState.NOT_RUNNING:
                    text = json.dumps(handler.ctx.to_dict())
                    if ctx.get("slow_kind") == "async_save":
                        # the caller's store has an async client: the loop runs on while it writes
                        await asyncio.sleep(slow_seconds(ctx, "async_save"))
                        await asyncio.to_thread(save, text)
                    else:
                        save(text)
            await handler
        except Exception as exc:
            return refused(exc)
        done("completed")

    asyncio.run(main())


# --------------------------------------------------- pydantic-graph adapter
def pydantic_graph(ctx, phase):
    import warnings
    from dataclasses import dataclass
    warnings.simplefilter("ignore")
    from pydantic_graph import BaseNode, End, Graph, GraphRunContext
    from pydantic_graph.persistence.file import FileStatePersistence

    class SlowFile(FileStatePersistence):
        def _save_sync(self, *a, **k):
            slow(ctx, "store")
            return super()._save_sync(*a, **k)

    @dataclass
    class St:
        log: str = ""

    @dataclass
    class S3(BaseNode[St, None, str]):
        async def run(self, c: GraphRunContext[St]) -> End[str]:
            return End(body(ctx, "s3"))

    @dataclass
    class S2(BaseNode[St]):
        async def run(self, c: GraphRunContext[St]) -> S3:
            body(ctx, "s2")
            return S3()

    @dataclass
    class S1(BaseNode[St]):
        async def run(self, c: GraphRunContext[St]) -> S2:
            body(ctx, "s1")
            return S2()

    graph = Graph(nodes=[S1, S2, S3])
    cls = SlowFile if ctx.get("slow_ms") else FileStatePersistence
    persistence = cls(Path(ctx["store"] + ".json"))

    async def main():
        try:
            if phase == "first":
                async with graph.iter(S1(), state=St(), persistence=persistence) as run:
                    async for _ in run:
                        pass
            else:
                persistence.set_graph_types(graph)
                async with graph.iter_from_persistence(persistence) as run:
                    async for _ in run:
                        pass
        except Exception as exc:
            return refused(exc)
        done("completed")

    asyncio.run(main())


def pydantic_graph_available():
    try:
        import warnings
        warnings.simplefilter("ignore")
        import pydantic_graph.persistence.file  # noqa: F401
        return True, None
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------- AutoGen adapter
def autogen(ctx, phase):
    from autogen_agentchat.agents import AssistantAgent
    from autogen_core import FunctionCall
    from autogen_core.models import CreateResult, ModelInfo
    from autogen_ext.models.replay import ReplayChatCompletionClient

    def call(name):
        return CreateResult(finish_reason="function_calls",
                            content=[FunctionCall(id=f"c_{name}", name=name, arguments="{}")],
                            usage={"prompt_tokens": 0, "completion_tokens": 0}, cached=False)

    async def s1() -> str:
        """Step one."""
        return body(ctx, "s1")

    async def s2() -> str:
        """Step two."""
        return body(ctx, "s2")

    async def s3() -> str:
        """Step three."""
        return body(ctx, "s3")

    state_file = Path(ctx["store"] + ".json")

    async def main():
        client = ReplayChatCompletionClient(
            [call("s1"), call("s2"), call("s3"), "done"],
            model_info=ModelInfo(vision=False, function_calling=True, json_output=False,
                                 family="unknown", structured_output=False))
        agent = AssistantAgent("worker", model_client=client, tools=[s1, s2, s3],
                               reflect_on_tool_use=False, max_tool_iterations=4)
        restored = False
        try:
            if phase != "first" and state_file.exists():
                await agent.load_state(json.loads(state_file.read_text()))
                restored = True
            if not restored:
                await agent.run(task="run the three steps")
            state = await agent.save_state()
        except Exception as exc:
            return refused(exc)
        tmp = state_file.with_suffix(".tmp")
        with open(tmp, "w") as fh:
            fh.write(json.dumps(state))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, state_file)
        done("completed", restored_state=restored)

    asyncio.run(main())


# ------------------------------------------------------------- DBOS adapter
def dbos(ctx, phase):
    from dbos import DBOS, SetWorkflowID

    DBOS(config={"name": "probe186", "system_database_url": f"sqlite:///{ctx['store']}",
                 "run_admin_server": False, "log_level": "ERROR"})

    @DBOS.step()
    def s1() -> str:
        return body(ctx, "s1")

    @DBOS.step()
    def s2() -> str:
        return body(ctx, "s2")

    @DBOS.step()
    def s3() -> str:
        return body(ctx, "s3")

    @DBOS.workflow()
    def three() -> list:
        return [s1(), s2(), s3()]

    DBOS.launch()
    try:
        if phase == "first":
            with SetWorkflowID("wf186"):
                three()
        else:
            DBOS.retrieve_workflow("wf186").get_result()
    except Exception as exc:
        return refused(exc)
    finally:
        DBOS.destroy()
    done("completed")


ADAPTERS = {
    "langgraph-graph": {
        "run": lg_graph, "dists": ("langgraph", "langgraph-checkpoint", "langgraph-checkpoint-sqlite"),
        "slow_kinds": ("task_writes", "checkpoints"),
        "documented": "https://docs.langchain.com/oss/python/langgraph/durable-execution",
        "promise": "durability=\"sync\": changes are persisted before the next step starts",
        "recovery": "invoke(None, config) on the same thread_id"},
    "langgraph-functional": {
        "run": lg_functional, "dists": ("langgraph", "langgraph-checkpoint", "langgraph-checkpoint-sqlite"),
        "slow_kinds": ("task_writes", "checkpoints"),
        "documented": "https://docs.langchain.com/oss/python/langgraph/durable-execution",
        "promise": "durability=\"sync\": changes are persisted before the next step starts; "
                   "results of completed tasks are not recomputed",
        "recovery": "invoke(None, config) on the same thread_id"},
    "langgraph-functional-async": {
        "run": lg_functional_async,
        "dists": ("langgraph", "langgraph-checkpoint", "langgraph-checkpoint-sqlite", "aiosqlite"),
        "slow_kinds": ("task_writes", "checkpoints"),
        "documented": "https://docs.langchain.com/oss/python/langgraph/durable-execution",
        "promise": "as langgraph-functional, on the async path",
        "recovery": "ainvoke(None, config) on the same thread_id"},
    "crewai-flow": {
        "run": crewai_flow, "dists": ("crewai",), "slow_kinds": ("store",),
        "documented": "https://docs.crewai.com/en/concepts/checkpointing",
        "promise": "a checkpoint is written at each selected event; restoring rebuilds the state and continues; "
                   "automatic writes are best-effort",
        "recovery": "Flow.from_checkpoint(CheckpointConfig(restore_from=newest file)).kickoff()"},
    "llamaindex": {
        "run": llamaindex, "dists": ("llama-index-workflows",), "slow_kinds": ("async_save",),
        "documented": "https://developers.llamaindex.ai/python/llamaagents/workflows/durable_workflows/",
        "promise": "no built-in checkpointer; the caller snapshots Context.to_dict() as steps finish; "
                   "resume is at-least-once and only the last snapshot survives",
        "recovery": "run(ctx=Context.from_dict(workflow, last snapshot))"},
    "pydantic-graph": {
        "run": pydantic_graph, "dists": ("pydantic-graph",), "slow_kinds": ("store",),
        "available": pydantic_graph_available,
        "documented": "https://ai.pydantic.dev/graph/#state-persistence",
        "promise": "a snapshot is recorded before and after each node runs, so a run can be resumed",
        "recovery": "Graph.iter_from_persistence(persistence)"},
    "autogen": {
        "run": autogen, "dists": ("autogen-agentchat", "autogen-core", "autogen-ext"), "slow_kinds": (),
        "documented": "https://microsoft.github.io/autogen/stable/user-guide/agentchat-user-guide/tutorial/state.html",
        "promise": "save_state and load_state are called by the application between runs; "
                   "nothing is saved inside a run",
        "recovery": "load_state(saved state) if one exists, else the application runs the task again"},
    "dbos": {
        "run": dbos, "dists": ("dbos",), "slow_kinds": (),
        "documented": "https://docs.dbos.dev/python/tutorials/workflow-tutorial",
        "promise": "a workflow resumes from its last completed step; a step may run more than once "
                   "if the process fails while it runs",
        "recovery": "DBOS.launch() in a new process recovers the pending workflow"},
}


# -------------------------------------------------------------------- parent
def child(framework, phase, ctx_json):
    ctx = json.loads(ctx_json)
    ADAPTERS[framework]["run"](ctx, phase)


def spawn(framework, phase, ctx):
    command = [sys.executable, THIS, "--child", framework, phase, json.dumps(ctx)]
    try:
        proc = subprocess.run(command, capture_output=True, text=True, timeout=CHILD_TIMEOUT_S,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return {"returncode": None, "status": "no_exit", "stderr": f"no exit within {CHILD_TIMEOUT_S} s"}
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


def cycle(framework, kill, slow_kind, slow_ms):
    work = tempfile.mkdtemp(prefix="rc186_")
    ctx = {"ledger": os.path.join(work, "ledger.sqlite"), "store": os.path.join(work, "store"),
           "kill": kill, "slow_kind": slow_kind, "slow_ms": slow_ms if slow_kind else 0}
    ledger_open(ctx["ledger"]).close()
    first = spawn(framework, "first", ctx)
    at_kill = ledger_counts(ctx["ledger"])
    out = {"first": first, "ledger_at_kill": at_kill}
    if kill == "none":
        out["usable"] = first["status"] == "completed" and at_kill == [1, 1, 1]
        out["final"] = at_kill
        out["resume_status"] = "not_needed"
    else:
        out["usable"] = first["returncode"] == -signal.SIGKILL and at_kill == [1, 1, 0]
        if out["usable"]:
            resume = spawn(framework, "resume", dict(ctx, kill="none", slow_kind=None, slow_ms=0))
            out["resume"] = resume
            out["resume_status"] = resume["status"]
            out["final"] = ledger_counts(ctx["ledger"])
    import shutil
    shutil.rmtree(work, ignore_errors=True)
    return out


def classify(kill, final, status):
    """Reads one cycle against the window model. Returns the list of labels that apply."""
    s1, s2, s3 = final
    labels = []
    completed = ["s1"] if kill == "k1" else ["s1", "s2"]
    if any(final[STEPS.index(s)] > 1 for s in completed):
        labels.append("completed_step_ran_again")
    if kill == "k1" and s2 == 2:
        labels.append("in_flight_step_repeated_once")
    if max(final) > 2:
        labels.append("a_step_ran_more_than_twice")
    if s3 == 0:
        labels.append("run_never_finished")
    if status == "completed" and s3 == 0:
        labels.append("resume_reported_completion_without_s3")
    if status not in ("completed", "not_needed"):
        labels.append("resume_did_not_complete:" + status)
    if not labels:
        labels.append("clean")
    return labels


def run_cell(framework, kill, reps, slow_kind, slow_ms):
    outcomes, labels, unusable, examples = Counter(), Counter(), [], {}
    for _ in range(reps):
        c = cycle(framework, kill, slow_kind, slow_ms)
        if not c["usable"]:
            unusable.append({"first": c["first"], "ledger_at_kill": c["ledger_at_kill"]})
            continue
        key = "s1={} s2={} s3={} resume={}".format(*c["final"], c["resume_status"])
        outcomes[key] += 1
        for label in classify(kill, c["final"], c["resume_status"]):
            labels[label] += 1
        if key not in examples and "resume" in c:
            examples[key] = {k: v for k, v in c["resume"].items() if k != "returncode"}
    return {"kill": kill, "slow_kind": slow_kind, "slow_ms": slow_ms if slow_kind else 0, "cycles": reps, "usable": reps - len(unusable),
            "outcomes": dict(outcomes), "labels": dict(labels), "resume_examples": examples,
            "unusable_examples": unusable[:3]}


def pins(dists):
    out = {}
    for dist in dists:
        try:
            out[dist] = version(dist)
        except PackageNotFoundError:
            out[dist] = None
    return out


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--child":
        return child(*sys.argv[2:5])
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--framework", required=True, choices=sorted(ADAPTERS))
    ap.add_argument("--label", default="current")
    ap.add_argument("--reps", type=int, default=30, help="cycles per cell")
    ap.add_argument("--slow-ms", type=int, default=50, help="delay of each durable write in the slow-store cell")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    adapter = ADAPTERS[args.framework]
    versions = pins(adapter["dists"])
    receipt = {
        "probe": "186_p22_cross_framework_kill", "framework": args.framework, "label": args.label,
        "pins": versions, "python": platform.python_version(), "platform": platform.platform(),
        "cpus": os.cpu_count(), "utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "documented_path": {k: adapter[k] for k in ("documented", "promise", "recovery")},
        "probe_sha256": hashlib.sha256(Path(THIS).read_bytes()).hexdigest(),
        "reps": args.reps, "cells": [],
    }
    print(f"probe 186, {args.framework}, label {args.label}: {versions}", flush=True)
    if versions[adapter["dists"][0]] is None:
        sys.exit(f"FAIL: {adapter['dists'][0]} is not installed in {sys.executable}")
    available, why = adapter.get("available", lambda: (True, None))()
    receipt["recovery_api_present"] = available
    if not available:
        receipt["recovery_api_absent_because"] = why
        print(f"  the documented recovery API is not in this release: {why}")
    else:
        started = time.time()
        cells = [("none", None), ("k1", None), ("k2", None)]
        if args.slow_ms > 0:
            cells += [("k2", kind) for kind in adapter["slow_kinds"]]
        for kill, slow_kind in cells:
            cell = run_cell(args.framework, kill, max(3, args.reps // 6) if kill == "none" else args.reps,
                            slow_kind, args.slow_ms)
            receipt["cells"].append(cell)
            name = kill + (f" slow {slow_kind}" if slow_kind else "")
            print(f"  {name:22s} usable {cell['usable']}/{cell['cycles']}  outcomes {cell['outcomes']}")
            print(f"  {'':22s} labels {cell['labels']}", flush=True)
        receipt["seconds"] = int(time.time() - started)
    out = Path(args.out) if args.out else (Path(THIS).parent.parent / "results" / "controls"
                                           / f"186_results_{args.framework}_{args.label}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(receipt, indent=1) + "\n")
    print(f"receipt: {out}")
    dead = [c for c in receipt["cells"] if c["usable"] == 0]
    if dead:
        print("FAIL: no usable cycle in: " + ", ".join(f"{c['kill']}/{c['slow_kind']}" for c in dead), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
