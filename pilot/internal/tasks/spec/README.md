# Task queue spec

`TaskQueue.tla` is a PlusCal model of the task queue in `pilot/internal/tasks`. TLC checks every state of the model in small bounds: 2 tasks, 1 worker, at most 1 worker crash, at most 1 wrapper crash, and at most 1 stop, 1 drain and 1 failed `/proc` scan. A pass is true only for these bounds.

`tests/pilot/managers/task/test_task_queue_model.py` drives the real store, queue, process control and wrapper steps with Hypothesis and checks the same invariants. Only `/proc` and signals are fake.

## When you change the task queue

1. Change the PlusCal part of `TaskQueue.tla` first. One label is one atomic step in the code. Name the label after its method.
2. Translate and run TLC on each config (commands below).
3. Show the model change and the TLC result to a person and get approval before you change the code.
4. Change the code, then update the Hypothesis machine so that each rule still calls the real code.

## Run

```sh
JAR=/path/to/tla2tools.jar  # v1.7.4
cd pilot/internal/tasks/spec
java -cp $JAR pcal.trans -nocfg TaskQueue.tla
for config in Safety WrapperCrash Disjoint Liveness Drain ProcBlind; do
  java -cp $JAR tlc2.TLC -workers auto -metadir /tmp/tlc-taskqueue -config $config.cfg TaskQueue.tla
done
cd - && uv run pytest tests/pilot/managers/task/test_task_queue_model.py
```

CI (`.github/workflows/task-queue-spec.yml`) translates the model again with TLA+ tools v1.7.4 and fails when the result differs from the committed file. Use the same version to translate.

## Configs

| Config | Checks | States |
| --- | --- | --- |
| `Safety.cfg` | All invariants, shared resource, no wrapper crash | 8,389,755 |
| `WrapperCrash.cfg` | Invariants and liveness with a wrapper crash | 3,458,115 |
| `Disjoint.cfg` | Invariants and liveness with separate resources | 3,569,529 |
| `Liveness.cfg` | Every task settles, every callback runs and every secret is removed | 8,164,913 |
| `Drain.cfg` | Stop intent and drain: no claim while stopped or draining, and every task still settles | 21,811,104 |
| `ProcBlind.cfg` | The `/proc` scan fails, then the UNKNOWN grace period ends: invariants and liveness | 2,629,301 |

`EveryTaskSettles` is the main liveness rule: each task ends in a terminal status with no live process, no `process.json` and no `callbacks.json`, so no task can block the queue forever.

## Known break

The break has a strict `xfail` test in the Hypothesis file.

- `CallbackAtMostOnce` breaks when a wrapper crash is allowed. The wrapper runs the callback (`wrapper.py`, `callback_handler`) and dies before it removes `callbacks.json`. Reconcile then runs the callback again. Callbacks are at least once, so they must be idempotent.

## Bugs the model found

- A finished task's callback ran on each reconcile while the `/proc` scan failed. `_recover_finished_task` now checks ownership before it runs the callback.
- After the grace period, a running task whose process could not be inspected stayed RUNNING, and reconcile claimed the next task. Reconcile now returns that task, so it blocks the queue.
- The time limit killed the command before the wrapper. The wrapper could then record `command_failed` and start the failure callback, and the worker could run that callback again. The worker must kill the wrapper first (`TimeoutEndsTheTask`).
- Killing the wrapper first and only then checking the command can leave the command running: if that `/proc` check fails, a cancel can drop the task's record. The worker must check every process before its first signal.

## Not in the model

A `/proc` scan that misses only some processes: the model reads all or nothing. The code treats one unreadable process of the group as a failed scan, for the time limit and for a cancel. `test_task_timeouts.py` and `test_task_cancellation.py` check that. A process that was proven to be the task's stays its own when it can no longer be read.

A worker crash together with a failed scan. No config has both. There, the end of the grace period would release a finished task whose callback still runs. The code is stricter than the model: it keeps such a task until its processes can be read or have ended. The Hypothesis test covers this.

Idempotency keys, resource handoff, host-wide keys, SIGTERM before the wrapper installs its handler, detached descendants, and FIFO order (true by construction).
