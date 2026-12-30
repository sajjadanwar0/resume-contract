------------------------ MODULE ResumeContractWindow ------------------------
(***************************************************************************)
(* Reference model of the resume plane with the effect of a task and its   *)
(* durable completion record as two separate steps, and a crash allowed    *)
(* between them.                                                           *)
(*                                                                         *)
(*   pc      next task of the running incarnation (volatile)               *)
(*   rec[t]  task t has a durable completion record (durable)              *)
(*   window  the tasks t < pc with no record: fired, not yet recorded      *)
(*                                                                         *)
(* Revision of 29 December 2026.  The first version kept a frontier and    *)
(* assumed that records become durable in task order.  Probe 181 observed  *)
(* a later task durable while an earlier one was lost, so the record is    *)
(* now one flag per task and Record may pick any task of the window.       *)
(* Recovery continues at the first unrecorded task and passes over later   *)
(* recorded tasks, serving their results from the record (Skip).           *)
(*                                                                         *)
(* Two recovery policies are modeled.  The reference policy re-executes    *)
(* every unrecorded task (at-least-once).  PolicySkipStarted writes a      *)
(* durable intent before the effect and never re-executes a task whose     *)
(* intent is durable (at-most-once).                                       *)
(***************************************************************************)
EXTENDS Naturals, Sequences

CONSTANTS
  NTasks,
  IP,
  Values,
  NoVal,
  MaxResumes,
  MaxCrashes,
  MaxExtraResumes,
  FaultReplay,
  FaultForkIgnore,
  FaultInvalidPersist,
  FaultNondetRecovery,
  FaultDoubleConsume,
  FaultPrefixReplay,
  FaultLateRecord,
  PolicySkipStarted

ASSUME /\ NTasks \in Nat \ {0}
       /\ IP \in 2..NTasks
       /\ NoVal \notin Values
       /\ MaxResumes \in Nat /\ MaxCrashes \in Nat /\ MaxExtraResumes \in Nat
       /\ ~(PolicySkipStarted /\ FaultLateRecord)
       /\ ~(PolicySkipStarted /\ (FaultReplay \/ FaultNondetRecovery
                                    \/ FaultPrefixReplay))

Tasks == 1..NTasks

VARIABLES
  pc,
  effects,
  ckpts,
  rec,
  waiting,
  consumedVal,
  forkVals,
  forkOuts,
  crashes,
  recHist,
  extraResumes,
  pcRegress,
  started,
  lost,
  multiLoss,
  strayFires,
  ignore,
  staleSucc

vars == << pc, effects, ckpts, rec, waiting, consumedVal, forkVals,
           forkOuts, crashes, recHist, extraResumes, pcRegress, started,
           lost, multiLoss, strayFires, ignore, staleSucc >>

f(v) == <<v>>

AllBefore(p) == \A t \in Tasks : t < p => rec[t]
Complete     == \A t \in Tasks : rec[t]

--------------------------------------------------------------------------
Init ==
  /\ pc           = 1
  /\ effects      = [t \in Tasks |-> 0]
  /\ ckpts        = << >>
  /\ rec          = [t \in Tasks |-> FALSE]
  /\ waiting      = FALSE
  /\ consumedVal  = NoVal
  /\ forkVals     = << >>
  /\ forkOuts     = << >>
  /\ crashes      = 0
  /\ recHist      = << >>
  /\ extraResumes = 0
  /\ pcRegress    = FALSE
  /\ started      = 0
  /\ lost         = [t \in Tasks |-> 0]
  /\ multiLoss    = FALSE
  /\ strayFires   = 0
  /\ ignore       = FALSE
  /\ staleSucc    = FALSE

(* A task may start only when every earlier task has a durable record.     *)
(* FaultLateRecord removes this guard.                                     *)
MayStart == FaultLateRecord \/ AllBefore(pc)

GateOpen == (pc = IP) => (consumedVal # NoVal)

(* At-most-once policy only: the intent to run task pc becomes durable.    *)
Begin ==
  /\ PolicySkipStarted
  /\ pc \in Tasks
  /\ ~waiting
  /\ GateOpen
  /\ MayStart
  /\ ~rec[pc]
  /\ started < pc
  /\ started' = pc
  /\ UNCHANGED << pc, effects, ckpts, rec, waiting, consumedVal, forkVals,
                  forkOuts, crashes, recHist, extraResumes, pcRegress, lost,
                  multiLoss, strayFires, ignore, staleSucc >>

(* The external effect of task pc fires.  Nothing durable changes.  A      *)
(* recorded task fires again only in an incarnation that ignores records.  *)
Fire ==
  /\ pc \in Tasks
  /\ ~waiting
  /\ GateOpen
  /\ MayStart
  /\ ~rec[pc] \/ ignore
  /\ PolicySkipStarted => started >= pc
  /\ effects'   = [effects EXCEPT ![pc] =
                     IF FaultPrefixReplay /\ pc = IP /\ rec[pc]
                     THEN @ ELSE @ + 1]
  /\ pcRegress' = (pcRegress \/ rec[pc])
  /\ staleSucc' = (staleSucc \/ (~ignore /\ \E u \in Tasks : u > pc /\ rec[u]))
  /\ pc'        = pc + 1
  /\ UNCHANGED << ckpts, rec, waiting, consumedVal, forkVals, forkOuts,
                  crashes, recHist, extraResumes, started, lost, multiLoss,
                  strayFires, ignore >>

(* A recorded task is passed over: its result is served from the record.   *)
Skip ==
  /\ pc \in Tasks
  /\ ~waiting
  /\ rec[pc]
  /\ ~ignore
  /\ pc' = pc + 1
  /\ UNCHANGED << effects, ckpts, rec, waiting, consumedVal, forkVals,
                  forkOuts, crashes, recHist, extraResumes, pcRegress,
                  started, lost, multiLoss, strayFires, ignore, staleSucc >>

(* The completion record of one task in the window becomes durable.        *)
Record ==
  \E t \in Tasks :
    /\ t < pc
    /\ ~rec[t]
    /\ rec'   = [rec EXCEPT ![t] = TRUE]
    /\ ckpts' = Append(ckpts,
                   [idx   |-> t,
                    valid |-> ~(FaultInvalidPersist /\ t = NTasks)])
    /\ UNCHANGED << pc, effects, waiting, consumedVal, forkVals, forkOuts,
                    crashes, recHist, extraResumes, pcRegress, started, lost,
                    multiLoss, strayFires, ignore, staleSucc >>

(* The gated task starts by parking.  It obeys the same start rule.         *)
EmitInterrupt ==
  /\ pc = IP
  /\ ~waiting
  /\ consumedVal = NoVal
  /\ MayStart
  /\ waiting' = TRUE
  /\ UNCHANGED << pc, effects, ckpts, rec, consumedVal, forkVals,
                  forkOuts, crashes, recHist, extraResumes, pcRegress,
                  started, lost, multiLoss, strayFires, ignore, staleSucc >>

(* The resume value becomes durable and the gate opens.  The gated effect  *)
(* itself fires in Fire, so a crash can separate the two.                  *)
Consume(v) ==
  /\ waiting
  /\ Len(forkVals) < MaxResumes
  /\ waiting'     = FALSE
  /\ consumedVal' = v
  /\ forkVals'    = Append(forkVals, v)
  /\ forkOuts'    = Append(forkOuts, f(v))
  /\ UNCHANGED << pc, effects, ckpts, rec, crashes, recHist,
                  extraResumes, pcRegress, started, lost, multiLoss,
                  strayFires, ignore, staleSucc >>

ForkResume(v) ==
  /\ consumedVal # NoVal
  /\ Len(forkVals) < MaxResumes
  /\ forkVals' = Append(forkVals, v)
  /\ forkOuts' = Append(forkOuts,
                        IF FaultForkIgnore THEN forkOuts[1] ELSE f(v))
  /\ UNCHANGED << pc, effects, ckpts, rec, waiting, consumedVal,
                  crashes, recHist, extraResumes, pcRegress, started, lost,
                  multiLoss, strayFires, ignore, staleSucc >>

(* Where a recovery that honors the records continues: the first task with *)
(* no record, or past the end when every task is recorded.                 *)
FirstUnrecorded(p) ==
  /\ p \in 1..NTasks + 1
  /\ AllBefore(p)
  /\ (p <= NTasks) => ~rec[p]

(* Process death.  Volatile state is lost: every task in the window loses  *)
(* its completion.  Recovery then chooses where to continue.               *)
Crash ==
  /\ crashes < MaxCrashes
  /\ ~waiting
  /\ ~Complete
  /\ crashes'   = crashes + 1
  /\ lost'      = [t \in Tasks |->
                     IF t < pc /\ ~rec[t] THEN lost[t] + 1 ELSE lost[t]]
  /\ multiLoss' = (multiLoss \/ (\E s, t \in Tasks :
                                    s < t /\ t < pc /\ ~rec[s] /\ ~rec[t]))
  /\ \/ /\ ~FaultReplay /\ ~FaultNondetRecovery /\ ~FaultPrefixReplay
        /\ ~PolicySkipStarted
        /\ \E p \in 1..NTasks + 1 : FirstUnrecorded(p) /\ pc' = p
        /\ ignore' = FALSE
        /\ recHist' = Append(recHist,
                        [dur |-> rec, st |-> started, dec |-> "skip"])
        /\ UNCHANGED << rec, ckpts >>
     \/ /\ PolicySkipStarted
        /\ started \in Tasks /\ ~rec[started]
        /\ rec'     = [rec EXCEPT ![started] = TRUE]
        /\ ckpts'   = Append(ckpts, [idx |-> started, valid |-> TRUE])
        /\ pc'      = started + 1
        /\ ignore'  = FALSE
        /\ recHist' = Append(recHist,
                        [dur |-> rec, st |-> started, dec |-> "presume"])
     \/ /\ PolicySkipStarted
        /\ ~(started \in Tasks /\ ~rec[started])
        /\ \E p \in 1..NTasks + 1 : FirstUnrecorded(p) /\ pc' = p
        /\ ignore' = FALSE
        /\ recHist' = Append(recHist,
                        [dur |-> rec, st |-> started, dec |-> "skip"])
        /\ UNCHANGED << rec, ckpts >>
     \/ /\ FaultReplay
        /\ pc'      = 1
        /\ ignore'  = TRUE
        /\ recHist' = Append(recHist,
                        [dur |-> rec, st |-> started, dec |-> "replay"])
        /\ UNCHANGED << rec, ckpts >>
     \/ /\ FaultPrefixReplay
        /\ pc'      = 1
        /\ ignore'  = TRUE
        /\ recHist' = Append(recHist,
                        [dur |-> rec, st |-> started,
                         dec |-> "prefixreplay"])
        /\ UNCHANGED << rec, ckpts >>
     \/ /\ FaultNondetRecovery
        /\ \E d \in (IF \E t \in Tasks : rec[t]
                     THEN {"skip", "reexec"} ELSE {"skip"}) :
             /\ ignore' = (d = "reexec")
             /\ IF d = "reexec" THEN pc' = 1
                ELSE \E p \in 1..NTasks + 1 : FirstUnrecorded(p) /\ pc' = p
             /\ recHist' = Append(recHist,
                             [dur |-> rec, st |-> started, dec |-> d])
        /\ UNCHANGED << rec, ckpts >>
  /\ UNCHANGED << effects, waiting, consumedVal, forkVals, forkOuts,
                  extraResumes, pcRegress, started, strayFires, staleSucc >>

ExtraResume ==
  /\ pc = NTasks + 1
  /\ extraResumes < MaxExtraResumes
  /\ extraResumes' = extraResumes + 1
  /\ effects'    = IF FaultDoubleConsume
                   THEN [effects EXCEPT ![IP] = @ + 1]
                   ELSE effects
  /\ strayFires' = IF FaultDoubleConsume THEN strayFires + 1 ELSE strayFires
  /\ UNCHANGED << pc, ckpts, rec, waiting, consumedVal, forkVals,
                  forkOuts, crashes, recHist, pcRegress, started, lost,
                  multiLoss, ignore, staleSucc >>

Next ==
  \/ Begin
  \/ Fire
  \/ Skip
  \/ Record
  \/ EmitInterrupt
  \/ \E v \in Values : Consume(v)
  \/ \E v \in Values : ForkResume(v)
  \/ Crash
  \/ ExtraResume

Spec == Init /\ [][Next]_vars

(* Liveness.  Environment assumptions: a resume value eventually arrives   *)
(* while the run is parked (Consume is in Progress), and crashes are       *)
(* finitely many (MaxCrashes).  The system obligation is that the steps in *)
(* Progress are taken when they stay enabled.                              *)
Progress ==
  \/ Begin
  \/ Fire
  \/ Skip
  \/ Record
  \/ EmitInterrupt
  \/ \E v \in Values : Consume(v)

FairSpec == Init /\ [][Next]_vars /\ WF_vars(Progress)
EventuallyCompletes == <>(pc = NTasks + 1 /\ Complete)

--------------------------------------------------------------------------
TypeOK ==
  /\ pc \in 1..NTasks + 1
  /\ effects \in [Tasks -> Nat]
  /\ rec \in [Tasks -> BOOLEAN]
  /\ waiting \in BOOLEAN
  /\ consumedVal \in Values \cup {NoVal}
  /\ crashes \in 0..MaxCrashes
  /\ extraResumes \in 0..MaxExtraResumes
  /\ pcRegress \in BOOLEAN
  /\ started \in 0..NTasks
  /\ lost \in [Tasks -> Nat]
  /\ multiLoss \in BOOLEAN
  /\ strayFires \in Nat
  /\ ignore \in BOOLEAN
  /\ staleSucc \in BOOLEAN

(* W1.  An effect fires once, plus at most once more for each crash that   *)
(* found the task inside its own window.                                   *)
EffectWindowBound == \A t \in Tasks : effects[t] <= 1 + lost[t]

(* W2.  Output commit: a task starts only after the record of its          *)
(* predecessor is durable.                                                 *)
DurableBeforeSuccessor ==
  \A t \in Tasks : (t > 1 /\ effects[t] > 0) => rec[t - 1]

(* W3.  No crash loses the completion of two tasks.                        *)
SingleLoss == ~multiLoss

(* W4.  Records are durable in task order: no task is recorded while its   *)
(* predecessor is not.                                                     *)
PrefixClosed == \A t \in Tasks : (t > 1 /\ rec[t]) => rec[t - 1]

(* W5.  No task is executed again while a later task keeps a result that   *)
(* was computed from the earlier execution.                                *)
NoStaleSuccessor == ~staleSucc

PrefixConsistency  == ~pcRegress
ForkDeterminism    == \A k \in 1..Len(forkOuts) :
                         forkOuts[k] = f(forkVals[k])
CheckpointValidity == \A k \in 1..Len(ckpts) : ckpts[k].valid
StrayInert         == strayFires = 0
RecoveryDeterminism ==
  \A i, j \in 1..Len(recHist) :
     (recHist[i].dur = recHist[j].dur /\ recHist[i].st = recHist[j].st)
       => recHist[i].dec = recHist[j].dec

(* At-least-once at completion: a finished run has fired every effect.     *)
NoLostEffect == (pc = NTasks + 1) => \A t \in Tasks : effects[t] >= 1

(* The classical exactly-once bound.  It is NOT part of the contract: the  *)
(* reference policy violates it after a crash inside a window, and the     *)
(* at-most-once policy keeps it only by giving up NoLostEffect.            *)
EffectAtMostOnce == \A t \in Tasks : effects[t] <= 1

(* Reachability witnesses under PolicySkipStarted.  TLC reports both as    *)
(* violated, so two states with the same durable part (the intent of a     *)
(* task is durable, its record is not) are reachable: one in which the     *)
(* effect has not fired and one in which it has.                           *)
NoIntentUnfired ==
  ~(\E t \in Tasks : started = t /\ ~rec[t] /\ crashes = 0
                     /\ effects[t] = 0)
NoIntentFired ==
  ~(\E t \in Tasks : started = t /\ ~rec[t] /\ crashes = 0
                     /\ effects[t] = 1)

===============================================================================
