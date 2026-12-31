-------------------------- MODULE StartRuleEntry --------------------------
(***************************************************************************)
(* Companion to ResumeContractWindow.tla.  Round 16, 31 December 2026.     *)
(*                                                                         *)
(* Question.  The window module states the start rule W2 over effects: a   *)
(* task's effect has fired only if the record of its predecessor is        *)
(* durable.  Probe 182 measures something earlier, the entry of the next   *)
(* task's body.  Are the two the same rule?                                *)
(*                                                                         *)
(* This module splits the Fire step of the window module into Enter (the   *)
(* body of the task starts) and Fire (its effect fires), for sequential    *)
(* tasks of one process, and keeps a history set of entered tasks.         *)
(*                                                                         *)
(*   EntryRule   a task has been entered only if the record of its         *)
(*               predecessor is durable          (what probe 182 measures) *)
(*   EffectRule  W2 of the window module         (what a receiver can see) *)
(*   Link        an effect has fired only for an entered task              *)
(*                                                                         *)
(* EntryRule and Link together give EffectRule, by propositional logic.    *)
(* The converse fails: a task can be entered early and not have fired yet. *)
(* So the entry rule is the stronger one, and an early entry is a          *)
(* violation that precedes every violation of W2.                          *)
(*                                                                         *)
(* Expected TLC footprint (driver 184):                                    *)
(*   reference   EntryRule, EffectRule, Link, EntryGivesEffect hold;       *)
(*               EntryOnlyWitness holds (no early entry exists)            *)
(*   earlyenter  EntryRule and EffectRule violated; Link and               *)
(*               EntryGivesEffect hold; EntryOnlyWitness violated, which   *)
(*               shows a reachable state with an early entry and no        *)
(*               violation of the effect rule yet                          *)
(* The window module and its TLAPS proof are not changed.  The step from   *)
(* this module to the window module (merging Enter and Fire) is argued in  *)
(* prose and is not mechanized.                                            *)
(***************************************************************************)
EXTENDS Naturals

CONSTANTS NTasks, MaxCrashes, FaultEarlyEnter

ASSUME /\ NTasks \in Nat \ {0}
       /\ MaxCrashes \in Nat
       /\ FaultEarlyEnter \in BOOLEAN

Tasks == 1..NTasks

VARIABLES
  cur,       \* the task the process is at, NTasks + 1 when done
  stage,     \* progress of task cur in this process: ready, entered, fired
  returned,  \* tasks that have returned in this process
  rec,       \* rec[t]: the record of task t is durable
  effects,   \* effects[t]: times the effect of t has fired (external)
  entered,   \* history: tasks whose body has been entered at least once
  crashes

vars == << cur, stage, returned, rec, effects, entered, crashes >>

Init ==
  /\ cur = 1
  /\ stage = "ready"
  /\ returned = {}
  /\ rec = [t \in Tasks |-> FALSE]
  /\ effects = [t \in Tasks |-> 0]
  /\ entered = {}
  /\ crashes = 0

(* The body of task cur starts.  The reference waits for the durable       *)
(* record of the predecessor.  The fault starts as soon as the predecessor *)
(* has returned, which is what LangGraph 1.3.6 does under durability=sync. *)
Enter ==
  /\ cur \in Tasks
  /\ stage = "ready"
  /\ ~rec[cur]
  /\ (cur > 1) => ((cur - 1) \in returned)
  /\ (cur > 1) => (rec[cur - 1] \/ FaultEarlyEnter)
  /\ stage' = "entered"
  /\ entered' = entered \cup {cur}
  /\ UNCHANGED << cur, returned, rec, effects, crashes >>

Fire ==
  /\ stage = "entered"
  /\ effects' = [effects EXCEPT ![cur] = @ + 1]
  /\ stage' = "fired"
  /\ UNCHANGED << cur, returned, rec, entered, crashes >>

(* The task returns.  Its record has been handed to the saver.             *)
Return ==
  /\ stage = "fired"
  /\ returned' = returned \cup {cur}
  /\ cur' = cur + 1
  /\ stage' = "ready"
  /\ UNCHANGED << rec, effects, entered, crashes >>

(* A task that recovery finds recorded is served from its record.          *)
Skip ==
  /\ cur \in Tasks
  /\ stage = "ready"
  /\ rec[cur]
  /\ returned' = returned \cup {cur}
  /\ cur' = cur + 1
  /\ UNCHANGED << stage, rec, effects, entered, crashes >>

(* The saver makes the record of a returned task durable, in any order.    *)
Record(t) ==
  /\ t \in returned
  /\ ~rec[t]
  /\ rec' = [rec EXCEPT ![t] = TRUE]
  /\ UNCHANGED << cur, stage, returned, effects, entered, crashes >>

FirstUnrecorded(p) ==
  /\ p \in 1..NTasks + 1
  /\ \A t \in Tasks : t < p => rec[t]
  /\ (p <= NTasks) => ~rec[p]

(* The process dies.  Memory is lost.  Recovery continues at the first     *)
(* task without a durable record.                                          *)
Crash ==
  /\ crashes < MaxCrashes
  /\ crashes' = crashes + 1
  /\ \E p \in 1..NTasks + 1 : FirstUnrecorded(p) /\ cur' = p
  /\ stage' = "ready"
  /\ returned' = {t \in Tasks : rec[t] /\ t < cur'}
  /\ UNCHANGED << rec, effects, entered >>

Next ==
  \/ Enter \/ Fire \/ Return \/ Skip
  \/ \E t \in Tasks : Record(t)
  \/ Crash

Spec == Init /\ [][Next]_vars

TypeOK ==
  /\ cur \in 1..NTasks + 1
  /\ stage \in {"ready", "entered", "fired"}
  /\ returned \subseteq Tasks
  /\ rec \in [Tasks -> BOOLEAN]
  /\ effects \in [Tasks -> Nat]
  /\ entered \subseteq Tasks
  /\ crashes \in 0..MaxCrashes

EntryRule  == \A t \in entered : (t > 1) => rec[t - 1]
EffectRule == \A t \in Tasks : (t > 1 /\ effects[t] > 0) => rec[t - 1]
Link       == \A t \in Tasks : effects[t] > 0 => t \in entered

EntryGivesEffect == (EntryRule /\ Link) => EffectRule

(* Violated exactly when some reachable state has an early entry and the   *)
(* effect rule still holds: the early entry comes first.                   *)
EntryOnlyWitness == EntryRule \/ ~EffectRule

==========================================================================
