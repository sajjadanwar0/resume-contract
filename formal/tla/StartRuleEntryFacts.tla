------------------------- MODULE StartRuleEntryFacts -------------------------
(***************************************************************************)
(* Two facts that follow from the entry form of the start rule.            *)
(* Phase 23, 1 January 2027.                                               *)
(*                                                                         *)
(* They are stated over cur and rec only, with no history variable, and    *)
(* they are what a crash can be checked against: after a kill, the store   *)
(* shows which records are durable.                                        *)
(*                                                                         *)
(*   PrefixClosed  records become durable in task order                    *)
(*   OneOpen       every task before the previous one is recorded, so at   *)
(*                 most one returned task lacks its record                 *)
(*                                                                         *)
(* Both are proved for the reference in StartRuleEntryProofs.tla, for any  *)
(* number of tasks and of crashes.  TLC shows that both fail with          *)
(* FaultEarlyEnter, so neither is vacuous (probes/189_p23_formal_checks.py *)
(* entry).  This module holds the definitions so that TLC and TLAPS read   *)
(* the same text.  StartRuleEntry.tla is not changed.                      *)
(***************************************************************************)
EXTENDS StartRuleEntry

PrefixClosed == \A t \in Tasks : (t > 1 /\ rec[t]) => rec[t - 1]

OneOpen == \A t \in Tasks : (t < cur - 1) => rec[t]

=============================================================================
