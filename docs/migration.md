# Migrations

Pilot treats an update or site migration as a recoverable workflow. It does not treat it as one large background task that is forgotten when the task exits.

The main idea is simple:

- A **migration operation** remembers the whole workflow.
- A **task** performs one piece of work.
- The **state machine** decides which piece should run next.

This separation lets Pilot stop safely, show a useful failure later, and continue after a person chooses what to do.

## The Two Main Objects

### MigrationOperation

`MigrationOperation` is the durable source of truth. It records:

- whether this is an app update or a standalone site migration;
- the selected apps, repository URLs, original and updated commit SHAs, and whether each app needs a migrate;
- the sites, in migration order;
- each site's backup and migration status;
- the current workflow state;
- the failed site and failure diagnosis;
- task IDs, recovery decisions, and restore checkpoints;
- the site's original maintenance and scheduler settings.

The operation is saved after every important change. Its JSON file lives at:

```text
<bench>/migrations/<operation-id>.json
```

This file remains useful even if old task logs are removed.

### Tasks

Tasks are small workers. Each task performs one job and then stops:

| Task | Job |
| --- | --- |
| `MigrationBackupTask` | Create a recovery snapshot for one site |
| `UpdateTask` | Update apps, validate them, reinstall dependencies, and rebuild assets |
| `MigrateTask` | Migrate one site |
| `RetryUpdateTask` | Restart the workflow from the failed step |
| `RevertMigrationTask` | Re-arm a failed operation for restore and start the revert chain |
| `RevertAppsTask` | Roll back app revisions, reinstall dependencies, and rebuild assets |
| `RevertSiteTask` | Restore one site's database and clear its cache |
| `RestartServicesTask` | Restart services to finish a restore |
| `BypassPatchTask` | Mark one confirmed failing patch as completed |
| `DismissMigrationTask` | Close a failed operation without recovering it |

A task owns execution details such as output, cancellation, and success or failure. It does not own the overall migration state.

## Normal Workflow

An app update normally follows this path:

```text
preparing
    |
    v
backing_up  -- one task per site
    |
    v
updating    -- one app-update task
    |
    v
migrating   -- one task per site, in order
    |
    v
completed
```

A standalone site migration uses the same workflow but skips the app-update step. It runs in place: it takes no safeguard backup, so it cannot be reverted. A branch switch also uses this workflow, and it does take the safeguard backups.

Before the first task is queued, Pilot:

1. records each migrating site's maintenance and scheduler settings;
2. puts those sites into maintenance mode;
3. saves the operation;
4. queues the first task.

Putting the sites into maintenance mode first prevents writes while the bench is partly updated.

Maintenance mode also stops each site's scheduler, but jobs that are already queued or running continue. Before a site's backup, before the app update, and before a site's migrate, Pilot runs Frappe's `ready-for-migration` for the site until it reports no queued or running job, for up to 300 seconds. This is what Frappe Cloud does before it migrates a site. If the jobs do not finish in time, the operation goes to `needs_attention` before the step starts, so a retry runs the same step again. Pilot skips the wait while the workload is stopped, because then no worker runs jobs.

Frappe reads a site's config again only after 60 seconds. So before the first step, Pilot restarts web once, and web stops serving the sites at once. When Pilot turns maintenance mode off, it restarts web again, so the sites answer at once instead of up to 60 seconds later. Under systemd, the web socket stays open during restart and queues new requests. Supervisor and older lite-mode runners briefly refuse requests while web starts.

If either web restart fails, the task fails and the operation pauses for Retry. A failed restart cannot be treated as a completed maintenance change.

### Which Sites Are Migrated

An update backs up and migrates sites only when an app change needs a migrate. When the update is created, Pilot compares each app's installed commit with its target commit. An app needs a migrate when the diff changes any of these, the same rule Frappe Cloud uses:

- `<app>/patches.txt`
- `<app>/hooks.py`
- `<app>/fixtures/`
- `<app>/<module>/custom/`
- a doctype-style JSON file, `<app>/<module>/<type>/<name>/<name>.json`
- `frappe/geo/languages.json`

When Pilot cannot read the diff, it assumes a migrate is needed. When any selected app needs a migrate, every affected site is backed up and migrated. When none does, the update only updates the apps, rebuilds the assets, and restarts the services, and the update dialog hides the backup option. Each app records the result in `has_migrate_changes`. The rule is in `AppRepository.has_migrate_changes`.

## How the State Machine Works

The current state is an object from `pilot/core/bench/migration/state.py`. Each state owns two decisions:

1. Which state transitions are allowed?
2. Which task should run next?

For example:

- `backing_up` chooses the next site whose backup is still pending;
- `updating` chooses the app-update task if apps have not been updated;
- `migrating` chooses the next site whose migration is pending;
- `needs_attention` queues nothing and waits for a person.

An illegal transition fails immediately. Pilot will reject a jump such as:

```text
preparing -> completed
```

This keeps persisted operations from quietly entering an impossible state.

### Recovery States

When work fails, the normal chain pauses:

```text
backing_up / updating / migrating
                 |
                 v
          needs_attention
             /       \
            v         v
       retrying    reverting_apps -> reverting_sites -> restarting
            |         |                    |                 |
            |         v                    v                 v
            |    revert_failed  <----------+-----------------+
            |         |
            |         +----> reverting_apps / reverting_sites / restarting
            |                              |
            |                              v
            |                          reverted
            |
            +----> backing_up / updating / migrating
```

`reverting_apps`, `reverting_sites`, and `restarting` are a chain, one task
each, mirroring `backing_up`/`updating`/`migrating` in the forward flow. A
failure in any of them moves to `revert_failed`; resuming re-enters whichever
sub-phase has unfinished checkpointed work.

`needs_attention` and `revert_failed` can also move to `dismissed` (see Dismiss below). `backing_up` can move to `stopped` (see Stop below).

`completed`, `reverted`, `dismissed`, and `stopped` are terminal states. They no longer appear as the current unresolved migration.

## Per-Site Progress

The operation also tracks progress for each site.

Backup status:

```text
pending -> backing_up -> backed_up
                 \
                  -> failed
```

Migration status:

```text
pending -> running -> success
              \
               -> failed -> recovering -> recovered
```

This is why retry can skip sites that already succeeded and continue from the failed site.

## Passing Work to the Next Task

Each chain task asks the operation for the next step after its own work succeeds. The operation reads its current state and queues the selected task.

Migration tasks lock these resources:

```text
bench:update
site:<first-site>
site:<second-site>
```

These locks prevent another update, migration, backup, or restore from changing the same bench or sites at the same time.

When a chain task queues its successor, it explicitly hands its resources to that successor. The task store allows only that exact handoff. Other tasks still receive a resource-conflict error.

## Recovery Snapshots

`SiteMigrationBackup` creates a private recovery directory:

```text
<bench>/sites/<site>/.migrate/
```

MariaDB safeguards contain:

```text
previous_tables.json
site_config.json
<table-name>.sql.gz
```

SQLite and PostgreSQL safeguards instead contain a complete Frappe database backup:

```text
database.sql.gz
site_config.json
```

MariaDB migration dumps use gzip level 6, on the disk and in S3. Set `gzip_level` under `[migration_backup]` in `bench.toml` to change it: a higher level makes smaller dumps and a slower backup. Levels 1 through 9 are supported.

Pilot runs local MariaDB table dumps on half the available CPUs, with at least one and at most four concurrent dumps. For a database account that allows only one connection, set `workers = 1` in the same table. The setting accepts a positive integer and caps the number of concurrent dumps. S3 dumps always run one at a time. Whenever dumps run serially, the first failure stops the backup before Pilot starts another table.

When the bench has an S3 bucket and `[s3] upload_migration_backups` is on (the default), MariaDB table dumps do not go to the disk. Pilot ignores the setting when the bucket is not configured. Each dump streams gzip-compressed to `sites/<site>/migration_backups/<operation-id>/<table>.sql.gz` in the bucket. Only `previous_tables.json`, `site_config.json`, and `offsite.json` (bucket and key prefix) stay in `.migrate/`. The disk check before an update then counts only the sites that back up locally. A dump that fails part way deletes its object. Restore checks that every required object exists. Then it streams each dump from the bucket through gunzip into the database client, so restore also needs no disk space. A restore that stops part way is safe to run again, because each dump drops and recreates its table. Discard and a new snapshot delete the objects. SQLite and PostgreSQL backups stay local. To keep the dumps on the disk, turn the setting off in Settings > Bench, or set `upload_migration_backups = false` under `[s3]`.

Frappe creates these full backups with explicit paths inside `.migrate/`. Backup include/exclude settings are ignored so the safeguard always covers the whole database. Files remain excluded.

The snapshot service checks that the requesting operation is the only unresolved operation that owns the site. This prevents a later workflow from erasing an earlier workflow's recovery data.

Migration snapshots are separate from normal user backups. They are not shown in the Backups UI and are not managed by normal backup retention.

## Online Updates

`pilot online-update` (`pilot/core/bench/online_update.py`) is not a migration operation: the sites never enter maintenance. Table dumps like the ones above would not match each other while users write, so it takes a normal database backup of each site instead (`SiteBackups.take_before_update`). Frappe dumps the whole database in one transaction, so every InnoDB table is from the same moment. The backup covers tables that the site excludes from its other backups, and it does not include files.

All backups finish after the build and before `expand`, the first step that changes a database. When one fails, or the disk cannot hold them, the old release keeps serving and no database has changed. They stream to S3 when scheduled backups do; otherwise they stay on the disk. They are listed with the site's other backups, and retention keeps them for at least 7 days. They do not replace that day's scheduled backup.

Pilot tries the new release while nginx still sends users to the old one (`pilot/core/bench/release_check.py`). On every site the new code first runs a job that does nothing, outside the queue, so that a broken worker does not fail real jobs. Once the bench's processes run, a guest opens the start page, the login page and the pages users open most. Then nginx switches, and Pilot watches its access log for `--watch` seconds, 60 by default. The release is broken when at least 5 requests to an endpoint fail and they are at least half of its requests, or when at least 10 requests to a site fail and they are at least a tenth of all. A `5xx` other than `503` counts as a failure, and a page or endpoint that failed before the update does not count.

On a [sandboxed](sandbox.md) bench the web process and the workers start with the sandbox paths that the apps of the new release declare, and a release that goes back gets its own paths again.

A broken release goes back: the standby, which still runs, serves again within seconds, and then the old code returns to the bench. What users wrote meanwhile stays in the database, but the old release does not see what the new one saved in a new place, such as a moved setting. A job that only the new release has fails on the old workers. Once the watch ends, the standby goes and there is no quick way back.

A failure before the standby goes needs no restore: `expand` only adds to the database. After that, prefer a fix. Restoring closes the site and drops everything written since the backup, then migrates the restored database to the code the bench runs.

The update saves its progress in `online-update.json` in the bench folder (`pilot/core/bench/online_update_record.py`). While it holds the bench, Pilot refuses every task, migration, settings change and service action, and every command that is not read-only. The Admin API answers `409 task_conflict`. The update itself refuses to start while a task is queued or running.

The Admin API runs the same update as a task: `POST /online-updates`, with the optional `watch` and `force`. Its checks run in the task, so a refused update is a failed task that changed nothing. `GET /online-updates/current` shows how far the update is. Nobody can cancel the task once it runs. It may be stopped at its 24-hour limit; the standby then serves until a recovery.

It also refuses to start when the server has no room to run the bench twice while it builds (`pilot/core/bench/update_room.py`). Nothing has changed by then.

- **Disk:** the apps without `.git` and `node_modules`, 1 GB for the build, the backups that stay on the disk, and the usual 500 MB kept free.
- **Memory:** what the web process and the workers hold now, plus 3 GB for the build, or `memory_limit_mb` in `[build]` when set. Free swap counts, and so does the swap file that Pilot adds during a build.
- **Load:** a five-minute load of at most 2 per CPU.

`--force` skips the memory and load checks, for an urgent release. The disk check always runs. A recovery checks none of them, as it has to run.

A crash or a reboot leaves the standby serving. systemd starts it again at boot, and a condition on the units it replaces keeps those from starting on half-updated code. In classic mode realtime can fail after a reboot until the recovery, because it checks sessions with the bench's own web process. The bench's [Pilot daemon](production.md#the-pilot-daemon) checks every 30 seconds for an update that holds the bench while no process works on it, and queues a recovery (`pilot/core/bench/online_update_recovery.py`). This covers updates from the command line too. When the recovery fails, Pilot tries again after 10 minutes and once more 30 minutes later. Then it stops and raises an `online_update_stuck` event. To recover at once, or on a bench without a daemon, run `pilot -b NAME online-update --recover`, or `POST /online-updates/actions/recover`, the only task that an unfinished update lets in. A recovery first stops the commands that the interrupted update left running.

- Before the switch it puts back the code, the environment and the assets of every app, then serves from the bench.
- From the switch on it goes on with the update, and checks and watches the new release first when the standby is still there.

When the last step fails on a site, the other sites still get theirs, and Pilot raises an `online_update_incomplete` event. The new release serves and the bench is free again. Try `--recover` first. When the release itself has to be fixed, any later update also runs the missing step, but its patches copy a moved setting again, over an edit made since the switch.

## What Happens on Failure

### Backup failure

Before an operation with safeguards starts, Pilot adds up every site's predicted database backup size (see [Scheduled Backups](configuration.md#scheduled-backups)) and refuses the operation when the bench disk cannot hold them and still keep 500 MB free for the system. No site enters maintenance mode, and the Admin API answers `507 insufficient_disk_space`.

Pilot stops before updating code, records the failed site, and restores every site's original maintenance and scheduler settings. Retry takes fresh backups of every site because the sites can receive new writes while the operation is paused. A branch switch is the exception: it changes the app code before its backups, so its sites stay in maintenance mode until a retry migrates them or the user dismisses the operation.

### Update or migration failure

Pilot moves the operation to `needs_attention`. Sites remain protected while the user investigates or chooses a recovery action.

Update, migrate, and recovery tasks cannot be cancelled once they run; only a queued one can. A backup, update or migrate task that is cancelled, or whose process dies, has the same result: its failure callback moves the operation to `needs_attention` with the diagnosis "The task stopped before it finished", so the user can retry, restore, or dismiss it. A stopped backup also restores the sites' maintenance settings. The callback does nothing when the task had already queued the next task.

Every app is checked out to its target revision first, then validated as a group, before anything is installed or built.
A failure there means no app has been reinstalled yet, so `RevertAppsTask` only has commits to check back out. See
[App Dependencies](app-dependencies.md) for which checks an update runs.

For migration failures, Pilot stores useful details when available:

- the failed phase and site;
- the latest executing patch;
- the failure message and captured output;
- the affected database column or table;
- the cumulative set of touched tables.

For MariaDB, if touched-table metadata is missing or unreadable, Pilot marks it as untrusted. Restore then uses every table in the snapshot instead of risking an incomplete selective restore. SQLite and PostgreSQL always restore the complete database backup.

## Adding a Diagnostic

`pilot/core/bench/migration/diagnosis.py` turns a failed `MigrateTask` output into a
structured `diagnosis` dict (`failure_kind`, `patch`, `column`, `resolver_id`, ...).
To recognize a new failure:

1. Add a `(failure_kind, substrings)` entry to `_SIGNATURES`, ordered most-specific
   first — `_classify` returns the first match.
2. If the diagnosis needs a new field (e.g. a table name), extend `diagnose()` and
   add a small `_extract` helper the same way `_column` works.

`resolver_id` is reserved for a future suggestion lookup: once populated, it will key
into a table of human-readable remediation text per `failure_kind`, shown next to
`diagnosis.message` in `UpdateDetail.vue`. It is not read anywhere yet, so setting
it today has no visible effect — leave it `None` until that lookup exists.

## Recovery Actions

### Retry

Retry changes `needs_attention` to `retrying` and returns to the failed phase. It resets every backup to pending after a backup-phase failure; otherwise it resets only the failed unit.

Successful sites are not migrated again. If the retry succeeds, Pilot continues with the remaining pending sites.

### Skip This Patch

This action is available only when Pilot identified a failing patch.

The API and operation both verify that the requested patch exactly matches the current diagnosis. Pilot then runs Frappe's `bypass-patch` command and records the decision.

`bypass_patch` re-arms the chain before returning: the failed site goes back to pending and the operation returns to `migrating`, so `BypassPatchTask` queues the next step itself. The migration resumes on its own — the user does not choose Retry afterwards.

The normal update form never enables broad `--skip-failing` behavior.

### Restore

The Admin API calls this action **Restore**. Internally, the current task and state names use **revert**. Restore runs as its own task chain, one task per unit of work, the same way the forward update/migrate flow does:

1. `RevertMigrationTask` checks that every migrated site has a backup, then arms the chain.
2. `RevertAppsTask` returns selected apps to their captured commits, reinstalls dependencies, and rebuilds assets.
3. `RevertSiteTask` runs once per migrated site: selectively restores MariaDB tables (or restores the whole SQLite/PostgreSQL database) and removes tables created by the migration, then clears that site's cache.
4. `RestartServicesTask` restores maintenance and scheduler settings, restarts services, and marks the operation `reverted`.

Each step is checkpointed in `revert_checkpoints` (`apps`, `site:<name>` per site, `restarted`). A failure moves the operation to `revert_failed`; a later Restore resumes from whichever checkpoint is still unset instead of repeating finished work.

Before importing MariaDB tables, Restore checks that the saved table inventory is valid and every required table dump exists. A missing inventory or dump stops Restore before database changes. Repair the recovery files, then use Restore again.

Restore skips an app that was removed from the bench after the update and a site that was dropped after the failure. Neither has anything left to restore.

Restore is offered (`can_restore`) when the operation changed something and every site that the migrate reached has a backup. A site still waiting to migrate needs no backup. So when a backup fails after a branch switch, Restore returns the app to its old branch, skips the database restores, and restarts the services. An operation that changed nothing, such as an update whose backup failed before the code changed, offers only Retry and Dismiss.

### Dismiss

Dismiss closes an operation in `needs_attention` or `revert_failed` that nobody will recover, for example after the user fixed the bench by hand. `DismissMigrationTask` restarts every process on the app code now on disk, as Complete and Restore do, restores each site's maintenance and scheduler settings, deletes the recovery snapshots, records the decision, and moves the operation to `dismissed`. The record stays as history, and new updates are no longer blocked. Dismiss does not change app code or site data. When the restart fails, the operation stays open so the user can dismiss again.

### Stop

Stop ends a migration while it takes backups, before it changes any code or site. It is refused in any other state, and for a site migration whose app code a branch switch already changed (`can_stop` is false). Stop writes a `<operation-id>.stop` marker next to the operation record and cancels the running backup task. The backup task's cancel callback, or the chain when it next calls `enqueue_next`, then restores each site's maintenance settings, deletes the backups taken so far, and moves the operation to `stopped`. If the chain already started the update, stop withdraws the marker and returns `409`.

## Admin API and UI

The main endpoints are:

```text
POST /updates
POST /sites/<site>/actions/migrate

GET  /migrations
GET  /migrations/current
GET  /migrations/<operation-id>

POST /migrations/<operation-id>/actions/retry
POST /migrations/<operation-id>/actions/restore
POST /migrations/<operation-id>/actions/bypass-patch
POST /migrations/<operation-id>/actions/dismiss
POST /migrations/<operation-id>/actions/stop
```

Starting an update or standalone migration returns both an operation identity and a task ID. The Admin UI navigates to the migration detail page because the operation—not the first task—is the long-lived workflow.

The global migration status button shows unresolved failures before active work, and active work before ordinary update availability.

The list page filters by status through five tabs — All, Running, Attention, Completed, Closed — held in the `status` query parameter (`all`, `active`, `attention`, `completed`, `closed`) so a filtered view survives a reload. Running covers every in-flight state, Attention covers `needs_attention` and `revert_failed`, and Closed covers `reverted`, `dismissed` and `stopped`. The `status` API parameter cannot express these groups because it matches one state exactly, so the list filters client-side over the page it already fetched. The groups are `FILTER_STATES` in `utils/updateFormat.ts`.

The detail page groups the chain into a Server section and a Sites section, split on whether a `task_logs` entry names a site: bench-level tasks (`update`, `revert-apps`, `restart-services`) on one side, per-site ones under their site row on the other. Every entry carries the task's own `status`, which is how the UI marks the attempt that failed; it is `null` only when the task is no longer readable. The Target Apps card shows the original and updated commit and offers a GitHub comparison link when the app uses a GitHub repository.

## Code Map

```text
pilot/core/bench/migration/
  operation.py    workflow behavior and durable operation data
  recovery.py     stop, retry, skip patch, restore, and dismiss actions
  state.py        states, allowed transitions, and next-step selection
  store.py        atomic JSON persistence and operation lookup
  diagnosis.py    migration-output classification

pilot/core/site/backups/migration.py
  private per-table snapshot and restore service

pilot/tasks/
  migration_backup.py
  update.py
  migrate.py
  retry_update.py
  revert_migration.py
  revert_apps.py
  revert_site.py
  restart_services.py
  bypass_patch.py

admin/backend/api/v1/migrations.py
  migration history, detail, and recovery endpoints

admin/frontend/dashboard/src/pages/updates/
  update history (Updates.vue) and detail (UpdateDetail.vue) pages

admin/frontend/dashboard/src/components/updates/UpdateFlow.vue
  the stage and per-site progress view on the detail page
```

When debugging, start with the operation JSON and its current state. Then follow the latest task ID for execution output.
