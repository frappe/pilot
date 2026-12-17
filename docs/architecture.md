# Architecture

Pilot is organized around a few domain objects. External surfaces should delegate to those objects instead of doing orchestration directly.

## Directory Map

```text
pilot/
  core/
    server/      host-level benches, SSH keys, monitoring
    bench/       bench config, inventory, runtime, production, audit
    site/        site apps, domains, backups, retention, rename, login
    app/         app repositories, dependencies, validation, revisions
    workspace/   app repositories developed on their own bench (`pilot dev`)
    database/    database abstraction and engine selection
    adapters/    integrations with external implementations
  managers/      process, environment, database, nginx, cron, WAF helpers
  commands/      command definitions
  internal/cli/  argparse, context, dispatch
  internal/tasks task execution internals
  tasks/         queued long-running operations

admin/backend/
  api/v1/        Flask route groups
  providers/     read models for the API: site/, database/, server/

admin/frontend/dashboard/  Vue Admin UI
admin/frontend/editor/     Vue code editor
admin/frontend/in-app-embed/  Cloud Settings UI: Desk IIFE and SDK ES runtime (served at /embed/cloud-settings/)
```

## Install Modes

`install.sh` installs one of two ways, distinguished at runtime by a repo-root
`VERSION` file (`pilot.is_dev_build`):

- **Released** (default): a prebuilt release tarball. It carries the compiled
  Admin UI in `admin/backend/static/dist/` and a `VERSION` file. The frontend
  source ships too, but released installs never build it or install its Node
  deps — they serve the bundled dist. A missing dist is a hard error.
- **Dev** (`--dev`): a `git clone` of `develop`, with no `VERSION` file. Node.js is
  required; the Admin UI is compiled from `admin/frontend/` and rebuilt when the
  source changes.

## Main Objects

`Server` is the host entry point. It resolves the fixed benches directory, returns benches with `Server().bench("name")`, and owns host-wide SSH keys and monitoring concerns.

`Bench` represents one bench path plus `bench.toml`. It owns apps, sites, runtime config, production setup, audit logging, and `bench.tasks`.

`Site` represents one site inside a bench. It owns site app installs, domains, backups, restore, retention, rename, public config, and login URLs.

`App` represents one app repository. It owns cloning, dependency install, validation, revision pins, and app metadata.

`App.install` puts an app from a repository in `.staging`, validates there, then moves it into `apps/` under its importable name. An app already sitting in `apps/` is moved into staging too, and moved back if it fails - nothing unvetted stays in the directory that `bench.apps()` scans to decide what to update, reinstall and constrain. A marketplace app is cloned straight into `apps/` and removed again if its compatibility check fails. A failed install is undone, so a half-installed app never reaches a site.

`App.validate` runs every check: install, `update` and `switch-branch` all use it, so an app that has moved revision is held to the same standard as a new one. Installing a marketplace app runs only `App.check_compatibility`, because the marketplace vets the app itself but not the bench it lands on. `pilot.core.app.validator` holds one class per check, each raising `AppValidationError` with the fix. See [App Dependencies](app-dependencies.md) for what apps must declare and how conflicts between them are resolved.

Checks read the app's source, never run it. Hooks validation resolves each dotted path to a name that exists on disk -
not to code that works: it cannot see a wrong signature, and stops at the first attribute, so `module.Class.method`
is checked only as far as `Class`.

Every app must ship `pyproject.toml` with a `[tool.bench.frappe-dependencies]` table pinning the frappe versions it
supports, and the declared ranges are compared against the versions actually installed.

`Workspace` represents an app repository outside the benches directory. It finds or creates the bench that links the repository into `apps/`, and owns `pilot dev` setup and start. See [App Development](development.md).

Database objects are created from `bench.db_type`. A bench uses one engine for its sites: `mariadb`, `postgres`, or `sqlite`.

## Control Flow

CLI dispatch builds a `CliContext`, resolves the bench when needed, and runs the matching command. Commands parse flags and call `Bench`, `Site`, `App`, or a task class.

Admin API handlers validate auth and request data, then call the same core objects as the CLI. Long work returns a task id instead of blocking the API.

Tasks are dataclass commands with a `run()` method. They are queued through `SomeTask.queue(bench, ...)` and executed by the task runner under `pilot/internal/tasks`.

## Where Code Belongs

- Host-level actions: `pilot/core/server`.
- Bench lifecycle, config, runtime, production: `pilot/core/bench`.
- Site lifecycle, domains, backups, retention: `pilot/core/site`.
- App repository and install concerns: `pilot/core/app`.
- Notification feed and the events that raise it: `pilot/core/notification`.
- External tools or services: `pilot/managers` or `pilot/core/adapters`.
- CLI parsing and help text: `pilot/commands`.
- API request and response shaping: `admin/backend/api/v1`.

If a command or API route starts doing subprocess, filesystem, nginx, database, or Frappe orchestration, move that behavior into the closest core object.

## State Layout

Bench data lives under the fixed top-level benches directory returned by `Server().benches_dir`.

Inside a bench:

```text
apps/       cloned apps
.staging/   apps being cloned and validated, before they enter apps/
sites/      Frappe sites and assets
env/        Python virtualenv
logs/       process and task logs
config/     generated Frappe, Redis, nginx, and process config
pids/       local process ids
bench.toml  declarative bench config
```

Shared database services use per-user state managed by database managers. The bench config records how the bench connects to the selected engine.

## Integration Points

Domain provider binaries are wrapped by `pilot/core/adapters/domain_provider.py`. They expose DNS/domain behavior without leaking provider-specific code into `Site`.

Nginx, systemd, supervisor, Redis, Python environments, and databases are implemented by managers. Core objects use managers to keep system integration code away from command and API layers.

Pilot sends no logs. Each call to Central writes one line to `system/logs/central-requests_<year>_<week>.jsonl`, and each app of a finished or failed update writes one line to `system/logs/updates_<year>_<week>.jsonl`. The telemetry thread of the monitor reads these records and sends the counts and the update lines to Datum. Beacon reads the alert rules, the `sites` service and the runbooks for these signals from `beacon/` in this repository. Change them in the same pull request as the signal that they read.
