------------------------ MODULE StartRuleEntryProofs ------------------------
(***************************************************************************)
(* TLAPS proofs for StartRuleEntry.tla.  Phase 23, 1 January 2027.         *)
(*                                                                         *)
(* Until this phase the entry form of the start rule was model-checked     *)
(* only, at three tasks and two crashes.  This module proves it for every  *)
(* number of tasks and of crashes.                                         *)
(*                                                                         *)
(* In every configuration, with or without the fault:                      *)
(*   EntryGivesEffectAlways   EntryRule /\ Link => EffectRule, in any      *)
(*                            state.  The converse is false (see           *)
(*                            StartRuleEntry.tla).                         *)
(*   LinkAlways               Link holds in every reachable state.         *)
(*   EffectNeedsEntry         so a state that violates the effect rule     *)
(*                            violates the entry rule: no effect-form      *)
(*                            violation without an early entry.            *)
(*                                                                         *)
(* In the reference (FaultEarlyEnter FALSE):                               *)
(*   EntrySafety              every reachable state satisfies EntryRule,   *)
(*                            Link, EffectRule, PrefixClosed and OneOpen.  *)
(*                                                                         *)
(* OneOpen is the entry-level form of the one-task window: under the       *)
(* start rule a crash can lose one completion and no more.                 *)
(*                                                                         *)
(* Not proved here: the step from this module to the window module         *)
(* (merging Enter and Fire).  It stays a prose argument.                   *)
(***************************************************************************)
EXTENDS StartRuleEntryFacts, TLAPS

Reference == ~FaultEarlyEnter

(* The assumption of StartRuleEntry.tla, restated under a name so that the  *)
(* proofs can cite it (the same pattern as ResumeContractWindowProofs.tla).*)
ASSUME ConstAssumption ==
  /\ NTasks \in Nat \ {0}
  /\ MaxCrashes \in Nat
  /\ FaultEarlyEnter \in BOOLEAN

LEMMA ConstFacts == NTasks \in Nat /\ NTasks >= 1 /\ MaxCrashes \in Nat
  BY ConstAssumption

(* A body that has been entered belongs to a real task, and that task is   *)
(* in the history set.                                                     *)
StageFact == stage \in {"entered", "fired"} => (cur \in Tasks /\ cur \in entered)

(* A task has returned only if the record of its predecessor is durable.   *)
ReturnedFact == \A t \in returned : (t > 1) => rec[t - 1]

(***************************************************************************)
(* Part 1.  Every configuration.                                           *)
(***************************************************************************)
THEOREM EntryGivesEffectAlways == (EntryRule /\ Link) => EffectRule
  BY DEF EntryRule, Link, EffectRule, Tasks

LinkInv == TypeOK /\ Link /\ StageFact

THEOREM LinkInitiation == Init => LinkInv
  BY ConstFacts DEF Init, LinkInv, TypeOK, Link, StageFact, Tasks

THEOREM LinkConsecution == LinkInv /\ [Next]_vars => LinkInv'
<1> SUFFICES ASSUME LinkInv, [Next]_vars PROVE LinkInv'
  OBVIOUS
<1> USE ConstFacts DEF Tasks
<1>1. CASE Enter
  BY <1>1 DEF Enter, LinkInv, TypeOK, Link, StageFact
<1>2. CASE Fire
  BY <1>2 DEF Fire, LinkInv, TypeOK, Link, StageFact
<1>3. CASE Return
  BY <1>3 DEF Return, LinkInv, TypeOK, Link, StageFact
<1>4. CASE Skip
  BY <1>4 DEF Skip, LinkInv, TypeOK, Link, StageFact
<1>5. CASE \E t \in Tasks : Record(t)
  BY <1>5 DEF Record, LinkInv, TypeOK, Link, StageFact
<1>6. CASE Crash
  BY <1>6 DEF Crash, FirstUnrecorded, LinkInv, TypeOK, Link, StageFact
<1>7. CASE UNCHANGED vars
  BY <1>7 DEF vars, LinkInv, TypeOK, Link, StageFact
<1>8. QED
  BY <1>1, <1>2, <1>3, <1>4, <1>5, <1>6, <1>7 DEF Next

THEOREM LinkAlways == Spec => []Link
<1>1. Init => LinkInv                          BY LinkInitiation
<1>2. LinkInv /\ [Next]_vars => LinkInv'       BY LinkConsecution
<1>3. Spec => []LinkInv                        BY <1>1, <1>2, PTL DEF Spec
<1>4. LinkInv => Link                          BY DEF LinkInv
<1>5. QED                                      BY <1>3, <1>4, PTL

THEOREM EffectNeedsEntry == Spec => [](~EffectRule => ~EntryRule)
<1>1. Spec => []Link                           BY LinkAlways
<1>2. Link => (~EffectRule => ~EntryRule)      BY EntryGivesEffectAlways
<1>3. QED                                      BY <1>1, <1>2, PTL

(***************************************************************************)
(* Part 2.  The reference.                                                 *)
(***************************************************************************)
Inv ==
  /\ TypeOK
  /\ EntryRule
  /\ Link
  /\ StageFact
  /\ PrefixClosed
  /\ ReturnedFact
  /\ OneOpen

THEOREM Initiation == Init => Inv
  BY ConstFacts DEF Init, Inv, TypeOK, EntryRule, Link, StageFact, PrefixClosed,
                    ReturnedFact, OneOpen, Tasks

THEOREM Consecution == ASSUME Reference PROVE Inv /\ [Next]_vars => Inv'
<1> SUFFICES ASSUME Inv, [Next]_vars PROVE Inv'
  OBVIOUS
<1> USE ConstFacts DEF Reference, Tasks
<1>1. CASE Enter
  BY <1>1 DEF Enter, Inv, TypeOK, EntryRule, Link, StageFact, PrefixClosed,
              ReturnedFact, OneOpen
<1>2. CASE Fire
  BY <1>2 DEF Fire, Inv, TypeOK, EntryRule, Link, StageFact, PrefixClosed,
              ReturnedFact, OneOpen
<1>3. CASE Return
  BY <1>3 DEF Return, Inv, TypeOK, EntryRule, Link, StageFact, PrefixClosed,
              ReturnedFact, OneOpen
<1>4. CASE Skip
  BY <1>4 DEF Skip, Inv, TypeOK, EntryRule, Link, StageFact, PrefixClosed,
              ReturnedFact, OneOpen
<1>5. CASE \E t \in Tasks : Record(t)
  BY <1>5 DEF Record, Inv, TypeOK, EntryRule, Link, StageFact, PrefixClosed,
              ReturnedFact, OneOpen
<1>6. CASE Crash
  BY <1>6 DEF Crash, FirstUnrecorded, Inv, TypeOK, EntryRule, Link, StageFact,
              PrefixClosed, ReturnedFact, OneOpen
<1>7. CASE UNCHANGED vars
  BY <1>7 DEF vars, Inv, TypeOK, EntryRule, Link, StageFact, PrefixClosed,
              ReturnedFact, OneOpen
<1>8. QED
  BY <1>1, <1>2, <1>3, <1>4, <1>5, <1>6, <1>7 DEF Next

EntryConjunction == EntryRule /\ Link /\ EffectRule /\ PrefixClosed /\ OneOpen

THEOREM Sufficiency == Inv => EntryConjunction
  BY EntryGivesEffectAlways DEF Inv, EntryConjunction

THEOREM EntrySafety == ASSUME Reference PROVE Spec => []EntryConjunction
<1>1. Init => Inv                        BY Initiation
<1>2. Inv /\ [Next]_vars => Inv'         BY Consecution
<1>3. Spec => []Inv                      BY <1>1, <1>2, PTL DEF Spec
<1>4. Inv => EntryConjunction            BY Sufficiency
<1>5. QED                                BY <1>3, <1>4, PTL

=============================================================================
