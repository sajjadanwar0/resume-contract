--------------------- MODULE ResumeContractWindowProofs ---------------------
(***************************************************************************)
(* TLAPS proof that the reference configuration of ResumeContractWindow    *)
(* satisfies the contract conjunction for every constant assignment that   *)
(* meets the module's assumptions.                                         *)
(*                                                                         *)
(* The inductive invariant carries an exact account of every effect:       *)
(*   effects[t] = (1 if t < pc, else 0) + lost[t]                          *)
(* An effect has fired once for each incarnation that reached past the     *)
(* task, and lost[t] counts the crashes that found it inside its window.   *)
(***************************************************************************)
EXTENDS ResumeContractWindow, TLAPS, SequenceTheorems, NaturalsInduction

Reference ==
  /\ ~FaultReplay
  /\ ~FaultForkIgnore
  /\ ~FaultInvalidPersist
  /\ ~FaultNondetRecovery
  /\ ~FaultDoubleConsume
  /\ ~FaultPrefixReplay
  /\ ~FaultLateRecord
  /\ ~PolicySkipStarted

CkptRec == [idx : Tasks, valid : BOOLEAN]
Decs    == {"skip", "replay", "reexec", "prefixreplay", "presume"}
RecRec  == [dur : [Tasks -> BOOLEAN], st : 0..NTasks, dec : Decs]

TypeOKS ==
  /\ pc           \in 1..NTasks + 1
  /\ effects      \in [Tasks -> Nat]
  /\ rec          \in [Tasks -> BOOLEAN]
  /\ waiting      \in BOOLEAN
  /\ consumedVal  \in Values \cup {NoVal}
  /\ crashes      \in 0..MaxCrashes
  /\ extraResumes \in 0..MaxExtraResumes
  /\ pcRegress    \in BOOLEAN
  /\ ckpts        \in Seq(CkptRec)
  /\ forkVals     \in Seq(Values)
  /\ forkOuts     \in Seq({f(v) : v \in Values})
  /\ recHist      \in Seq(RecRec)
  /\ started      \in 0..NTasks
  /\ lost         \in [Tasks -> Nat]
  /\ multiLoss    \in BOOLEAN
  /\ strayFires   \in Nat
  /\ ignore       \in BOOLEAN
  /\ staleSucc    \in BOOLEAN

Inv ==
  /\ TypeOKS
  /\ \A t \in Tasks : rec[t] => t < pc
  /\ \A t \in Tasks : t < pc - 1 => rec[t]
  /\ Len(recHist) = crashes
  /\ (waiting => (pc = IP /\ consumedVal = NoVal))
  /\ \A t \in Tasks : effects[t] = (IF t < pc THEN 1 ELSE 0) + lost[t]
  /\ \A t \in Tasks : lost[t] > 0 => (\A s \in Tasks : s < t => rec[s])
  /\ \A k \in 1..Len(ckpts)    : ckpts[k].valid
  /\ Len(forkOuts) = Len(forkVals)
  /\ \A k \in 1..Len(forkVals) : forkOuts[k] = f(forkVals[k])
  /\ \A k \in 1..Len(recHist)  : recHist[k].dec = "skip"
  /\ pcRegress = FALSE
  /\ multiLoss = FALSE
  /\ strayFires = 0
  /\ started = 0
  /\ ignore = FALSE
  /\ staleSucc = FALSE

ContractConjunction ==
  /\ EffectWindowBound
  /\ DurableBeforeSuccessor
  /\ SingleLoss
  /\ PrefixClosed
  /\ NoStaleSuccessor
  /\ PrefixConsistency
  /\ ForkDeterminism
  /\ CheckpointValidity
  /\ StrayInert
  /\ RecoveryDeterminism
  /\ NoLostEffect

ASSUME ConstAssumption ==
  /\ NTasks \in Nat \ {0}
  /\ IP \in 2..NTasks
  /\ NoVal \notin Values
  /\ MaxResumes \in Nat /\ MaxCrashes \in Nat /\ MaxExtraResumes \in Nat

LEMMA ConstFacts ==
  /\ NTasks \in Nat \ {0}
  /\ IP \in 2..NTasks
  /\ NoVal \notin Values
  /\ MaxResumes \in Nat /\ MaxCrashes \in Nat /\ MaxExtraResumes \in Nat
BY ConstAssumption

THEOREM Initiation == ASSUME Reference PROVE Init => Inv
<1> SUFFICES ASSUME Init PROVE Inv
    OBVIOUS
<1>1. TypeOKS
      BY ConstFacts DEF Init, TypeOKS, Tasks, CkptRec, RecRec
<1>2. /\ \A t \in Tasks : rec[t] => t < pc
      /\ \A t \in Tasks : t < pc - 1 => rec[t]
      BY ConstFacts DEF Init, Tasks
<1>3. Len(recHist) = crashes /\ Len(forkOuts) = Len(forkVals)
      BY DEF Init
<1>4. waiting => (pc = IP /\ consumedVal = NoVal)
      BY DEF Init
<1>5. \A t \in Tasks : effects[t] = (IF t < pc THEN 1 ELSE 0) + lost[t]
      BY ConstFacts DEF Init, Tasks
<1>6. \A t \in Tasks : lost[t] > 0 => (\A s \in Tasks : s < t => rec[s])
      BY ConstFacts DEF Init, Tasks
<1>7. /\ \A k \in 1..Len(ckpts)    : ckpts[k].valid
      /\ \A k \in 1..Len(forkVals) : forkOuts[k] = f(forkVals[k])
      /\ \A k \in 1..Len(recHist)  : recHist[k].dec = "skip"
      BY DEF Init
<1>8. /\ pcRegress = FALSE /\ multiLoss = FALSE /\ strayFires = 0
      /\ started = 0 /\ ignore = FALSE /\ staleSucc = FALSE
      BY DEF Init
<1>9. QED
      BY <1>1, <1>2, <1>3, <1>4, <1>5, <1>6, <1>7, <1>8 DEF Inv

THEOREM Consecution == ASSUME Reference PROVE Inv /\ [Next]_vars => Inv'
<1> SUFFICES ASSUME Inv, [Next]_vars PROVE Inv'
    OBVIOUS
<1> USE ConstFacts DEF Reference, Tasks
<1>0. CASE Begin
      BY <1>0 DEF Begin
<1>1. CASE Fire
  <2>a. /\ pc \in Tasks /\ ~waiting /\ ~rec[pc]
        /\ \A t \in Tasks : t < pc => rec[t]
        /\ effects' = [effects EXCEPT ![pc] = @ + 1]
        /\ pc' = pc + 1 /\ pcRegress' = FALSE /\ staleSucc' = FALSE
        BY <1>1 DEF Fire, MayStart, AllBefore, Inv, TypeOKS
  <2>1. TypeOKS'
        BY <1>1, <2>a DEF Fire, Inv, TypeOKS
  <2>2. /\ \A t \in Tasks : rec'[t] => t < pc'
        /\ \A t \in Tasks : t < pc' - 1 => rec'[t]
        BY <1>1, <2>a DEF Fire, Inv, TypeOKS
  <2>3. Len(recHist') = crashes' /\ Len(forkOuts') = Len(forkVals')
        BY <1>1 DEF Fire, Inv
  <2>4. (waiting' => (pc' = IP /\ consumedVal' = NoVal))
        BY <1>1, <2>a DEF Fire, Inv
  <2>b. lost' = lost /\ rec' = rec
        BY <1>1 DEF Fire
  <2>c. /\ \A t \in Tasks : effects[t] = (IF t < pc THEN 1 ELSE 0) + lost[t]
        /\ effects \in [Tasks -> Nat] /\ lost \in [Tasks -> Nat]
        /\ pc \in 1..NTasks
        BY <2>a DEF Inv, TypeOKS
  <2>5. \A t \in Tasks : effects'[t] = (IF t < pc' THEN 1 ELSE 0) + lost'[t]
    <3> SUFFICES ASSUME NEW t \in Tasks
                 PROVE  effects'[t] = (IF t < pc' THEN 1 ELSE 0) + lost'[t]
        OBVIOUS
    <3>1. effects' = [effects EXCEPT ![pc] = effects[pc] + 1] /\ pc' = pc + 1
          BY <2>a
    <3>2. CASE t = pc
          BY <3>1, <3>2, <2>b, <2>c
    <3>3. CASE t # pc
          BY <3>1, <3>3, <2>b, <2>c
    <3>4. QED
          BY <3>2, <3>3
  <2>6. \A t \in Tasks : lost'[t] > 0 => (\A s \in Tasks : s < t => rec'[s])
        BY <2>b DEF Inv
  <2>7. /\ \A k \in 1..Len(ckpts')    : ckpts'[k].valid
        /\ \A k \in 1..Len(forkVals') : forkOuts'[k] = f(forkVals'[k])
        /\ \A k \in 1..Len(recHist')  : recHist'[k].dec = "skip"
        BY <1>1 DEF Fire, Inv
  <2>8. /\ multiLoss' = FALSE /\ strayFires' = 0 /\ started' = 0
        /\ ignore' = FALSE
        BY <1>1 DEF Fire, Inv
  <2>9. QED
        BY <2>a, <2>1, <2>2, <2>3, <2>4, <2>5, <2>6, <2>7, <2>8 DEF Inv
<1>1s. CASE Skip
      BY <1>1s DEF Skip, Inv, TypeOKS
<1>2. CASE Record
  <2> PICK r \in Tasks :
        /\ r < pc
        /\ ~rec[r]
        /\ rec'   = [rec EXCEPT ![r] = TRUE]
        /\ ckpts' = Append(ckpts, [idx |-> r,
                       valid |-> ~(FaultInvalidPersist /\ r = NTasks)])
        /\ UNCHANGED << pc, effects, waiting, consumedVal, forkVals, forkOuts,
                        crashes, recHist, extraResumes, pcRegress, started,
                        lost, multiLoss, strayFires, ignore, staleSucc >>
      BY <1>2 DEF Record
  <2>a. ckpts' = Append(ckpts, [idx |-> r, valid |-> TRUE])
        OBVIOUS
  <2>1. TypeOKS'
        BY <2>a DEF Inv, TypeOKS, CkptRec
  <2>2. /\ \A t \in Tasks : rec'[t] => t < pc'
        /\ \A t \in Tasks : t < pc' - 1 => rec'[t]
        BY DEF Inv, TypeOKS
  <2>3. Len(recHist') = crashes' /\ Len(forkOuts') = Len(forkVals')
        BY DEF Inv
  <2>4. (waiting' => (pc' = IP /\ consumedVal' = NoVal))
        BY DEF Inv
  <2>5. \A t \in Tasks : effects'[t] = (IF t < pc' THEN 1 ELSE 0) + lost'[t]
        BY DEF Inv
  <2>6. \A t \in Tasks : lost'[t] > 0 => (\A s \in Tasks : s < t => rec'[s])
        BY DEF Inv, TypeOKS
  <2>7. \A k \in 1..Len(ckpts') : ckpts'[k].valid
        BY <2>a DEF Inv, TypeOKS
  <2>8. /\ \A k \in 1..Len(forkVals') : forkOuts'[k] = f(forkVals'[k])
        /\ \A k \in 1..Len(recHist')  : recHist'[k].dec = "skip"
        BY DEF Inv
  <2>9. /\ pcRegress' = FALSE /\ multiLoss' = FALSE /\ strayFires' = 0
        /\ started' = 0 /\ ignore' = FALSE /\ staleSucc' = FALSE
        BY DEF Inv
  <2>10. QED
        BY <2>1, <2>2, <2>3, <2>4, <2>5, <2>6, <2>7, <2>8, <2>9 DEF Inv
<1>3. CASE EmitInterrupt
      BY <1>3 DEF EmitInterrupt, Inv, TypeOKS
<1>4. CASE \E v \in Values : Consume(v)
  <2> PICK v \in Values : Consume(v)
      BY <1>4
  <2>1. TypeOKS'
        BY DEF Consume, Inv, TypeOKS
  <2>2. Len(forkOuts') = Len(forkVals')
        BY DEF Consume, Inv, TypeOKS
  <2>3. \A k \in 1..Len(forkVals') : forkOuts'[k] = f(forkVals'[k])
        BY DEF Consume, Inv, TypeOKS
  <2>4. (waiting' => (pc' = IP /\ consumedVal' = NoVal))
        BY DEF Consume
  <2>5. QED
        BY <2>1, <2>2, <2>3, <2>4 DEF Consume, Inv
<1>5. CASE \E v \in Values : ForkResume(v)
  <2> PICK v \in Values : ForkResume(v)
      BY <1>5
  <2>b. ~waiting
        BY DEF ForkResume, Inv
  <2>1. TypeOKS'
        BY DEF ForkResume, Inv, TypeOKS
  <2>2. Len(forkOuts') = Len(forkVals')
        BY DEF ForkResume, Inv, TypeOKS
  <2>3. \A k \in 1..Len(forkVals') : forkOuts'[k] = f(forkVals'[k])
        BY DEF ForkResume, Inv, TypeOKS
  <2>4. QED
        BY <2>b, <2>1, <2>2, <2>3 DEF ForkResume, Inv
<1>6. CASE Crash
  (* Rounds 13 and 14, 30 December 2026.  This case is proved from small *)
  (* facts taken once out of the action and the invariant (<2>e, <2>t,   *)
  (* <2>i, <2>l, <2>d), and multiLoss is settled first (<2>m).  Before,  *)
  (* several steps here gave the prover the whole invariant with the     *)
  (* whole action, and whether they closed depended on the Z3 release.   *)
  (* With one tlapm build, Z3 4.8.9, 4.8.17, 4.12.2, 4.13.0 and 4.15.4   *)
  (* left 1, 2, 2, 3 and 1 of the 241 obligations open.  On the author's *)
  (* machine (tlapm fd3988f, Z3 4.8.9) 3 of 241 failed: the recovery     *)
  (* point, TypeOKS' here, and the ExtraResume case.  No theorem,        *)
  (* invariant or definition changes, only the justifications.           *)
  <2>c. /\ recHist' = Append(recHist,
                        [dur |-> rec, st |-> started, dec |-> "skip"])
        /\ rec' = rec /\ ckpts' = ckpts /\ ignore' = FALSE
        /\ crashes' = crashes + 1 /\ crashes < MaxCrashes /\ ~waiting
        /\ lost' = [t \in Tasks |->
                      IF t < pc /\ ~rec[t] THEN lost[t] + 1 ELSE lost[t]]
        /\ multiLoss' = (multiLoss \/ (\E s, t \in Tasks :
                                         s < t /\ t < pc /\ ~rec[s] /\ ~rec[t]))
        /\ \E p \in 1..NTasks + 1 : FirstUnrecorded(p) /\ pc' = p
        BY <1>6 DEF Crash
  <2> PICK p \in 1..NTasks + 1 : FirstUnrecorded(p) /\ pc' = p
      BY <2>c
  <2>e. /\ crashes' = crashes + 1 /\ crashes < MaxCrashes
        /\ recHist' = Append(recHist,
                        [dur |-> rec, st |-> started, dec |-> "skip"])
        BY <2>c
  <2>t. /\ crashes \in 0..MaxCrashes /\ MaxCrashes \in Nat
        /\ recHist \in Seq(RecRec) /\ Len(recHist) = crashes
        BY DEF Inv, TypeOKS
  <2>i. /\ \A t \in Tasks : rec[t] => t < pc
        /\ \A t \in Tasks : t < pc - 1 => rec[t]
        /\ \A t \in Tasks : lost[t] > 0 => (\A s \in Tasks : s < t => rec[s])
        /\ lost \in [Tasks -> Nat] /\ rec \in [Tasks -> BOOLEAN]
        /\ pc \in 1..NTasks + 1
        BY DEF Inv, TypeOKS
  <2>l. /\ lost' = [t \in Tasks |->
                      IF t < pc /\ ~rec[t] THEN lost[t] + 1 ELSE lost[t]]
        /\ rec' = rec
        BY <2>c
  <2>m. multiLoss' = FALSE
    <3>1. ASSUME NEW s \in Tasks, NEW t \in Tasks, s < t, t < pc
          PROVE  rec[s]
      <4>1. s < pc - 1
            BY <3>1, <2>i
      <4>2. QED
            BY <4>1, <2>i
    <3>2. ~(\E s, t \in Tasks : s < t /\ t < pc /\ ~rec[s] /\ ~rec[t])
          BY <3>1
    <3>3. QED
          BY <2>c, <3>2 DEF Inv
  <2>p. /\ \A t \in Tasks : t < p => rec[t]
        /\ (p <= NTasks) => ~rec[p]
        /\ p <= pc
        /\ p >= pc - 1
    <3>1. /\ \A t \in Tasks : t < p => rec[t]
          /\ (p <= NTasks) => ~rec[p]
          BY DEF FirstUnrecorded, AllBefore
    <3>2. p <= pc
      <4>1. SUFFICES ASSUME pc < p PROVE FALSE
            BY <2>i
      <4>2. pc \in Tasks /\ rec[pc]
            BY <4>1, <3>1, <2>i
      <4>3. QED
            BY <4>2, <2>i
    <3>3. p >= pc - 1
      <4>1. SUFFICES ASSUME p < pc - 1 PROVE FALSE
            BY <2>i
      <4>2. p \in Tasks /\ ~rec[p]
            BY <4>1, <3>1, <2>i
      <4>3. QED
            BY <4>1, <4>2, <2>i
    <3>4. QED
          BY <3>1, <3>2, <3>3
  <2>d. /\ effects' = effects /\ waiting' = waiting
        /\ consumedVal' = consumedVal /\ forkVals' = forkVals
        /\ forkOuts' = forkOuts /\ extraResumes' = extraResumes
        /\ pcRegress' = pcRegress /\ started' = started
        /\ strayFires' = strayFires /\ staleSucc' = staleSucc
        BY <1>6 DEF Crash
  <2>1. TypeOKS'
    <3>1. pc' \in 1..NTasks + 1
          BY <2>c
    <3>2. lost' \in [Tasks -> Nat]
          BY <2>l, <2>i
    <3>3. [dur |-> rec, st |-> started, dec |-> "skip"] \in RecRec
          BY DEF Inv, TypeOKS, RecRec, Decs
    <3>4. recHist' \in Seq(RecRec)
          BY <2>e, <2>t, <3>3
    <3>5. /\ crashes' \in 0..MaxCrashes /\ multiLoss' \in BOOLEAN
          BY <2>e, <2>t, <2>m
    <3>6. /\ rec' \in [Tasks -> BOOLEAN] /\ ckpts' \in Seq(CkptRec)
          /\ ignore' \in BOOLEAN
          BY <2>c DEF Inv, TypeOKS
    <3>7. /\ effects' \in [Tasks -> Nat] /\ waiting' \in BOOLEAN
          /\ consumedVal' \in Values \cup {NoVal}
          /\ extraResumes' \in 0..MaxExtraResumes
          /\ pcRegress' \in BOOLEAN /\ forkVals' \in Seq(Values)
          /\ forkOuts' \in Seq({f(v) : v \in Values})
          /\ started' \in 0..NTasks /\ strayFires' \in Nat
          /\ staleSucc' \in BOOLEAN
          BY <2>d DEF Inv, TypeOKS
    <3>8. QED
          BY <3>1, <3>2, <3>4, <3>5, <3>6, <3>7 DEF TypeOKS
  <2>2. /\ \A t \in Tasks : rec'[t] => t < pc'
        /\ \A t \in Tasks : t < pc' - 1 => rec'[t]
        BY <2>l, <2>i, <2>p
  <2>3. Len(recHist') = crashes'
        BY <2>e, <2>t
  <2>4. Len(forkOuts') = Len(forkVals')
        BY <2>d DEF Inv
  <2>5. (waiting' => (pc' = IP /\ consumedVal' = NoVal))
        BY <2>c, <2>d
  <2>6. \A t \in Tasks : effects'[t] = (IF t < pc' THEN 1 ELSE 0) + lost'[t]
    <3> SUFFICES ASSUME NEW t \in Tasks
                 PROVE  effects'[t] = (IF t < pc' THEN 1 ELSE 0) + lost'[t]
        OBVIOUS
    <3>a. /\ lost'[t] = IF t < pc /\ ~rec[t] THEN lost[t] + 1 ELSE lost[t]
          /\ effects'[t] = effects[t]
          /\ effects[t] = (IF t < pc THEN 1 ELSE 0) + lost[t]
          /\ lost[t] \in Nat /\ pc \in 1..NTasks + 1 /\ pc' = p
          BY <2>c, <2>d DEF Inv, TypeOKS
    <3>1. CASE t < p
      <4>1. rec[t] /\ t < pc
            BY <3>1, <3>a, <2>p
      <4>2. QED
            BY <3>1, <3>a, <4>1
    <3>2. CASE ~(t < p) /\ t < pc
      <4>1. t = p /\ ~rec[t]
            BY <3>2, <3>a, <2>p
      <4>2. QED
            BY <3>2, <3>a, <4>1
    <3>3. CASE ~(t < pc)
      <4>1. ~(t < p)
            BY <3>3, <3>a, <2>p
      <4>2. QED
            BY <3>3, <3>a, <4>1
    <3>4. QED
          BY <3>1, <3>2, <3>3
  <2>7. \A t \in Tasks : lost'[t] > 0 => (\A s \in Tasks : s < t => rec'[s])
        BY <2>l, <2>i
  <2>8. /\ \A k \in 1..Len(ckpts')    : ckpts'[k].valid
        /\ \A k \in 1..Len(forkVals') : forkOuts'[k] = f(forkVals'[k])
    <3>1. /\ \A k \in 1..Len(ckpts)    : ckpts[k].valid
          /\ \A k \in 1..Len(forkVals) : forkOuts[k] = f(forkVals[k])
          BY DEF Inv
    <3>2. ckpts' = ckpts /\ forkVals' = forkVals /\ forkOuts' = forkOuts
          BY <2>c, <2>d
    <3>3. QED
          BY <3>1, <3>2
  <2>9. \A k \in 1..Len(recHist') : recHist'[k].dec = "skip"
    <3>1. \A k \in 1..Len(recHist) : recHist[k].dec = "skip"
          BY DEF Inv
    <3>2. QED
          BY <3>1, <2>e, <2>t
  <2>10. multiLoss' = FALSE
        BY <2>m
  <2>11. /\ pcRegress' = FALSE /\ strayFires' = 0 /\ started' = 0
         /\ staleSucc' = FALSE
        BY <2>d DEF Inv
  <2>12. QED
        BY <2>c, <2>1, <2>2, <2>3, <2>4, <2>5, <2>6, <2>7, <2>8, <2>9,
           <2>10, <2>11 DEF Inv
<1>7. CASE ExtraResume
  (* Round 14, 30 December 2026.  From extracted equalities.  The        *)
  (* one-line proof of round 11 failed once on the author's machine and  *)
  (* passed once (Z3 4.8.9), and Z3 4.8.9 left it open in the sandbox    *)
  (* once the time limits were halved.                                   *)
  <2>a. /\ extraResumes' = extraResumes + 1
        /\ extraResumes < MaxExtraResumes
        /\ effects' = effects /\ strayFires' = strayFires
        /\ pc' = pc /\ ckpts' = ckpts /\ rec' = rec /\ waiting' = waiting
        /\ consumedVal' = consumedVal /\ forkVals' = forkVals
        /\ forkOuts' = forkOuts /\ crashes' = crashes /\ recHist' = recHist
        /\ pcRegress' = pcRegress /\ started' = started /\ lost' = lost
        /\ multiLoss' = multiLoss /\ ignore' = ignore
        /\ staleSucc' = staleSucc
        BY <1>7 DEF ExtraResume
  <2>b. extraResumes \in 0..MaxExtraResumes /\ MaxExtraResumes \in Nat
        BY DEF Inv, TypeOKS
  <2>c. extraResumes' = extraResumes + 1 /\ extraResumes < MaxExtraResumes
        BY <2>a
  <2>1. TypeOKS'
    <3>1. extraResumes' \in 0..MaxExtraResumes
          BY <2>b, <2>c
    <3>2. QED
          BY <2>a, <3>1 DEF Inv, TypeOKS
  <2>2. QED
        BY <2>a, <2>1 DEF Inv
<1>8. CASE UNCHANGED vars
      BY <1>8 DEF vars, Inv, TypeOKS
<1>9. QED
      BY <1>0, <1>1, <1>1s, <1>2, <1>3, <1>4, <1>5, <1>6, <1>7, <1>8 DEF Next

THEOREM Sufficiency == ASSUME Reference PROVE Inv => ContractConjunction
<1> SUFFICES ASSUME Inv PROVE ContractConjunction
    OBVIOUS
<1> USE ConstFacts
<1>1. EffectWindowBound
      BY DEF Inv, TypeOKS, EffectWindowBound, Tasks
<1>2. DurableBeforeSuccessor
  (* Round 13: by cases on t < pc.  The one-line proof of round 11 was   *)
  (* left open by Z3 4.12.2.                                             *)
  <2> SUFFICES ASSUME NEW t \in Tasks, t > 1, effects[t] > 0
               PROVE  rec[t - 1]
      BY DEF DurableBeforeSuccessor
  <2>1. /\ t - 1 \in Tasks /\ t - 1 < t
        /\ pc \in 1..NTasks + 1 /\ lost[t] \in Nat
        BY DEF Inv, TypeOKS, Tasks
  <2>2. effects[t] = (IF t < pc THEN 1 ELSE 0) + lost[t]
        BY DEF Inv
  <2>3. CASE t < pc
    <3>1. t - 1 < pc - 1
          BY <2>3, <2>1 DEF Tasks
    <3>2. QED
          BY <3>1, <2>1 DEF Inv
  <2>4. CASE ~(t < pc)
    <3>1. lost[t] > 0
          BY <2>4, <2>2, <2>1
    <3>2. QED
          BY <3>1, <2>1 DEF Inv
  <2>5. QED
        BY <2>3, <2>4
<1>3. SingleLoss
      BY DEF Inv, SingleLoss
<1>3a. PrefixClosed
      BY DEF Inv, TypeOKS, PrefixClosed, Tasks
<1>3b. NoStaleSuccessor
      BY DEF Inv, NoStaleSuccessor
<1>4. PrefixConsistency
      BY DEF Inv, PrefixConsistency
<1>5. ForkDeterminism
      BY DEF Inv, ForkDeterminism
<1>6. CheckpointValidity
      BY DEF Inv, CheckpointValidity
<1>7. StrayInert
      BY DEF Inv, StrayInert
<1>8. RecoveryDeterminism
      BY DEF Inv, RecoveryDeterminism
<1>9. NoLostEffect
  (* Round 14: directly from the effect account.  Z3 4.8.9 left the      *)
  (* one-line proof open once the time limits were cut to 0.7.           *)
  <2> SUFFICES ASSUME pc = NTasks + 1, NEW t \in Tasks
               PROVE  effects[t] >= 1
      BY DEF NoLostEffect
  <2>1. t < pc /\ lost[t] \in Nat
        BY DEF Inv, TypeOKS, Tasks
  <2>2. effects[t] = (IF t < pc THEN 1 ELSE 0) + lost[t]
        BY DEF Inv
  <2>3. QED
        BY <2>1, <2>2
<1>10. QED
      BY <1>1, <1>2, <1>3, <1>3a, <1>3b, <1>4, <1>5, <1>6, <1>7, <1>8, <1>9
      DEF ContractConjunction

THEOREM RefSafety == ASSUME Reference PROVE Spec => []ContractConjunction
<1>1. Init => Inv                        BY Initiation
<1>2. Inv /\ [Next]_vars => Inv'         BY Consecution
<1>3. Spec => []Inv                      BY <1>1, <1>2, PTL DEF Spec
<1>4. Inv => ContractConjunction         BY Sufficiency
<1>5. QED                                BY <1>3, <1>4, PTL

(* A task that no crash found inside its window fired at most once.        *)
OnceWithoutWindowCrash ==
  \A t \in Tasks : lost[t] = 0 => effects[t] <= 1

THEOREM OnceWithoutWindowCrashHolds ==
  ASSUME EffectWindowBound, lost \in [Tasks -> Nat], effects \in [Tasks -> Nat]
  PROVE  OnceWithoutWindowCrash
  BY DEF EffectWindowBound, OnceWithoutWindowCrash

(* The window never holds more than one task.                              *)
WindowAtMostOne == \A t \in Tasks : t < pc - 1 => rec[t]

THEOREM WindowBound == ASSUME Reference PROVE Spec => []WindowAtMostOne
<1>1. Init => Inv                        BY Initiation
<1>2. Inv /\ [Next]_vars => Inv'         BY Consecution
<1>3. Spec => []Inv                      BY <1>1, <1>2, PTL DEF Spec
<1>4. Inv => WindowAtMostOne             BY DEF Inv, WindowAtMostOne
<1>5. QED                                BY <1>3, <1>4, PTL

=============================================================================
