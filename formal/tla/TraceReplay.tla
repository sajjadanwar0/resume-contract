---------------------------- MODULE TraceReplay ----------------------------
(***************************************************************************)
(* Replays one recorded execution against StartRuleEntry.tla.              *)
(* Phase 23, 1 January 2027.                                               *)
(*                                                                         *)
(* Probe 187 logs five kinds of event per kill cycle, with one clock:      *)
(*                                                                         *)
(*   E t   the body of task t is entered            -> action Enter        *)
(*   F t   the effect of task t has been committed  -> action Fire         *)
(*   T t   the body of task t returns               -> action Return       *)
(*   R t   the record of task t is durable          -> action Record(t)    *)
(*   K     the process is killed                    -> action Crash        *)
(*                                                                         *)
(* Skip (a recorded task is served from its record) has no event: the      *)
(* body is not entered.  It is the one hidden step.                        *)
(*                                                                         *)
(* A trace is accepted when the model can take its events in order, with   *)
(* hidden Skip steps in between.  TLC reports acceptance as a violation of *)
(* NotAccepted.  The driver checks every trace twice: with FaultEarlyEnter *)
(* FALSE (the reference, which keeps the start rule) and TRUE.  A trace    *)
(* that neither accepts is behavior the model does not have.               *)
(*                                                                         *)
(* Driver: probes/189_p23_formal_checks.py replay.                         *)
(***************************************************************************)
EXTENDS StartRuleEntry, Sequences, TLC

CONSTANT Trace          \* a sequence of << kind, task >>; task is 0 for K

VARIABLE i              \* index of the next event to replay

tvars == << cur, stage, returned, rec, effects, entered, crashes, i >>

TInit == Init /\ i = 1

Step(e) ==
  \/ /\ e[1] = "E" /\ cur = e[2] /\ Enter
  \/ /\ e[1] = "F" /\ cur = e[2] /\ Fire
  \/ /\ e[1] = "T" /\ cur = e[2] /\ Return
  \/ /\ e[1] = "R" /\ Record(e[2])
  \/ /\ e[1] = "K" /\ Crash

(* PrintT reports how far the replay got.  For a rejected trace the driver  *)
(* reads the largest index printed: the next event is the first one the    *)
(* model cannot take.                                                      *)
TNext ==
  \/ /\ i <= Len(Trace)
     /\ Step(Trace[i])
     /\ i' = i + 1
     /\ PrintT(<<"replayed", i>>)
  \/ /\ Skip
     /\ i' = i

TSpec == TInit /\ [][TNext]_tvars

NotAccepted == i <= Len(Trace)

=============================================================================
