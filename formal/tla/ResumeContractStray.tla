----------------------- MODULE ResumeContractStray -----------------------
(***************************************************************************)
(* Companion to ResumeContract.tla.  Round 16, 31 December 2026.           *)
(*                                                                         *)
(* Question.  Is effect inertness of a stray resume (CO-e) implied by      *)
(* effect exactly-once (EO)?  The base module cannot answer.  It has no    *)
(* counter for effects fired by a stray resume.  Its CO-e invariant is     *)
(* effects[IP] <= 1, which is an instance of EO, and its one stray-resume  *)
(* fault fires the gated effect a second time.  So in the base module the  *)
(* two fail together by construction.                                      *)
(*                                                                         *)
(* This module adds the counter strayFires and the invariant StrayInert,   *)
(* which is the prose definition of CO-e: a resume without fork intent     *)
(* that reaches a completed run or a consumed interrupt fires no effect.   *)
(* It adds one stray delivery that the base module lacks, a duplicate      *)
(* resume that reaches a consumed interrupt while the run is in progress.  *)
(* Under FaultStrayAdvance that delivery runs the next pending task once,  *)
(* and the run continues after it.  Every task still fires once, so EO     *)
(* holds, and a stray resume has fired an effect, so CO-e fails.           *)
(*                                                                         *)
(* Expected TLC footprint (driver 184):                                    *)
(*   reference      all seven invariants hold                              *)
(*   doubleconsume  EffectExactlyOnce, ConsumeOnce, StrayInert violated    *)
(*   strayadvance   StrayInert violated, the other six hold                *)
(* The third row is the separating model: CO-e is not implied by EO, nor   *)
(* by the conjunction of the other invariants.                             *)
(*                                                                         *)
(* The base module and its TLAPS proof are not changed.                    *)
(***************************************************************************)
EXTENDS ResumeContract

CONSTANT FaultStrayAdvance

VARIABLE strayFires

varsS == << vars, strayFires >>

InitS == Init /\ strayFires = 0

(* A duplicate resume reaches a consumed interrupt while the run is past   *)
(* the gate and not finished.  The reference ignores it.                   *)
StrayDuringRun ==
  /\ consumedVal # NoVal
  /\ ~waiting
  /\ pc \in (IP + 1)..NTasks
  /\ extraResumes < MaxExtraResumes
  /\ extraResumes' = extraResumes + 1
  /\ IF FaultStrayAdvance
     THEN /\ effects'    = [effects EXCEPT ![pc] = @ + 1]
          /\ ckpts'      = Append(ckpts, [idx |-> pc, valid |-> TRUE])
          /\ frontier'   = IF pc > frontier THEN pc ELSE frontier
          /\ pcRegress'  = (pcRegress \/ (pc <= frontier))
          /\ pc'         = pc + 1
          /\ strayFires' = strayFires + 1
     ELSE UNCHANGED << effects, ckpts, frontier, pcRegress, pc, strayFires >>
  /\ UNCHANGED << waiting, consumedVal, forkVals, forkOuts, crashes, recHist >>

(* The base stray delivery to a completed run, with its effects counted.   *)
ExtraResumeS ==
  /\ ExtraResume
  /\ strayFires' = IF FaultDoubleConsume THEN strayFires + 1 ELSE strayFires

NextS ==
  \/ (ExecTask /\ UNCHANGED strayFires)
  \/ (EmitInterrupt /\ UNCHANGED strayFires)
  \/ (\E v \in Values : Consume(v) /\ UNCHANGED strayFires)
  \/ (\E v \in Values : ForkResume(v) /\ UNCHANGED strayFires)
  \/ (CrashRecover /\ UNCHANGED strayFires)
  \/ ExtraResumeS
  \/ StrayDuringRun

SpecS == InitS /\ [][NextS]_varsS

StrayInert == strayFires = 0

==========================================================================
