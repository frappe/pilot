---- MODULE TaskQueue ----
EXTENDS Naturals, FiniteSets, Sequences, TLC

\* Tasks: task ids. Shared: tasks that use the same resource key.
\* HasCallbacks: tasks with callbacks.json. Cancellable: commands that kill() can stop while running.
\* MaxWorkerCrashes, MaxWrapperCrashes: bound the crashes so that TLC ends.
\* MaxStops: times a person sets the worker intent to stopped. MaxDrains: admin shutdowns.
\* MaxBlinds: times /proc reads fail, so process ownership is UNKNOWN.
CONSTANTS Tasks, Shared, HasCallbacks, Cancellable, MaxWorkerCrashes, MaxWrapperCrashes,
          MaxStops, MaxDrains, MaxBlinds

\* Resource keys of each task. All tasks in Shared use the one key "r".
Res == [t \in Tasks |-> IF t \in Shared THEN {"r"} ELSE {}]
Terminal == {"success", "failed", "killed"}
Active == {"queued", "running"}
TriggerOf(s) == CASE s = "success" -> "on_success"
                  [] s = "failed" -> "on_failure"
                  [] s = "killed" -> "on_cancel"
                  [] OTHER -> "none"
\* Status moves that TaskState allows. "rejected" is a submit that conflicts.
Allowed == {<<"none", "queued">>, <<"none", "rejected">>,
            <<"queued", "running">>, <<"queued", "killed">>,
            <<"running", "success">>, <<"running", "failed">>, <<"running", "killed">>}

(* --algorithm taskqueue
variables
  status = [t \in Tasks |-> "none"],      \* meta.json status; none before submit
  seq = [t \in Tasks |-> 0],              \* queue order (FIFO)
  nextSeq = 1,
  procRec = [t \in Tasks |-> FALSE],      \* process.json
  cbFile = [t \in Tasks |-> FALSE],       \* callbacks.json
  secrets = [t \in Tasks |-> FALSE],      \* secrets.json
  wst = [t \in Tasks |-> "none"],         \* wrapper: none, waiting, live, callback, exited, dead
  cmd = [t \in Tasks |-> "none"],         \* command child: none, running, ok, fail, overdue (killed by the time limit)
  cancelReq = [t \in Tasks |-> FALSE],    \* SIGTERM seen by the wrapper
  ready = [t \in Tasks |-> "pending"],    \* ready pipe: pending, ok, closed
  cbRuns = [t \in Tasks |-> <<>>],        \* triggers run, in order
  workerCrashes = 0,
  wrapperCrashes = 0,
  intent = "running",                    \* WorkerStore intent: running, stopped
  stops = 0,
  drain = FALSE,                         \* TaskWorker._drain, in memory
  drains = 0,
  procBlind = FALSE,                     \* /proc reads fail
  blinds = 0;

define
  \* A pid of the task's process group still runs
  GroupAlive(t) == wst[t] \in {"waiting", "live", "callback"} \/ cmd[t] = "running"
  \* The wrapper (group leader) is gone
  LeaderDead(t) == wst[t] \in {"exited", "dead"}
  \* TaskStore: the task holds its resource key
  Holding(t) == status[t] \in Active \/ procRec[t] \/ cbFile[t]
  \* Another task holds a key that t needs
  Conflict(t) == \E u \in Tasks : u /= t /\ Holding(u) /\ Res[u] \cap Res[t] /= {}
  Queued == {t \in Tasks : status[t] = "queued"}
  \* 2 means more than once; the cap keeps the state space finite
  AddRun(runs, t) == IF Len(runs) < 2 THEN Append(runs, TriggerOf(status[t])) ELSE runs
  NextQueued == CHOOSE t \in Queued : \A u \in Queued : seq[t] <= seq[u]
  \* reconcile work, in code order
  Orphaned == {t \in Tasks : status[t] = "running" /\ ~procRec[t]}
  Recorded == {t \in Tasks : procRec[t]}
  Blocking == {t \in Recorded : GroupAlive(t) /\ ~LeaderDead(t)}
  HeadlessGroup == {t \in Recorded : GroupAlive(t) /\ LeaderDead(t)}
  DeadRunning == {t \in Recorded : ~GroupAlive(t) /\ status[t] = "running"}
  DeadFinished == {t \in Recorded : ~GroupAlive(t) /\ status[t] \in Terminal}
  \* Finished, no process record, but callbacks or secrets are left on disk
  PendingCleanup == {t \in Tasks : (cbFile[t] \/ secrets[t]) /\ ~procRec[t] /\ status[t] \in Terminal}
end define;

macro interrupt(t) begin
  \* TaskProcess.interrupt: kill the recorded group, fail a running task, clear files.
  \* With a record and blind /proc, the inspect is UNKNOWN and interrupt changes nothing.
  if ~(procRec[t] /\ procBlind) then
  wst[t] := IF procRec[t] /\ GroupAlive(t) THEN "dead" ELSE wst[t];
  cmd[t] := IF procRec[t] /\ cmd[t] = "running" THEN "fail" ELSE cmd[t];
  if status[t] = "running" then
    status[t] := "failed";
  end if;
  procRec[t] := FALSE;
  secrets[t] := FALSE;
  end if;
end macro;

\* TaskProcess.enforce_timeout: the first signal of the interrupt. The wrapper goes first, or it
\* sees the command die, finalizes the task as a failed command and starts its callback.
macro signal_overdue_wrapper(t) begin
  wst[t] := IF wst[t] \in {"waiting", "live", "callback"} THEN "dead" ELSE wst[t];
end macro;

\* TaskProcess._abort_start: Popen.kill, remove process.json, then interrupt with no record
macro abort_start(t) begin
  if status[t] = "running" then
    status[t] := "failed";
  end if;
  procRec[t] := FALSE;
  secrets[t] := FALSE;
end macro;

\* TaskProcess._recover_finished_task: run the left callback once, clear files
macro replay_callback(t) begin
  if cbFile[t] /\ t \in HasCallbacks then
    cbRuns[t] := AddRun(cbRuns[t], t);
  end if;
  procRec[t] := FALSE;
  secrets[t] := FALSE;
  cbFile[t] := FALSE;
end macro;

\* TaskRunner.run -> TaskStore.create_queued: one store-lock section
fair process submitter \in {<<"submit", t>> : t \in Tasks}
begin
  CreateQueued:
    if Conflict(self[2]) then
      status[self[2]] := "rejected";
    else
      status[self[2]] := "queued";
      seq[self[2]] := nextSeq;
      nextSeq := nextSeq + 1;
      cbFile[self[2]] := self[2] \in HasCallbacks;
      secrets[self[2]] := TRUE;
    end if;
end process;

\* TaskWorker: one thread holds worker.lock; a crash restarts it with no memory
fair process worker = <<"worker", "w">>
variables current = "none";
begin
  Reconcile:
    if drain then
      goto Drained;
    elsif Orphaned /= {} then
      with t \in Orphaned do interrupt(t); end with;
      goto Reconcile;
    elsif procBlind /\ Recorded /= {} then
      \* ownership is UNKNOWN for every recorded task
      either
        \* _unknown_within_grace: the task blocks the queue
        await ~procBlind \/ drain;
        goto Reconcile;
      or
        await workerCrashes < MaxWorkerCrashes;
        goto Crash;
      or
        \* DEAD after the grace period and finished: _recover_finished_task checks ownership,
        \* then runs the callback. A running task stays blocked: interrupt cannot change it.
        with t \in {u \in Recorded : status[u] \in Terminal} do replay_callback(t); end with;
        goto Reconcile;
      end either;
    elsif HeadlessGroup /= {} then
      with t \in HeadlessGroup do interrupt(t); end with;
      goto Reconcile;
    elsif Blocking /= {} then
      either
        await Blocking = {} \/ HeadlessGroup /= {};
        goto Reconcile;
      or
        \* enforce_timeout of a task that an earlier worker started
        with t \in {u \in Blocking : status[u] = "running"} do
          current := t;
          signal_overdue_wrapper(t);
        end with;
        goto SignalCommand;
      or
        await workerCrashes < MaxWorkerCrashes;
        goto Crash;
      end either;
    elsif DeadRunning /= {} then
      with t \in DeadRunning do interrupt(t); end with;
      goto Reconcile;
    elsif DeadFinished /= {} then
      with t \in DeadFinished do replay_callback(t); end with;
      goto Reconcile;
    end if;
  ReconcileCleanup:
    \* _recover_terminal_cleanup: no record, so ownership comes from the /proc scan
    if PendingCleanup /= {} then
      with t \in PendingCleanup do
        either
          replay_callback(t);
        or
          \* the scan fails inside the grace period: the task blocks before its callback runs
          await procBlind;
        end either;
      end with;
      goto Reconcile;
    end if;
  ClaimNext:
    \* _claim_next holds the claim lock and the intent lock while it claims
    await Queued /= {} \/ Orphaned \cup Recorded \cup PendingCleanup /= {} \/ drain;
    if Queued = {} \/ drain \/ intent = "stopped" then
      goto Reconcile;
    else
      current := NextQueued;
      status[current] := "running";
      either goto StartProcess; or goto Crash; end either;
    end if;
  StartProcess:
    \* Popen: the wrapper waits on the ready pipe
    either
      wst[current] := "waiting";
      goto WriteProcess;
    or
      wst[current] := "waiting";
      goto Crash;
    or
      \* TaskProcessStartError -> _abort_start
      interrupt(current);
      goto Reconcile;
    end either;
  WriteProcess:
    procRec[current] := TRUE;
    either goto SignalReady; or goto Crash; end either;
  SignalReady:
    if wst[current] = "waiting" then
      ready[current] := "ok";
    else
      \* wrapper died before reading: write fails -> _abort_start
      abort_start(current);
      goto Reconcile;
    end if;
  WaitForTask:
    either
      await ~GroupAlive(current);
      interrupt(current);
      goto Reconcile;
    or
      \* enforce_timeout: the deadline only runs while the status is running
      \* with blind /proc, interrupt changes nothing and the wait goes on
      await status[current] = "running" /\ ~procBlind;
      signal_overdue_wrapper(current);
      goto SignalCommand;
    or
      await workerCrashes < MaxWorkerCrashes;
      goto Crash;
    end either;
  SignalCommand:
    \* the next signal: every pid was checked before the first one, so blind /proc cannot stop it
    either
      if cmd[current] = "running" then cmd[current] := "overdue"; end if;
    or
      await workerCrashes < MaxWorkerCrashes;
      goto Crash;
    end either;
  InterruptOverdue:
    either
      interrupt(current);
      goto Reconcile;
    or
      await workerCrashes < MaxWorkerCrashes;
      goto Crash;
    end either;
  Crash:
    workerCrashes := workerCrashes + 1;
    ready := [t \in Tasks |-> IF ready[t] = "pending" THEN "closed" ELSE ready[t]];
    current := "none";
    drain := FALSE;
    goto Reconcile;
  Drained:
    \* the worker thread ends; the running task goes on; a new admin process starts a new worker
    drain := FALSE;
    current := "none";
    goto Reconcile;
end process;

\* people and the host: worker intent, admin shutdown, /proc failures
fair process environment = <<"env", "e">>
begin
  Environment:
    either
      await stops < MaxStops /\ intent = "running";
      intent := "stopped" || stops := stops + 1;
    or
      await intent = "stopped";
      intent := "running";
    or
      await drains < MaxDrains;
      drain := TRUE || drains := drains + 1;
    or
      await blinds < MaxBlinds /\ ~procBlind;
      procBlind := TRUE || blinds := blinds + 1;
    or
      await procBlind;
      procBlind := FALSE;
    end either;
    goto Environment;
end process;

\* wrapper.py, one per task; SIGKILL sets wst to dead and stops it
fair process wrapper \in {<<"wrap", t>> : t \in Tasks}
variables me = self[2], final = "none";
begin
  WaitUntilReady:
    await wst[me] = "dead" \/ (wst[me] = "waiting" /\ ready[me] /= "pending");
    if wst[me] = "dead" then
      goto WDone;
    elsif ready[me] = "closed" then
      wst[me] := "exited";
      goto WDone;
    end if;
  ReadStatus:
    if wst[me] = "dead" then
      goto WDone;
    elsif status[me] /= "running" then
      wst[me] := "exited";
      goto WDone;
    else
      wst[me] := "live";
      cmd[me] := "running";
    end if;
  CommandExit:
    await wst[me] = "dead" \/ cmd[me] /= "running";
    if wst[me] = "dead" then
      goto WDone;
    else
      \* finally: remove secrets.json
      secrets[me] := FALSE;
      either
        skip;
      or
        await wrapperCrashes < MaxWrapperCrashes;
        wrapperCrashes := wrapperCrashes + 1;
        wst[me] := "dead";
        goto WDone;
      end either;
    end if;
  FinalizeTask:
    if wst[me] = "dead" then
      goto WDone;
    else
      if status[me] = "running" then
        status[me] := IF cancelReq[me] THEN "killed"
                      ELSE IF cmd[me] = "ok" THEN "success" ELSE "failed";
      end if;
      final := status[me];
      if cbFile[me] /\ me \in HasCallbacks then
        wst[me] := "callback";
      end if;
    end if;
  CallbackHandler:
    if wst[me] = "dead" then
      goto WDone;
    elsif wst[me] = "callback" then
      cbRuns[me] := IF Len(cbRuns[me]) < 2 THEN Append(cbRuns[me], TriggerOf(final)) ELSE cbRuns[me];
      either
        skip;
      or
        await wrapperCrashes < MaxWrapperCrashes;
        wrapperCrashes := wrapperCrashes + 1;
        wst[me] := "dead";
        goto WDone;
      end either;
    end if;
  RemoveCallbacks:
    if wst[me] /= "dead" then
      cbFile[me] := FALSE;
      wst[me] := "exited";
    end if;
  WDone:
    skip;
end process;

\* the command child: ends by itself unless a signal ends it first
fair process command \in {<<"cmd", t>> : t \in Tasks}
begin
  CommandRuns:
    await cmd[self[2]] /= "none";
    if cmd[self[2]] = "running" then
      either cmd[self[2]] := "ok"; or cmd[self[2]] := "fail"; end either;
    end if;
end process;

\* TaskRunner.kill from the Admin API; may stop (request dies) at any step
process canceller \in {<<"kill", t>> : t \in Tasks}
variables victim = self[2];
begin
  ReadKillStatus:
    if status[victim] = "queued" then
      goto KillQueued;
    elsif status[victim] = "running" /\ victim \in Cancellable then
      goto Cancel;
    else
      goto KDone;
    end if;
  KillQueued:
    if status[victim] /= "queued" then
      goto ReadKillStatus;
    else
      status[victim] := "killed";
      either skip; or goto KDone; end either;
    end if;
  RemoveQueuedSecrets:
    secrets[victim] := FALSE;
    goto KDone;
  Cancel:
    \* TaskProcess.cancel: needs a running status, a process record and a readable /proc
    if status[victim] /= "running" \/ ~procRec[victim] \/ procBlind then
      goto KDone;
    elsif ~GroupAlive(victim) then
      interrupt(victim);
      goto KDone;
    end if;
  SignalTerm:
    if procBlind then
      goto KDone; \* _signal is UNKNOWN: cancel raises
    elsif ~GroupAlive(victim) then
      interrupt(victim);
      goto KDone;
    else
      if wst[victim] \in {"waiting", "live", "callback"} then
        cancelReq[victim] := TRUE;
      end if;
      if cmd[victim] = "running" then cmd[victim] := "fail"; end if;
      either skip; or goto KDone; end either;
    end if;
  MarkKilled:
    secrets[victim] := FALSE;
    if status[victim] = "running" then status[victim] := "killed"; end if;
    either skip; or goto KDone; end either;
  WaitForExit:
    either
      await ~GroupAlive(victim) /\ ~procBlind;
      procRec[victim] := FALSE;
      secrets[victim] := FALSE;
    or
      \* the callback and its wrapper are exempt from the kill
      await wst[victim] = "callback";
    or
      \* grace expired: SIGKILL every non-exempt pid; with blind /proc, _signal is UNKNOWN
      if wst[victim] /= "callback" /\ ~procBlind then
        wst[victim] := IF GroupAlive(victim) THEN "dead" ELSE wst[victim];
        cmd[victim] := IF cmd[victim] = "running" THEN "fail" ELSE cmd[victim];
        procRec[victim] := FALSE;
        secrets[victim] := FALSE;
      end if;
    end either;
  KDone:
    skip;
end process;

end algorithm; *)
\* BEGIN TRANSLATION
VARIABLES status, seq, nextSeq, procRec, cbFile, secrets, wst, cmd, cancelReq, 
          ready, cbRuns, workerCrashes, wrapperCrashes, intent, stops, drain, 
          drains, procBlind, blinds, pc

(* define statement *)
GroupAlive(t) == wst[t] \in {"waiting", "live", "callback"} \/ cmd[t] = "running"

LeaderDead(t) == wst[t] \in {"exited", "dead"}

Holding(t) == status[t] \in Active \/ procRec[t] \/ cbFile[t]

Conflict(t) == \E u \in Tasks : u /= t /\ Holding(u) /\ Res[u] \cap Res[t] /= {}
Queued == {t \in Tasks : status[t] = "queued"}

AddRun(runs, t) == IF Len(runs) < 2 THEN Append(runs, TriggerOf(status[t])) ELSE runs
NextQueued == CHOOSE t \in Queued : \A u \in Queued : seq[t] <= seq[u]

Orphaned == {t \in Tasks : status[t] = "running" /\ ~procRec[t]}
Recorded == {t \in Tasks : procRec[t]}
Blocking == {t \in Recorded : GroupAlive(t) /\ ~LeaderDead(t)}
HeadlessGroup == {t \in Recorded : GroupAlive(t) /\ LeaderDead(t)}
DeadRunning == {t \in Recorded : ~GroupAlive(t) /\ status[t] = "running"}
DeadFinished == {t \in Recorded : ~GroupAlive(t) /\ status[t] \in Terminal}

PendingCleanup == {t \in Tasks : (cbFile[t] \/ secrets[t]) /\ ~procRec[t] /\ status[t] \in Terminal}

VARIABLES current, me, final, victim

vars == << status, seq, nextSeq, procRec, cbFile, secrets, wst, cmd, 
           cancelReq, ready, cbRuns, workerCrashes, wrapperCrashes, intent, 
           stops, drain, drains, procBlind, blinds, pc, current, me, final, 
           victim >>

ProcSet == ({<<"submit", t>> : t \in Tasks}) \cup {<<"worker", "w">>} \cup {<<"env", "e">>} \cup ({<<"wrap", t>> : t \in Tasks}) \cup ({<<"cmd", t>> : t \in Tasks}) \cup ({<<"kill", t>> : t \in Tasks})

Init == (* Global variables *)
        /\ status = [t \in Tasks |-> "none"]
        /\ seq = [t \in Tasks |-> 0]
        /\ nextSeq = 1
        /\ procRec = [t \in Tasks |-> FALSE]
        /\ cbFile = [t \in Tasks |-> FALSE]
        /\ secrets = [t \in Tasks |-> FALSE]
        /\ wst = [t \in Tasks |-> "none"]
        /\ cmd = [t \in Tasks |-> "none"]
        /\ cancelReq = [t \in Tasks |-> FALSE]
        /\ ready = [t \in Tasks |-> "pending"]
        /\ cbRuns = [t \in Tasks |-> <<>>]
        /\ workerCrashes = 0
        /\ wrapperCrashes = 0
        /\ intent = "running"
        /\ stops = 0
        /\ drain = FALSE
        /\ drains = 0
        /\ procBlind = FALSE
        /\ blinds = 0
        (* Process worker *)
        /\ current = "none"
        (* Process wrapper *)
        /\ me = [self \in {<<"wrap", t>> : t \in Tasks} |-> self[2]]
        /\ final = [self \in {<<"wrap", t>> : t \in Tasks} |-> "none"]
        (* Process canceller *)
        /\ victim = [self \in {<<"kill", t>> : t \in Tasks} |-> self[2]]
        /\ pc = [self \in ProcSet |-> CASE self \in {<<"submit", t>> : t \in Tasks} -> "CreateQueued"
                                        [] self = <<"worker", "w">> -> "Reconcile"
                                        [] self = <<"env", "e">> -> "Environment"
                                        [] self \in {<<"wrap", t>> : t \in Tasks} -> "WaitUntilReady"
                                        [] self \in {<<"cmd", t>> : t \in Tasks} -> "CommandRuns"
                                        [] self \in {<<"kill", t>> : t \in Tasks} -> "ReadKillStatus"]

CreateQueued(self) == /\ pc[self] = "CreateQueued"
                      /\ IF Conflict(self[2])
                            THEN /\ status' = [status EXCEPT ![self[2]] = "rejected"]
                                 /\ UNCHANGED << seq, nextSeq, cbFile, secrets >>
                            ELSE /\ status' = [status EXCEPT ![self[2]] = "queued"]
                                 /\ seq' = [seq EXCEPT ![self[2]] = nextSeq]
                                 /\ nextSeq' = nextSeq + 1
                                 /\ cbFile' = [cbFile EXCEPT ![self[2]] = self[2] \in HasCallbacks]
                                 /\ secrets' = [secrets EXCEPT ![self[2]] = TRUE]
                      /\ pc' = [pc EXCEPT ![self] = "Done"]
                      /\ UNCHANGED << procRec, wst, cmd, cancelReq, ready, 
                                      cbRuns, workerCrashes, wrapperCrashes, 
                                      intent, stops, drain, drains, procBlind, 
                                      blinds, current, me, final, victim >>

submitter(self) == CreateQueued(self)

Reconcile == /\ pc[<<"worker", "w">>] = "Reconcile"
             /\ IF drain
                   THEN /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Drained"]
                        /\ UNCHANGED << status, procRec, cbFile, secrets, wst, 
                                        cmd, cbRuns, current >>
                   ELSE /\ IF Orphaned /= {}
                              THEN /\ \E t \in Orphaned:
                                        IF ~(procRec[t] /\ procBlind)
                                           THEN /\ wst' = [wst EXCEPT ![t] = IF procRec[t] /\ GroupAlive(t) THEN "dead" ELSE wst[t]]
                                                /\ cmd' = [cmd EXCEPT ![t] = IF procRec[t] /\ cmd[t] = "running" THEN "fail" ELSE cmd[t]]
                                                /\ IF status[t] = "running"
                                                      THEN /\ status' = [status EXCEPT ![t] = "failed"]
                                                      ELSE /\ TRUE
                                                           /\ UNCHANGED status
                                                /\ procRec' = [procRec EXCEPT ![t] = FALSE]
                                                /\ secrets' = [secrets EXCEPT ![t] = FALSE]
                                           ELSE /\ TRUE
                                                /\ UNCHANGED << status, 
                                                                procRec, 
                                                                secrets, wst, 
                                                                cmd >>
                                   /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Reconcile"]
                                   /\ UNCHANGED << cbFile, cbRuns, current >>
                              ELSE /\ IF procBlind /\ Recorded /= {}
                                         THEN /\ \/ /\ ~procBlind \/ drain
                                                    /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Reconcile"]
                                                    /\ UNCHANGED <<procRec, cbFile, secrets, cbRuns>>
                                                 \/ /\ workerCrashes < MaxWorkerCrashes
                                                    /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Crash"]
                                                    /\ UNCHANGED <<procRec, cbFile, secrets, cbRuns>>
                                                 \/ /\ \E t \in {u \in Recorded : status[u] \in Terminal}:
                                                         /\ IF cbFile[t] /\ t \in HasCallbacks
                                                               THEN /\ cbRuns' = [cbRuns EXCEPT ![t] = AddRun(cbRuns[t], t)]
                                                               ELSE /\ TRUE
                                                                    /\ UNCHANGED cbRuns
                                                         /\ procRec' = [procRec EXCEPT ![t] = FALSE]
                                                         /\ secrets' = [secrets EXCEPT ![t] = FALSE]
                                                         /\ cbFile' = [cbFile EXCEPT ![t] = FALSE]
                                                    /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Reconcile"]
                                              /\ UNCHANGED << status, wst, cmd, 
                                                              current >>
                                         ELSE /\ IF HeadlessGroup /= {}
                                                    THEN /\ \E t \in HeadlessGroup:
                                                              IF ~(procRec[t] /\ procBlind)
                                                                 THEN /\ wst' = [wst EXCEPT ![t] = IF procRec[t] /\ GroupAlive(t) THEN "dead" ELSE wst[t]]
                                                                      /\ cmd' = [cmd EXCEPT ![t] = IF procRec[t] /\ cmd[t] = "running" THEN "fail" ELSE cmd[t]]
                                                                      /\ IF status[t] = "running"
                                                                            THEN /\ status' = [status EXCEPT ![t] = "failed"]
                                                                            ELSE /\ TRUE
                                                                                 /\ UNCHANGED status
                                                                      /\ procRec' = [procRec EXCEPT ![t] = FALSE]
                                                                      /\ secrets' = [secrets EXCEPT ![t] = FALSE]
                                                                 ELSE /\ TRUE
                                                                      /\ UNCHANGED << status, 
                                                                                      procRec, 
                                                                                      secrets, 
                                                                                      wst, 
                                                                                      cmd >>
                                                         /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Reconcile"]
                                                         /\ UNCHANGED << cbFile, 
                                                                         cbRuns, 
                                                                         current >>
                                                    ELSE /\ IF Blocking /= {}
                                                               THEN /\ \/ /\ Blocking = {} \/ HeadlessGroup /= {}
                                                                          /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Reconcile"]
                                                                          /\ UNCHANGED <<wst, current>>
                                                                       \/ /\ \E t \in {u \in Blocking : status[u] = "running"}:
                                                                               /\ current' = t
                                                                               /\ wst' = [wst EXCEPT ![t] = IF wst[t] \in {"waiting", "live", "callback"} THEN "dead" ELSE wst[t]]
                                                                          /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "SignalCommand"]
                                                                       \/ /\ workerCrashes < MaxWorkerCrashes
                                                                          /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Crash"]
                                                                          /\ UNCHANGED <<wst, current>>
                                                                    /\ UNCHANGED << status, 
                                                                                    procRec, 
                                                                                    cbFile, 
                                                                                    secrets, 
                                                                                    cmd, 
                                                                                    cbRuns >>
                                                               ELSE /\ IF DeadRunning /= {}
                                                                          THEN /\ \E t \in DeadRunning:
                                                                                    IF ~(procRec[t] /\ procBlind)
                                                                                       THEN /\ wst' = [wst EXCEPT ![t] = IF procRec[t] /\ GroupAlive(t) THEN "dead" ELSE wst[t]]
                                                                                            /\ cmd' = [cmd EXCEPT ![t] = IF procRec[t] /\ cmd[t] = "running" THEN "fail" ELSE cmd[t]]
                                                                                            /\ IF status[t] = "running"
                                                                                                  THEN /\ status' = [status EXCEPT ![t] = "failed"]
                                                                                                  ELSE /\ TRUE
                                                                                                       /\ UNCHANGED status
                                                                                            /\ procRec' = [procRec EXCEPT ![t] = FALSE]
                                                                                            /\ secrets' = [secrets EXCEPT ![t] = FALSE]
                                                                                       ELSE /\ TRUE
                                                                                            /\ UNCHANGED << status, 
                                                                                                            procRec, 
                                                                                                            secrets, 
                                                                                                            wst, 
                                                                                                            cmd >>
                                                                               /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Reconcile"]
                                                                               /\ UNCHANGED << cbFile, 
                                                                                               cbRuns >>
                                                                          ELSE /\ IF DeadFinished /= {}
                                                                                     THEN /\ \E t \in DeadFinished:
                                                                                               /\ IF cbFile[t] /\ t \in HasCallbacks
                                                                                                     THEN /\ cbRuns' = [cbRuns EXCEPT ![t] = AddRun(cbRuns[t], t)]
                                                                                                     ELSE /\ TRUE
                                                                                                          /\ UNCHANGED cbRuns
                                                                                               /\ procRec' = [procRec EXCEPT ![t] = FALSE]
                                                                                               /\ secrets' = [secrets EXCEPT ![t] = FALSE]
                                                                                               /\ cbFile' = [cbFile EXCEPT ![t] = FALSE]
                                                                                          /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Reconcile"]
                                                                                     ELSE /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "ReconcileCleanup"]
                                                                                          /\ UNCHANGED << procRec, 
                                                                                                          cbFile, 
                                                                                                          secrets, 
                                                                                                          cbRuns >>
                                                                               /\ UNCHANGED << status, 
                                                                                               wst, 
                                                                                               cmd >>
                                                                    /\ UNCHANGED current
             /\ UNCHANGED << seq, nextSeq, cancelReq, ready, workerCrashes, 
                             wrapperCrashes, intent, stops, drain, drains, 
                             procBlind, blinds, me, final, victim >>

ReconcileCleanup == /\ pc[<<"worker", "w">>] = "ReconcileCleanup"
                    /\ IF PendingCleanup /= {}
                          THEN /\ \E t \in PendingCleanup:
                                    \/ /\ IF cbFile[t] /\ t \in HasCallbacks
                                             THEN /\ cbRuns' = [cbRuns EXCEPT ![t] = AddRun(cbRuns[t], t)]
                                             ELSE /\ TRUE
                                                  /\ UNCHANGED cbRuns
                                       /\ procRec' = [procRec EXCEPT ![t] = FALSE]
                                       /\ secrets' = [secrets EXCEPT ![t] = FALSE]
                                       /\ cbFile' = [cbFile EXCEPT ![t] = FALSE]
                                    \/ /\ procBlind
                                       /\ UNCHANGED <<procRec, cbFile, secrets, cbRuns>>
                               /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Reconcile"]
                          ELSE /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "ClaimNext"]
                               /\ UNCHANGED << procRec, cbFile, secrets, 
                                               cbRuns >>
                    /\ UNCHANGED << status, seq, nextSeq, wst, cmd, cancelReq, 
                                    ready, workerCrashes, wrapperCrashes, 
                                    intent, stops, drain, drains, procBlind, 
                                    blinds, current, me, final, victim >>

ClaimNext == /\ pc[<<"worker", "w">>] = "ClaimNext"
             /\ Queued /= {} \/ Orphaned \cup Recorded \cup PendingCleanup /= {} \/ drain
             /\ IF Queued = {} \/ drain \/ intent = "stopped"
                   THEN /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Reconcile"]
                        /\ UNCHANGED << status, current >>
                   ELSE /\ current' = NextQueued
                        /\ status' = [status EXCEPT ![current'] = "running"]
                        /\ \/ /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "StartProcess"]
                           \/ /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Crash"]
             /\ UNCHANGED << seq, nextSeq, procRec, cbFile, secrets, wst, cmd, 
                             cancelReq, ready, cbRuns, workerCrashes, 
                             wrapperCrashes, intent, stops, drain, drains, 
                             procBlind, blinds, me, final, victim >>

StartProcess == /\ pc[<<"worker", "w">>] = "StartProcess"
                /\ \/ /\ wst' = [wst EXCEPT ![current] = "waiting"]
                      /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "WriteProcess"]
                      /\ UNCHANGED <<status, procRec, secrets, cmd>>
                   \/ /\ wst' = [wst EXCEPT ![current] = "waiting"]
                      /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Crash"]
                      /\ UNCHANGED <<status, procRec, secrets, cmd>>
                   \/ /\ IF ~(procRec[current] /\ procBlind)
                            THEN /\ wst' = [wst EXCEPT ![current] = IF procRec[current] /\ GroupAlive(current) THEN "dead" ELSE wst[current]]
                                 /\ cmd' = [cmd EXCEPT ![current] = IF procRec[current] /\ cmd[current] = "running" THEN "fail" ELSE cmd[current]]
                                 /\ IF status[current] = "running"
                                       THEN /\ status' = [status EXCEPT ![current] = "failed"]
                                       ELSE /\ TRUE
                                            /\ UNCHANGED status
                                 /\ procRec' = [procRec EXCEPT ![current] = FALSE]
                                 /\ secrets' = [secrets EXCEPT ![current] = FALSE]
                            ELSE /\ TRUE
                                 /\ UNCHANGED << status, procRec, secrets, wst, 
                                                 cmd >>
                      /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Reconcile"]
                /\ UNCHANGED << seq, nextSeq, cbFile, cancelReq, ready, cbRuns, 
                                workerCrashes, wrapperCrashes, intent, stops, 
                                drain, drains, procBlind, blinds, current, me, 
                                final, victim >>

WriteProcess == /\ pc[<<"worker", "w">>] = "WriteProcess"
                /\ procRec' = [procRec EXCEPT ![current] = TRUE]
                /\ \/ /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "SignalReady"]
                   \/ /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Crash"]
                /\ UNCHANGED << status, seq, nextSeq, cbFile, secrets, wst, 
                                cmd, cancelReq, ready, cbRuns, workerCrashes, 
                                wrapperCrashes, intent, stops, drain, drains, 
                                procBlind, blinds, current, me, final, victim >>

SignalReady == /\ pc[<<"worker", "w">>] = "SignalReady"
               /\ IF wst[current] = "waiting"
                     THEN /\ ready' = [ready EXCEPT ![current] = "ok"]
                          /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "WaitForTask"]
                          /\ UNCHANGED << status, procRec, secrets >>
                     ELSE /\ IF status[current] = "running"
                                THEN /\ status' = [status EXCEPT ![current] = "failed"]
                                ELSE /\ TRUE
                                     /\ UNCHANGED status
                          /\ procRec' = [procRec EXCEPT ![current] = FALSE]
                          /\ secrets' = [secrets EXCEPT ![current] = FALSE]
                          /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Reconcile"]
                          /\ ready' = ready
               /\ UNCHANGED << seq, nextSeq, cbFile, wst, cmd, cancelReq, 
                               cbRuns, workerCrashes, wrapperCrashes, intent, 
                               stops, drain, drains, procBlind, blinds, 
                               current, me, final, victim >>

WaitForTask == /\ pc[<<"worker", "w">>] = "WaitForTask"
               /\ \/ /\ ~GroupAlive(current)
                     /\ IF ~(procRec[current] /\ procBlind)
                           THEN /\ wst' = [wst EXCEPT ![current] = IF procRec[current] /\ GroupAlive(current) THEN "dead" ELSE wst[current]]
                                /\ cmd' = [cmd EXCEPT ![current] = IF procRec[current] /\ cmd[current] = "running" THEN "fail" ELSE cmd[current]]
                                /\ IF status[current] = "running"
                                      THEN /\ status' = [status EXCEPT ![current] = "failed"]
                                      ELSE /\ TRUE
                                           /\ UNCHANGED status
                                /\ procRec' = [procRec EXCEPT ![current] = FALSE]
                                /\ secrets' = [secrets EXCEPT ![current] = FALSE]
                           ELSE /\ TRUE
                                /\ UNCHANGED << status, procRec, secrets, wst, 
                                                cmd >>
                     /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Reconcile"]
                  \/ /\ status[current] = "running" /\ ~procBlind
                     /\ wst' = [wst EXCEPT ![current] = IF wst[current] \in {"waiting", "live", "callback"} THEN "dead" ELSE wst[current]]
                     /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "SignalCommand"]
                     /\ UNCHANGED <<status, procRec, secrets, cmd>>
                  \/ /\ workerCrashes < MaxWorkerCrashes
                     /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Crash"]
                     /\ UNCHANGED <<status, procRec, secrets, wst, cmd>>
               /\ UNCHANGED << seq, nextSeq, cbFile, cancelReq, ready, cbRuns, 
                               workerCrashes, wrapperCrashes, intent, stops, 
                               drain, drains, procBlind, blinds, current, me, 
                               final, victim >>

SignalCommand == /\ pc[<<"worker", "w">>] = "SignalCommand"
                 /\ \/ /\ IF cmd[current] = "running"
                             THEN /\ cmd' = [cmd EXCEPT ![current] = "overdue"]
                             ELSE /\ TRUE
                                  /\ cmd' = cmd
                       /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "InterruptOverdue"]
                    \/ /\ workerCrashes < MaxWorkerCrashes
                       /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Crash"]
                       /\ cmd' = cmd
                 /\ UNCHANGED << status, seq, nextSeq, procRec, cbFile, 
                                 secrets, wst, cancelReq, ready, cbRuns, 
                                 workerCrashes, wrapperCrashes, intent, stops, 
                                 drain, drains, procBlind, blinds, current, me, 
                                 final, victim >>

InterruptOverdue == /\ pc[<<"worker", "w">>] = "InterruptOverdue"
                    /\ \/ /\ IF ~(procRec[current] /\ procBlind)
                                THEN /\ wst' = [wst EXCEPT ![current] = IF procRec[current] /\ GroupAlive(current) THEN "dead" ELSE wst[current]]
                                     /\ cmd' = [cmd EXCEPT ![current] = IF procRec[current] /\ cmd[current] = "running" THEN "fail" ELSE cmd[current]]
                                     /\ IF status[current] = "running"
                                           THEN /\ status' = [status EXCEPT ![current] = "failed"]
                                           ELSE /\ TRUE
                                                /\ UNCHANGED status
                                     /\ procRec' = [procRec EXCEPT ![current] = FALSE]
                                     /\ secrets' = [secrets EXCEPT ![current] = FALSE]
                                ELSE /\ TRUE
                                     /\ UNCHANGED << status, procRec, secrets, 
                                                     wst, cmd >>
                          /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Reconcile"]
                       \/ /\ workerCrashes < MaxWorkerCrashes
                          /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Crash"]
                          /\ UNCHANGED <<status, procRec, secrets, wst, cmd>>
                    /\ UNCHANGED << seq, nextSeq, cbFile, cancelReq, ready, 
                                    cbRuns, workerCrashes, wrapperCrashes, 
                                    intent, stops, drain, drains, procBlind, 
                                    blinds, current, me, final, victim >>

Crash == /\ pc[<<"worker", "w">>] = "Crash"
         /\ workerCrashes' = workerCrashes + 1
         /\ ready' = [t \in Tasks |-> IF ready[t] = "pending" THEN "closed" ELSE ready[t]]
         /\ current' = "none"
         /\ drain' = FALSE
         /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Reconcile"]
         /\ UNCHANGED << status, seq, nextSeq, procRec, cbFile, secrets, wst, 
                         cmd, cancelReq, cbRuns, wrapperCrashes, intent, stops, 
                         drains, procBlind, blinds, me, final, victim >>

Drained == /\ pc[<<"worker", "w">>] = "Drained"
           /\ drain' = FALSE
           /\ current' = "none"
           /\ pc' = [pc EXCEPT ![<<"worker", "w">>] = "Reconcile"]
           /\ UNCHANGED << status, seq, nextSeq, procRec, cbFile, secrets, wst, 
                           cmd, cancelReq, ready, cbRuns, workerCrashes, 
                           wrapperCrashes, intent, stops, drains, procBlind, 
                           blinds, me, final, victim >>

worker == Reconcile \/ ReconcileCleanup \/ ClaimNext \/ StartProcess
             \/ WriteProcess \/ SignalReady \/ WaitForTask \/ SignalCommand
             \/ InterruptOverdue \/ Crash \/ Drained

Environment == /\ pc[<<"env", "e">>] = "Environment"
               /\ \/ /\ stops < MaxStops /\ intent = "running"
                     /\ /\ intent' = "stopped"
                        /\ stops' = stops + 1
                     /\ UNCHANGED <<drain, drains, procBlind, blinds>>
                  \/ /\ intent = "stopped"
                     /\ intent' = "running"
                     /\ UNCHANGED <<stops, drain, drains, procBlind, blinds>>
                  \/ /\ drains < MaxDrains
                     /\ /\ drain' = TRUE
                        /\ drains' = drains + 1
                     /\ UNCHANGED <<intent, stops, procBlind, blinds>>
                  \/ /\ blinds < MaxBlinds /\ ~procBlind
                     /\ /\ blinds' = blinds + 1
                        /\ procBlind' = TRUE
                     /\ UNCHANGED <<intent, stops, drain, drains>>
                  \/ /\ procBlind
                     /\ procBlind' = FALSE
                     /\ UNCHANGED <<intent, stops, drain, drains, blinds>>
               /\ pc' = [pc EXCEPT ![<<"env", "e">>] = "Environment"]
               /\ UNCHANGED << status, seq, nextSeq, procRec, cbFile, secrets, 
                               wst, cmd, cancelReq, ready, cbRuns, 
                               workerCrashes, wrapperCrashes, current, me, 
                               final, victim >>

environment == Environment

WaitUntilReady(self) == /\ pc[self] = "WaitUntilReady"
                        /\ wst[me[self]] = "dead" \/ (wst[me[self]] = "waiting" /\ ready[me[self]] /= "pending")
                        /\ IF wst[me[self]] = "dead"
                              THEN /\ pc' = [pc EXCEPT ![self] = "WDone"]
                                   /\ wst' = wst
                              ELSE /\ IF ready[me[self]] = "closed"
                                         THEN /\ wst' = [wst EXCEPT ![me[self]] = "exited"]
                                              /\ pc' = [pc EXCEPT ![self] = "WDone"]
                                         ELSE /\ pc' = [pc EXCEPT ![self] = "ReadStatus"]
                                              /\ wst' = wst
                        /\ UNCHANGED << status, seq, nextSeq, procRec, cbFile, 
                                        secrets, cmd, cancelReq, ready, cbRuns, 
                                        workerCrashes, wrapperCrashes, intent, 
                                        stops, drain, drains, procBlind, 
                                        blinds, current, me, final, victim >>

ReadStatus(self) == /\ pc[self] = "ReadStatus"
                    /\ IF wst[me[self]] = "dead"
                          THEN /\ pc' = [pc EXCEPT ![self] = "WDone"]
                               /\ UNCHANGED << wst, cmd >>
                          ELSE /\ IF status[me[self]] /= "running"
                                     THEN /\ wst' = [wst EXCEPT ![me[self]] = "exited"]
                                          /\ pc' = [pc EXCEPT ![self] = "WDone"]
                                          /\ cmd' = cmd
                                     ELSE /\ wst' = [wst EXCEPT ![me[self]] = "live"]
                                          /\ cmd' = [cmd EXCEPT ![me[self]] = "running"]
                                          /\ pc' = [pc EXCEPT ![self] = "CommandExit"]
                    /\ UNCHANGED << status, seq, nextSeq, procRec, cbFile, 
                                    secrets, cancelReq, ready, cbRuns, 
                                    workerCrashes, wrapperCrashes, intent, 
                                    stops, drain, drains, procBlind, blinds, 
                                    current, me, final, victim >>

CommandExit(self) == /\ pc[self] = "CommandExit"
                     /\ wst[me[self]] = "dead" \/ cmd[me[self]] /= "running"
                     /\ IF wst[me[self]] = "dead"
                           THEN /\ pc' = [pc EXCEPT ![self] = "WDone"]
                                /\ UNCHANGED << secrets, wst, wrapperCrashes >>
                           ELSE /\ secrets' = [secrets EXCEPT ![me[self]] = FALSE]
                                /\ \/ /\ TRUE
                                      /\ pc' = [pc EXCEPT ![self] = "FinalizeTask"]
                                      /\ UNCHANGED <<wst, wrapperCrashes>>
                                   \/ /\ wrapperCrashes < MaxWrapperCrashes
                                      /\ wrapperCrashes' = wrapperCrashes + 1
                                      /\ wst' = [wst EXCEPT ![me[self]] = "dead"]
                                      /\ pc' = [pc EXCEPT ![self] = "WDone"]
                     /\ UNCHANGED << status, seq, nextSeq, procRec, cbFile, 
                                     cmd, cancelReq, ready, cbRuns, 
                                     workerCrashes, intent, stops, drain, 
                                     drains, procBlind, blinds, current, me, 
                                     final, victim >>

FinalizeTask(self) == /\ pc[self] = "FinalizeTask"
                      /\ IF wst[me[self]] = "dead"
                            THEN /\ pc' = [pc EXCEPT ![self] = "WDone"]
                                 /\ UNCHANGED << status, wst, final >>
                            ELSE /\ IF status[me[self]] = "running"
                                       THEN /\ status' = [status EXCEPT ![me[self]] = IF cancelReq[me[self]] THEN "killed"
                                                                                      ELSE IF cmd[me[self]] = "ok" THEN "success" ELSE "failed"]
                                       ELSE /\ TRUE
                                            /\ UNCHANGED status
                                 /\ final' = [final EXCEPT ![self] = status'[me[self]]]
                                 /\ IF cbFile[me[self]] /\ me[self] \in HasCallbacks
                                       THEN /\ wst' = [wst EXCEPT ![me[self]] = "callback"]
                                       ELSE /\ TRUE
                                            /\ wst' = wst
                                 /\ pc' = [pc EXCEPT ![self] = "CallbackHandler"]
                      /\ UNCHANGED << seq, nextSeq, procRec, cbFile, secrets, 
                                      cmd, cancelReq, ready, cbRuns, 
                                      workerCrashes, wrapperCrashes, intent, 
                                      stops, drain, drains, procBlind, blinds, 
                                      current, me, victim >>

CallbackHandler(self) == /\ pc[self] = "CallbackHandler"
                         /\ IF wst[me[self]] = "dead"
                               THEN /\ pc' = [pc EXCEPT ![self] = "WDone"]
                                    /\ UNCHANGED << wst, cbRuns, 
                                                    wrapperCrashes >>
                               ELSE /\ IF wst[me[self]] = "callback"
                                          THEN /\ cbRuns' = [cbRuns EXCEPT ![me[self]] = IF Len(cbRuns[me[self]]) < 2 THEN Append(cbRuns[me[self]], TriggerOf(final[self])) ELSE cbRuns[me[self]]]
                                               /\ \/ /\ TRUE
                                                     /\ pc' = [pc EXCEPT ![self] = "RemoveCallbacks"]
                                                     /\ UNCHANGED <<wst, wrapperCrashes>>
                                                  \/ /\ wrapperCrashes < MaxWrapperCrashes
                                                     /\ wrapperCrashes' = wrapperCrashes + 1
                                                     /\ wst' = [wst EXCEPT ![me[self]] = "dead"]
                                                     /\ pc' = [pc EXCEPT ![self] = "WDone"]
                                          ELSE /\ pc' = [pc EXCEPT ![self] = "RemoveCallbacks"]
                                               /\ UNCHANGED << wst, cbRuns, 
                                                               wrapperCrashes >>
                         /\ UNCHANGED << status, seq, nextSeq, procRec, cbFile, 
                                         secrets, cmd, cancelReq, ready, 
                                         workerCrashes, intent, stops, drain, 
                                         drains, procBlind, blinds, current, 
                                         me, final, victim >>

RemoveCallbacks(self) == /\ pc[self] = "RemoveCallbacks"
                         /\ IF wst[me[self]] /= "dead"
                               THEN /\ cbFile' = [cbFile EXCEPT ![me[self]] = FALSE]
                                    /\ wst' = [wst EXCEPT ![me[self]] = "exited"]
                               ELSE /\ TRUE
                                    /\ UNCHANGED << cbFile, wst >>
                         /\ pc' = [pc EXCEPT ![self] = "WDone"]
                         /\ UNCHANGED << status, seq, nextSeq, procRec, 
                                         secrets, cmd, cancelReq, ready, 
                                         cbRuns, workerCrashes, wrapperCrashes, 
                                         intent, stops, drain, drains, 
                                         procBlind, blinds, current, me, final, 
                                         victim >>

WDone(self) == /\ pc[self] = "WDone"
               /\ TRUE
               /\ pc' = [pc EXCEPT ![self] = "Done"]
               /\ UNCHANGED << status, seq, nextSeq, procRec, cbFile, secrets, 
                               wst, cmd, cancelReq, ready, cbRuns, 
                               workerCrashes, wrapperCrashes, intent, stops, 
                               drain, drains, procBlind, blinds, current, me, 
                               final, victim >>

wrapper(self) == WaitUntilReady(self) \/ ReadStatus(self)
                    \/ CommandExit(self) \/ FinalizeTask(self)
                    \/ CallbackHandler(self) \/ RemoveCallbacks(self)
                    \/ WDone(self)

CommandRuns(self) == /\ pc[self] = "CommandRuns"
                     /\ cmd[self[2]] /= "none"
                     /\ IF cmd[self[2]] = "running"
                           THEN /\ \/ /\ cmd' = [cmd EXCEPT ![self[2]] = "ok"]
                                   \/ /\ cmd' = [cmd EXCEPT ![self[2]] = "fail"]
                           ELSE /\ TRUE
                                /\ cmd' = cmd
                     /\ pc' = [pc EXCEPT ![self] = "Done"]
                     /\ UNCHANGED << status, seq, nextSeq, procRec, cbFile, 
                                     secrets, wst, cancelReq, ready, cbRuns, 
                                     workerCrashes, wrapperCrashes, intent, 
                                     stops, drain, drains, procBlind, blinds, 
                                     current, me, final, victim >>

command(self) == CommandRuns(self)

ReadKillStatus(self) == /\ pc[self] = "ReadKillStatus"
                        /\ IF status[victim[self]] = "queued"
                              THEN /\ pc' = [pc EXCEPT ![self] = "KillQueued"]
                              ELSE /\ IF status[victim[self]] = "running" /\ victim[self] \in Cancellable
                                         THEN /\ pc' = [pc EXCEPT ![self] = "Cancel"]
                                         ELSE /\ pc' = [pc EXCEPT ![self] = "KDone"]
                        /\ UNCHANGED << status, seq, nextSeq, procRec, cbFile, 
                                        secrets, wst, cmd, cancelReq, ready, 
                                        cbRuns, workerCrashes, wrapperCrashes, 
                                        intent, stops, drain, drains, 
                                        procBlind, blinds, current, me, final, 
                                        victim >>

KillQueued(self) == /\ pc[self] = "KillQueued"
                    /\ IF status[victim[self]] /= "queued"
                          THEN /\ pc' = [pc EXCEPT ![self] = "ReadKillStatus"]
                               /\ UNCHANGED status
                          ELSE /\ status' = [status EXCEPT ![victim[self]] = "killed"]
                               /\ \/ /\ TRUE
                                     /\ pc' = [pc EXCEPT ![self] = "RemoveQueuedSecrets"]
                                  \/ /\ pc' = [pc EXCEPT ![self] = "KDone"]
                    /\ UNCHANGED << seq, nextSeq, procRec, cbFile, secrets, 
                                    wst, cmd, cancelReq, ready, cbRuns, 
                                    workerCrashes, wrapperCrashes, intent, 
                                    stops, drain, drains, procBlind, blinds, 
                                    current, me, final, victim >>

RemoveQueuedSecrets(self) == /\ pc[self] = "RemoveQueuedSecrets"
                             /\ secrets' = [secrets EXCEPT ![victim[self]] = FALSE]
                             /\ pc' = [pc EXCEPT ![self] = "KDone"]
                             /\ UNCHANGED << status, seq, nextSeq, procRec, 
                                             cbFile, wst, cmd, cancelReq, 
                                             ready, cbRuns, workerCrashes, 
                                             wrapperCrashes, intent, stops, 
                                             drain, drains, procBlind, blinds, 
                                             current, me, final, victim >>

Cancel(self) == /\ pc[self] = "Cancel"
                /\ IF status[victim[self]] /= "running" \/ ~procRec[victim[self]] \/ procBlind
                      THEN /\ pc' = [pc EXCEPT ![self] = "KDone"]
                           /\ UNCHANGED << status, procRec, secrets, wst, cmd >>
                      ELSE /\ IF ~GroupAlive(victim[self])
                                 THEN /\ IF ~(procRec[victim[self]] /\ procBlind)
                                            THEN /\ wst' = [wst EXCEPT ![victim[self]] = IF procRec[victim[self]] /\ GroupAlive(victim[self]) THEN "dead" ELSE wst[victim[self]]]
                                                 /\ cmd' = [cmd EXCEPT ![victim[self]] = IF procRec[victim[self]] /\ cmd[victim[self]] = "running" THEN "fail" ELSE cmd[victim[self]]]
                                                 /\ IF status[victim[self]] = "running"
                                                       THEN /\ status' = [status EXCEPT ![victim[self]] = "failed"]
                                                       ELSE /\ TRUE
                                                            /\ UNCHANGED status
                                                 /\ procRec' = [procRec EXCEPT ![victim[self]] = FALSE]
                                                 /\ secrets' = [secrets EXCEPT ![victim[self]] = FALSE]
                                            ELSE /\ TRUE
                                                 /\ UNCHANGED << status, 
                                                                 procRec, 
                                                                 secrets, wst, 
                                                                 cmd >>
                                      /\ pc' = [pc EXCEPT ![self] = "KDone"]
                                 ELSE /\ pc' = [pc EXCEPT ![self] = "SignalTerm"]
                                      /\ UNCHANGED << status, procRec, secrets, 
                                                      wst, cmd >>
                /\ UNCHANGED << seq, nextSeq, cbFile, cancelReq, ready, cbRuns, 
                                workerCrashes, wrapperCrashes, intent, stops, 
                                drain, drains, procBlind, blinds, current, me, 
                                final, victim >>

SignalTerm(self) == /\ pc[self] = "SignalTerm"
                    /\ IF procBlind
                          THEN /\ pc' = [pc EXCEPT ![self] = "KDone"]
                               /\ UNCHANGED << status, procRec, secrets, wst, 
                                               cmd, cancelReq >>
                          ELSE /\ IF ~GroupAlive(victim[self])
                                     THEN /\ IF ~(procRec[victim[self]] /\ procBlind)
                                                THEN /\ wst' = [wst EXCEPT ![victim[self]] = IF procRec[victim[self]] /\ GroupAlive(victim[self]) THEN "dead" ELSE wst[victim[self]]]
                                                     /\ cmd' = [cmd EXCEPT ![victim[self]] = IF procRec[victim[self]] /\ cmd[victim[self]] = "running" THEN "fail" ELSE cmd[victim[self]]]
                                                     /\ IF status[victim[self]] = "running"
                                                           THEN /\ status' = [status EXCEPT ![victim[self]] = "failed"]
                                                           ELSE /\ TRUE
                                                                /\ UNCHANGED status
                                                     /\ procRec' = [procRec EXCEPT ![victim[self]] = FALSE]
                                                     /\ secrets' = [secrets EXCEPT ![victim[self]] = FALSE]
                                                ELSE /\ TRUE
                                                     /\ UNCHANGED << status, 
                                                                     procRec, 
                                                                     secrets, 
                                                                     wst, cmd >>
                                          /\ pc' = [pc EXCEPT ![self] = "KDone"]
                                          /\ UNCHANGED cancelReq
                                     ELSE /\ IF wst[victim[self]] \in {"waiting", "live", "callback"}
                                                THEN /\ cancelReq' = [cancelReq EXCEPT ![victim[self]] = TRUE]
                                                ELSE /\ TRUE
                                                     /\ UNCHANGED cancelReq
                                          /\ IF cmd[victim[self]] = "running"
                                                THEN /\ cmd' = [cmd EXCEPT ![victim[self]] = "fail"]
                                                ELSE /\ TRUE
                                                     /\ cmd' = cmd
                                          /\ \/ /\ TRUE
                                                /\ pc' = [pc EXCEPT ![self] = "MarkKilled"]
                                             \/ /\ pc' = [pc EXCEPT ![self] = "KDone"]
                                          /\ UNCHANGED << status, procRec, 
                                                          secrets, wst >>
                    /\ UNCHANGED << seq, nextSeq, cbFile, ready, cbRuns, 
                                    workerCrashes, wrapperCrashes, intent, 
                                    stops, drain, drains, procBlind, blinds, 
                                    current, me, final, victim >>

MarkKilled(self) == /\ pc[self] = "MarkKilled"
                    /\ secrets' = [secrets EXCEPT ![victim[self]] = FALSE]
                    /\ IF status[victim[self]] = "running"
                          THEN /\ status' = [status EXCEPT ![victim[self]] = "killed"]
                          ELSE /\ TRUE
                               /\ UNCHANGED status
                    /\ \/ /\ TRUE
                          /\ pc' = [pc EXCEPT ![self] = "WaitForExit"]
                       \/ /\ pc' = [pc EXCEPT ![self] = "KDone"]
                    /\ UNCHANGED << seq, nextSeq, procRec, cbFile, wst, cmd, 
                                    cancelReq, ready, cbRuns, workerCrashes, 
                                    wrapperCrashes, intent, stops, drain, 
                                    drains, procBlind, blinds, current, me, 
                                    final, victim >>

WaitForExit(self) == /\ pc[self] = "WaitForExit"
                     /\ \/ /\ ~GroupAlive(victim[self]) /\ ~procBlind
                           /\ procRec' = [procRec EXCEPT ![victim[self]] = FALSE]
                           /\ secrets' = [secrets EXCEPT ![victim[self]] = FALSE]
                           /\ UNCHANGED <<wst, cmd>>
                        \/ /\ wst[victim[self]] = "callback"
                           /\ UNCHANGED <<procRec, secrets, wst, cmd>>
                        \/ /\ IF wst[victim[self]] /= "callback" /\ ~procBlind
                                 THEN /\ wst' = [wst EXCEPT ![victim[self]] = IF GroupAlive(victim[self]) THEN "dead" ELSE wst[victim[self]]]
                                      /\ cmd' = [cmd EXCEPT ![victim[self]] = IF cmd[victim[self]] = "running" THEN "fail" ELSE cmd[victim[self]]]
                                      /\ procRec' = [procRec EXCEPT ![victim[self]] = FALSE]
                                      /\ secrets' = [secrets EXCEPT ![victim[self]] = FALSE]
                                 ELSE /\ TRUE
                                      /\ UNCHANGED << procRec, secrets, wst, 
                                                      cmd >>
                     /\ pc' = [pc EXCEPT ![self] = "KDone"]
                     /\ UNCHANGED << status, seq, nextSeq, cbFile, cancelReq, 
                                     ready, cbRuns, workerCrashes, 
                                     wrapperCrashes, intent, stops, drain, 
                                     drains, procBlind, blinds, current, me, 
                                     final, victim >>

KDone(self) == /\ pc[self] = "KDone"
               /\ TRUE
               /\ pc' = [pc EXCEPT ![self] = "Done"]
               /\ UNCHANGED << status, seq, nextSeq, procRec, cbFile, secrets, 
                               wst, cmd, cancelReq, ready, cbRuns, 
                               workerCrashes, wrapperCrashes, intent, stops, 
                               drain, drains, procBlind, blinds, current, me, 
                               final, victim >>

canceller(self) == ReadKillStatus(self) \/ KillQueued(self)
                      \/ RemoveQueuedSecrets(self) \/ Cancel(self)
                      \/ SignalTerm(self) \/ MarkKilled(self)
                      \/ WaitForExit(self) \/ KDone(self)

(* Allow infinite stuttering to prevent deadlock on termination. *)
Terminating == /\ \A self \in ProcSet: pc[self] = "Done"
               /\ UNCHANGED vars

Next == worker \/ environment
           \/ (\E self \in {<<"submit", t>> : t \in Tasks}: submitter(self))
           \/ (\E self \in {<<"wrap", t>> : t \in Tasks}: wrapper(self))
           \/ (\E self \in {<<"cmd", t>> : t \in Tasks}: command(self))
           \/ (\E self \in {<<"kill", t>> : t \in Tasks}: canceller(self))
           \/ Terminating

Spec == /\ Init /\ [][Next]_vars
        /\ \A self \in {<<"submit", t>> : t \in Tasks} : WF_vars(submitter(self))
        /\ WF_vars(worker)
        /\ WF_vars(environment)
        /\ \A self \in {<<"wrap", t>> : t \in Tasks} : WF_vars(wrapper(self))
        /\ \A self \in {<<"cmd", t>> : t \in Tasks} : WF_vars(command(self))

Termination == <>(\A self \in ProcSet: pc[self] = "Done")

\* END TRANSLATION 

\* ---- invariants ----
TypeOK ==
  /\ \A t \in Tasks : status[t] \in {"none", "queued", "running", "rejected"} \cup Terminal
  /\ \A t \in Tasks : wst[t] \in {"none", "waiting", "live", "callback", "exited", "dead"}
  /\ \A t \in Tasks : cmd[t] \in {"none", "running", "ok", "fail", "overdue"}

\* The worker runs one task at a time
OneRunningTask == Cardinality({t \in Tasks : status[t] = "running"}) <= 1

\* At most one task command runs on the host
OneLiveCommand == Cardinality({t \in Tasks : cmd[t] = "running"}) <= 1

\* Two tasks never hold the same resource key
ResourceExclusive ==
  \A t, u \in Tasks : (t /= u /\ Holding(t) /\ Holding(u)) => Res[t] \cap Res[u] = {}

\* A wrapper whose ready pipe closed can only exit, so it needs no resource
LiveGroupHoldsResources == \A t \in Tasks : GroupAlive(t) /\ ready[t] /= "closed" => Holding(t)

\* A command starts only after the worker claims its task
CommandOnlyAfterClaim == \A t \in Tasks : cmd[t] /= "none" => status[t] \in {"running"} \cup Terminal

\* Each callback run uses the trigger of the final status
CallbackMatchesStatus ==
  \A t \in Tasks : \A i \in DOMAIN cbRuns[t] :
    status[t] \in Terminal /\ cbRuns[t][i] = TriggerOf(status[t])

\* The wrapper never finalizes a task whose command the time limit killed: the worker records task_timeout
TimeoutEndsTheTask == \A t \in Tasks : cmd[t] = "overdue" => wst[t] \notin {"callback", "exited"}

\* Breaks with a wrapper crash: callbacks are at least once (see README)
CallbackAtMostOnce == \A t \in Tasks : Len(cbRuns[t]) <= 1

\* ---- temporal properties ----
\* The worker claims no task while its intent is stopped or it drains
NoClaimWhileStopped ==
  [][\A t \in Tasks : (status[t] = "queued" /\ status'[t] = "running") => (intent = "running" /\ ~drain)]_<<status, intent, drain>>

\* Status changes only by an Allowed move
StatusMovesForward ==
  [][\A t \in Tasks : status'[t] = status[t] \/ <<status[t], status'[t]>> \in Allowed]_status

\* Final state: terminal status, no live pid, no process.json, no callbacks.json
Settled(t) == status[t] \in Terminal \cup {"rejected"} /\ ~GroupAlive(t) /\ ~procRec[t] /\ ~cbFile[t]

\* No task stays active or holds its resource forever, so the queue cannot block
EveryTaskSettles == <>[](\A t \in Tasks : Settled(t))

\* secrets.json of every task is removed in the end
SecretsEventuallyGone == <>[](\A t \in Tasks : ~secrets[t])

\* Each finished task with callbacks runs its callback at least once
CallbackEventuallyRuns ==
  <>[](\A t \in Tasks : (t \in HasCallbacks /\ status[t] \in Terminal) => Len(cbRuns[t]) >= 1)
====
