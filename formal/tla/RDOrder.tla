------------------------------ MODULE RDOrder ------------------------------
(***************************************************************************)
(* Recovery determinism, order clause (RD-o), as a two-run property.       *)
(* Phase 23, 1 January 2027.                                               *)
(*                                                                         *)
(* RD-o relates two runs.  Both are killed at the same code point.  Their  *)
(* durable logs can differ, because the result write of the task that has  *)
(* just returned is handed to a pool thread and nothing orders it before   *)
(* the code point.  RD-o asks that recovery decide the same in both.       *)
(*                                                                         *)
(* The module composes two copies of one run (self-composition).  A run    *)
(* has one completed task and reaches one of two code points, the ones at  *)
(* which probes 176, 182 and 185 place their kill:                         *)
(*                                                                         *)
(*   put_entry   the entry of the checkpoint put that follows the step     *)
(*               (graph API)                                               *)
(*   next_task   the first line of the next task of the same entrypoint    *)
(*               (functional API)                                          *)
(*                                                                         *)
(* Two switches stand for the two repairs of Section 8 of the paper:       *)
(*                                                                         *)
(*   Barrier       the loop waits for the result write before it enters    *)
(*                 the checkpoint put                                      *)
(*   HandOverWait  the loop waits for the result write before the next     *)
(*                 task starts                                             *)
(*                                                                         *)
(* Recovery reads the durable log only: it runs the completed task again   *)
(* exactly when its result write is not durable.  So RD-d holds in every   *)
(* configuration by construction, and the module says so with an           *)
(* invariant.  RD-o is the interesting one.                                *)
(*                                                                         *)
(* Expected TLC footprint (probes/189_p23_formal_checks.py rdo):           *)
(*                                                                         *)
(*   Barrier  HandOverWait   RDd    RDoPut     RDoHandOver                 *)
(*   FALSE    FALSE          holds  violated   violated                    *)
(*   TRUE     FALSE          holds  holds      violated                    *)
(*   FALSE    TRUE           holds  violated   holds                       *)
(*   TRUE     TRUE           holds  holds      holds                       *)
(*                                                                         *)
(* The second row is the measured state of LangGraph 1.3.6 with the write  *)
(* barrier of probe 176.  The module is a model of the mechanism.  Nothing *)
(* here is extracted from the library.                                     *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS Barrier, HandOverWait

ASSUME /\ Barrier \in BOOLEAN
       /\ HandOverWait \in BOOLEAN

Runs   == {1, 2}
Points == {"put_entry", "next_task"}

VARIABLES
  at,        \* at[r]: "returned", "put_entry", "put_done", "next_task" or "dead"
  wDur,      \* wDur[r]: the result write of the completed task is durable
  cDur,      \* cDur[r]: the checkpoint write is durable
  died,      \* died[r]: the code point at which run r was killed, or "none"
  decision   \* decision[r]: "none", "skip" or "rerun" for the completed task

vars == << at, wDur, cDur, died, decision >>

Init ==
  /\ at = [r \in Runs |-> "returned"]
  /\ wDur = [r \in Runs |-> FALSE]
  /\ cDur = [r \in Runs |-> FALSE]
  /\ died = [r \in Runs |-> "none"]
  /\ decision = [r \in Runs |-> "none"]

(* The pool thread makes the result write durable, at any time while the   *)
(* process lives.                                                          *)
WriteResult(r) ==
  /\ at[r] # "dead"
  /\ ~wDur[r]
  /\ wDur' = [wDur EXCEPT ![r] = TRUE]
  /\ UNCHANGED << at, cDur, died, decision >>

EnterPut(r) ==
  /\ at[r] = "returned"
  /\ Barrier => wDur[r]
  /\ at' = [at EXCEPT ![r] = "put_entry"]
  /\ UNCHANGED << wDur, cDur, died, decision >>

DoPut(r) ==
  /\ at[r] = "put_entry"
  /\ cDur' = [cDur EXCEPT ![r] = TRUE]
  /\ at' = [at EXCEPT ![r] = "put_done"]
  /\ UNCHANGED << wDur, died, decision >>

NextTask(r) ==
  /\ at[r] = "returned"
  /\ HandOverWait => wDur[r]
  /\ at' = [at EXCEPT ![r] = "next_task"]
  /\ UNCHANGED << wDur, cDur, died, decision >>

(* The process is killed at one of the two code points.  Recovery then     *)
(* reads the durable log and decides.                                      *)
Kill(r) ==
  /\ at[r] \in Points
  /\ died' = [died EXCEPT ![r] = at[r]]
  /\ at' = [at EXCEPT ![r] = "dead"]
  /\ decision' = [decision EXCEPT ![r] = IF wDur[r] THEN "skip" ELSE "rerun"]
  /\ UNCHANGED << wDur, cDur >>

Next ==
  \E r \in Runs :
    WriteResult(r) \/ EnterPut(r) \/ DoPut(r) \/ NextTask(r) \/ Kill(r)

Spec == Init /\ [][Next]_vars

TypeOK ==
  /\ at \in [Runs -> {"returned", "put_entry", "put_done", "next_task", "dead"}]
  /\ wDur \in [Runs -> BOOLEAN]
  /\ cDur \in [Runs -> BOOLEAN]
  /\ died \in [Runs -> Points \cup {"none"}]
  /\ decision \in [Runs -> {"none", "skip", "rerun"}]

(* RD-d: two recoveries from identical durable logs decide the same.       *)
RDd ==
  \A a, b \in Runs :
    (died[a] # "none" /\ died[b] # "none" /\ wDur[a] = wDur[b] /\ cDur[a] = cDur[b])
      => decision[a] = decision[b]

(* RD-o at one code point: two runs killed there decide the same.          *)
RDoAt(p) ==
  \A a, b \in Runs :
    (died[a] = p /\ died[b] = p) => decision[a] = decision[b]

RDoPut      == RDoAt("put_entry")
RDoHandOver == RDoAt("next_task")

=============================================================================
