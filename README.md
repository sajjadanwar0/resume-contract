# resume-contract

When a workflow or an AI agent is paused and later resumed, what may run again? This
repository tests that question on real frameworks and provides a repair.

It is the artifact for the paper *Resume Means Resume: A Machine-Checked Conformance
Contract for Checkpoint, Interrupt, and Resume Semantics in Workflow Persistence Layers*
([arXiv:2608.03836](https://arxiv.org/abs/2608.03836)).

The contract has six properties:

| Property | Meaning |
|---|---|
| PC | prefix continuation |
| EO | effect exactly-once |
| FD | fork determinism |
| CV | checkpoint validity |
| CO | consume-once |
| RD | recovery determinism |

The repository has three parts:

1. **A machine-checked TLA+ model.** In TLC, the reference and liveness configurations are
   clean on all six invariants. Each of the five single-fault configurations gives exactly
   the counterexample it targets. There is also a two-configuration LangGraph fork
   submodel, a consume-count model (`R11_ConsumeCount.tla`) and an independence matrix for
   each invariant. TLAPS proves the reference conjunction without bounds: 196 obligations,
   zero failed. The receipt is under `formal/tla/tlaps/`.
2. **A conformance harness.** It is deterministic and uses no LLM and no timing. It covers
   LangGraph, LlamaIndex Workflows, CrewAI, AutoGen AgentChat and pydantic-graph at pinned
   releases. It also has live cells that need API keys, a cross-host race replication over a
   networked PostgreSQL server, and a sweep across earlier and later framework versions
   (`results/sweep/`).
3. **`remit`, the reference resume sequencer and effect ledger.** Its Verus suite is fully
   discharged: 35 spec-mode and 18 exec-mode items, 0 errors. Falsifiability certificates
   are under `crates/remit/proof/negative/`. The verified recover core is line-identical to
   the shipped Rust. CI checks this with `n3_sync_check.sh`.

## Availability

The repair artifact is published on PyPI:

```bash
pip install remit-contract        # v0.1.2 = current build
```

v0.1.0 is the baseline build evaluated in the paper's main matrix. v0.1.2 adds an optional
cross-process consumption gate, off by default, which the paper's cross-process sections
evaluate. There is a prebuilt `abi3` wheel for CPython >= 3.9 on x86_64 manylinux2014.
Other platforms use the source distribution. Published v0.1.0 artifacts, sha256:

```
2aed2cbfc56e1725fbb0ac98a665d23058d518544642309d223759d0746fc58d  wheel
566aa0b76da674bbf3785084a520458ac56f4578fa27a234131ef74076c9d146  sdist
```

The package source is in `remit-contract/`. Its README documents the API, the tested
versions and the verification chain. Releases are automated in
`remit-contract/.github/workflows/release.yml`.

## Single-command audit

`./reproduce.sh` checks every main number against committed data, in six stages:

1. The TLC verification matrix.
2. The committed matrix receipts, the IndCheck matrix and the TLAPS receipt.
3. The full `matrix.toml` conformance plan, compared with committed baselines. Probes that
   need live models are skipped without API keys.
4. The remit invariant, conformance and concurrency tests, and the line-identical core gate.
5. The Verus proofs. If `verus` is not installed, the script says so and skips them.
6. The negative certificates, which must fail in exactly the expected way.

Use `./reproduce.sh --tlc-only` to skip the Python environments and Rust.

## Layout

```
Cargo.toml                 Rust workspace root (crates/remit)
crates/remit/              reference sequencer + append-only effect ledger;
                           proof/ holds the Verus suite (+ negative/)
                           and VERIFICATION.md, the correspondence ledger
remit-contract/            the published PyPI package (Rust core + PyO3
                           bindings + decision-free LangGraph shim)
pyproject.toml             root uv project: harness package `conformance`
envs/                      ONE ENV = ONE MATRIX CELL (framework@version);
                           per-cell uv projects, incl. version-suffixed
                           regression cells and the live/durable variants
harness/conformance/       runner.py: executes matrix.toml through the env
                           projects, audits stable verdict fields vs
                           committed baselines
matrix.toml                probe -> env plan
probes/                    numbered probes, verbatim receipts (113..174;
                           exp* = experiment drivers, mutants.json = the
                           harness-mutation operator manifest)
formal/tla/                ResumeContract.tla, R11_ConsumeCount.tla,
                           LangGraphFork.tla, IndCheck.tla, the TLC
                           configurations reproduce.sh drives, the
                           independence-matrix receipts, and tlaps/
                           (ResumeContractProofs.tla + discharge receipt)
results/                   committed evidence, one subdirectory per
                           campaign (pilot, matrix, live, regression,
                           revision, r12, sweep, tla, engines, mutation,
                           multiproc, oracle, parkkill, sigkill), with
                           generated manifests
sweep_nonlg.sh             release sweep of the non-LangGraph headline
                           cells (back- and forward-versions; receipts +
                           release-date dump into results/sweep/)
n3_sync_check.sh           byte-level gate: verified exec recover body ==
                           shipped lib.rs body
reproduce.sh               single-command audit (stages [1]..[6])
```

**Why each framework has its own environment.** The paper needs results tied to exact
framework versions. The matrix also compares versions: for example, langgraph 1.1.x and
1.2.x are separate cells. A uv *workspace* forces one shared resolution, while separate
projects give each cell its own pins. The cells contain only framework pins and no local
path dependencies. Probes import only their framework, and the harness always runs from the
ROOT environment.

## Security posture

The environments under `envs/` are frozen on purpose. Each one pins the exact framework
release that a probe measured. Those pins are never updated, because the paper's receipts
mean nothing against another version. Dependency alerts on `envs/*` lockfiles are therefore
expected, and are dismissed with a stated reason.

Alerts against the artifact's own runtime (root manifests, the Rust workspaces, CI actions)
are fixed promptly. For example, the published package's PyO3 was raised to the patched
version before release. Nothing in this repository is a deployable service.

## Prerequisites

* uv >= 0.4 (https://docs.astral.sh/uv/). It manages Python 3.12 itself, so no system Python
  setup is needed.
* Java >= 11 for TLC. `reproduce.sh` fetches `tla2tools.jar` on the first run.
* Rust. `crates/remit` builds on rustc >= 1.75. The published package workspace
  (`remit-contract/`, lockfile v4) needs rustc >= 1.83. On Ubuntu 24.04, install it with
  `apt install rustc-1.83 cargo-1.83`, or use rustup.
* Verus (optional). Without `verus` on PATH, the proof stage is skipped and the script says so.

## Step-by-step setup

```bash
git clone https://github.com/sajjadanwar0/resume-contract
cd resume-contract

./reproduce.sh --tlc-only                    # model checking only
cargo test --workspace                       # remit tests
uv sync
uv run python -m conformance.runner --plan matrix.toml   # conformance plan
./reproduce.sh                               # everything at once
```

Run a single probe in its pinned cell:

```bash
uv run --project envs/langgraph python probes/113_p1_langgraph_regressions.py
```

## PyCharm setup

1. **Open** the repo root as the project.
2. **Interpreters** (Settings > Project > Python Interpreter > Add
   Interpreter > *Add Local Interpreter* > **uv**): add one interpreter
   for each uv project you work in: the repo root, plus each `envs/<cell>` you touch. Keep the
   **root** env as the project default, because it owns the harness and the dev tools.
3. **Sources**: mark `harness/` as a *Sources Root* so `import conformance`
   resolves in the editor.
4. **Run configurations**: per probe, *Script* = the probe file, *Working
   directory* = repo root, *Interpreter* = that probe's env (per
   `matrix.toml`); plus one config running module `conformance.runner`
   with `--plan matrix.toml` on the root interpreter.
5. Exclude `envs/*/.venv`, `.venv`, and `target/` from indexing.

## RustRover setup

1. **Open** the repo root; the Cargo workspace attaches from
   `./Cargo.toml` (`crates/remit`). Open `remit-contract/` separately for
   the package workspace.
2. Toolchains: `crates/remit` on any stable >= 1.75; `remit-contract/`
   needs >= 1.83 (see Prerequisites).
3. **Run**: gutter runners on the tests, or a Cargo configuration with
   `test --workspace`.
4. The repo carries no paper sources by design.

## Workflows

**Extend the matrix.** One new cell = one directory:

```bash
cp -r envs/langgraph envs/<framework>   # edit its pyproject: name + pin
uv sync --project envs/<framework>
# add the probe under probes/NNN_*.py, register it in matrix.toml,
# generate its baseline once:
uv run python -m conformance.runner --plan matrix.toml --update
```

To compare versions, use the same steps with the version in the folder name
(`envs/langgraph-1.1/`).

**Release sweep.** `./sweep_nonlg.sh` re-runs the main non-LangGraph probes on earlier and later
releases. It does not repeat a receipt that exists. `--versions <pkg>` lists the final
releases. `--summary` judges the committed receipts again, including JSON mixed into other
framework output.

**Update baselines on purpose.** Run the runner with `--update`, review the diff, and commit.
Git history keeps every earlier baseline. The audit exists to catch changes in the
frameworks, and such a change is a finding.

**Packaged artifact.** `remit-contract/` is the published package (PyPI: `remit-contract`). Its
README covers the API and pins, and its `VERIFICATION.md` covers the verification chain.
Releases run through the committed trusted-publishing workflow.

## Conventions

* American English, and ASCII only in artifacts.
* Files are kept complete. Git holds the history, not filename suffixes.
* Numbered probes and scripts continue from the highest committed number.
* Every audit compares against committed baselines.
* Probe verdicts are deterministic and use no LLM and no timing. If a verdict changes, a
  package version changed.

## TLC reproduction note

If you call TLC directly on the shipped `.cfg` files, pass `-deadlock` (or set
`CHECK_DEADLOCK FALSE` in the cfg). Without it, the raw R0 run stops at 71/51 with a harmless
deadlock before it reaches the paper's total of 87/59. `reproduce.sh` passes the flag.

## Citation

```bibtex
@misc{khan2026resume,
  author        = {Khan, Sajjad},
  title         = {Resume Means Resume: A Machine-Checked Conformance Contract
                   for Checkpoint, Interrupt, and Resume Semantics in Workflow
                   Persistence Layers},
  year          = {2026},
  eprint        = {2608.03836},
  archivePrefix = {arXiv},
  url           = {https://arxiv.org/abs/2608.03836}
}
```

## License

MIT. See [LICENSE](LICENSE).
