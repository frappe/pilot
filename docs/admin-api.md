# Admin API

The Admin API is a Quart JSON API over the same core objects used by the CLI. Handlers should validate input, enforce auth, and delegate work.

## Layout

```text
admin/backend/api/v1/
  benches/   bench creation, readiness, support data
  setup/     first-run and database setup
  settings/  bench config read/write/apply
  sites/     site apps, backups, domains, login, config, storage
  site_templates.py  saved app selections for new sites
  apps.py    bench app inventory and actions
  tasks.py   task list, logs, events, control
  logs.py    log access
  notifications.py  bench notification feed and read state
  processes.py
  stats.py
  updates.py
  ssh_keys.py
  databases.py
  git.py
```

Backend provider integrations live under `admin/backend/providers`.

## Handler Rules

- Resolve `Bench`, `Site`, `Server`, or `App` early.
- Put business behavior on core objects or task classes.
- Return task ids for long work.
- Keep route helpers public when another route imports them.
- Do not import private functions across route modules.

## Auth

Admin auth code lives under the admin backend, not in route files. Routes should depend on the shared auth helpers and avoid hand-parsing credentials.

Supported auth modes include local Admin sessions and trusted remote JWKS tokens when configured in `[admin]`.

When Pilot is open only on the [VPN](vpn.md#close-pilot), every route except `GET /health` answers `403` with the code `vpn_required` outside the VPN, unless the bearer token is from Central.

Only these routes answer without a session: `GET /health`, `GET /bootstrap`, and the three `/auth/session` methods. `GET /bootstrap` returns just `mode`, `enabled`, and `name` until the caller has one. Add `@allow_unauthenticated` only with the same kind of reason.

A `?sid=<token>` link is exchanged for a session cookie by `POST /auth/session`. Setup links (`Session.issue_setup_link_token`) live one hour and mint a 3-hour session; a password login mints the full 24 hours. Each link and each login token works once, and it works only for `POST /auth/session`, not as a bearer token.

While 2FA is on, these requests also need `otp`, a code from a device or a recovery code: a password change, a new enrollment, the removal of a confirmed device, and new recovery codes. A wrong or missing code answers 422 `invalid_otp`.

A login token from Central can have a `user` claim, `{"email": "...", "full_name": "..."}`, that names who signed in. Pilot copies it into the session, also when 2FA setup or `POST /auth/sessions/revoke/all` replaces that session. The audit log records the email as `actor`. The claim grants nothing. `actor` is empty for a token without the claim, such as a password login.

The routes under `/vpn` and `/sites/<name>/vpn-access` accept no site token, because code of the site can read that token.

## Response Shape

Prefer small response models that match UI needs. Include stable ids, names, status, and task ids. Avoid returning raw config objects when only a few fields are needed.

Task-starting endpoints should return:

```json
{
  "task_id": "task-id",
  "created": true
}
```

`created` is useful for idempotent submissions.

### Git Branches

`GET /git/branches?repo=...` runs local `git ls-remote --heads`, so Git must be available on the Pilot host. It returns all remote branch names and puts the remote default first.

### Git Connection Through Central

On a Central-managed host, `GET /git/connection` also returns `central`: whether Central offers its GitHub App, and the granted repositories of each account. The host stores no GitHub token. It asks Central for a read-only token per repository and caches it in memory until about 10 minutes before expiry.

- `POST /git/connection-attempts` with `{"return_url": ...}` returns the Central `url` where a user picks repositories. Central then sends the browser back to `return_url`.
- A Central grant replaces a stored personal access token. `PUT /git/connection` answers 409 `github_app_connected` while the grant is active.
- `DELETE /git/connection` removes the grant on Central, then the local record.

### Site Apps

`GET /sites/<name>/apps` returns the apps in use on the site, disabled ones excluded, plus `can_disable` for whether this bench's Frappe supports disabling at all. Each app has `is_marketplace` when its repository is the one the registry lists; the registry's links and metadata apply only then, so a fork keeps its own. An app the site lists but the bench does not have, for example after a restore from another bench, has `missing: true`. Uninstalling such an app removes it from the site's installed apps only.

Two app operations answer inline instead of returning a task id, because both are flag flips on data that never left the site:

- `DELETE /sites/<name>/apps/<app>?mode=disable` returns `{"app": ..., "disabled": true}`. Without the parameter the route queues an uninstall. When no site uses the app any more, the uninstall also removes it from the bench; `remove_from_bench=false` keeps it there. The dashboard sends `remove_from_bench=false`.
- `POST /sites/<name>/apps` for an app the site only has disabled returns `{"app": ..., "enabled": true}`. It falls through to the install queue when a required app has to be installed first.

### Site Detail And Login

Every `/sites/<name>/...` route accepts the site's directory name or any hostname the site currently answers to, including custom domains and an old hostname kept through a rename. Pilot resolves the hostname to the directory name after the request is authenticated and before checking its site scope.

`GET /sites/<name>` includes `url` and `tls`. The route policy supplies the public scheme for both values.

`GET /sites` and `GET /sites/<name>` include `primary_domain`: the host of the site's `host_name` when it is one of the site's domains, otherwise the directory name.

`GET /site-templates` returns `{"templates": [{"name", "apps"}]}`, the app selections saved in the bench's `config/site-templates.json`. `PUT /site-templates/<name>` takes `{"apps": [...]}` and adds the template, or replaces the one with the same name ignoring case; an invalid name or app list returns 422 `invalid_site_template`. `DELETE /site-templates/<name>` removes it. `POST /sites` takes no template: the dashboard sends the apps the user ended up with. These routes need a bench session.

`DELETE /sites/<name>` queues `drop-site`. Frappe takes a full backup before the drop; pass `?no_backup=1` to skip it on large sites you do not need to keep.

`GET /sites/<name>/domains` returns one row for each hostname. Each row has `domain`, `is_site`, `is_primary`, `public_scheme`, and `tls`. For a hostname that this host serves directly, `tls` is true only when the certificate covers it. The response also has `certificate_email_required`: true when the site uses TLS, the bench is in production, and no Let's Encrypt email is set. It also has `certificate_pending`: true while a `setup-letsencrypt` task for the bench is queued or running. The Admin shows "Certificate pending" on rows without TLS and reads the list again until it is false.

`POST /sites/<name>/domains` takes `{"domain": "..."}` and optional `email` and `primary` fields. Set `primary` to `true` to attach the domain and make it primary without moving the site directory. Repeating that request reuses the attached domain and queues configuration again. The email is saved as the Let's Encrypt account email before certificates are issued; an invalid one returns `422` with `{"needs_email": true}`. Without any email, the domain is attached and served over HTTP until an email is set.

`POST /sites/<name>/login` returns `{"url": ...}` plus an optional `hint` when the URL's host does not resolve on the server - the UI surfaces it so the user knows to add a hosts entry or use a `*.localhost` name.

The login signs in the user the token names. A token whose `sub` is an email signs that user in, and its optional `name` claim is the user's full name. A user the site does not have yet is created as a System Manager, the way Frappe's setup wizard creates the first user. Any other `sub`, such as `admin`, signs in as Administrator.

### Site To Central

A site calls Central through `GET` or `POST /sites/<name>/central/<method>`. Pilot forwards the call with this host's Pilot credential, so Central knows the server and its team. Pilot removes the reserved `cmd` field from the request body so it cannot override the method in the URL. Pilot sends the `<name>` that it authorized in the `X-Pilot-Site` header, because all sites of a server share one Pilot credential. A site cannot set this header itself. Pilot also sends `X-Pilot-Site-Key`, a SHA-256 hash of the site's database name. A rename keeps the key, and a copy of the site gets a new one, so Central can tell a renamed site from a copy. Pilot forwards only these methods and refuses others with `403`:

| Method | Use |
|---|---|
| `central.api.pilot.heartbeat` | Check that the site reaches Central |
| `central.api.pilot.get_team_identity_token` | Get a 5-minute token that proves the team to an outside service. Send `{"audience": "<service URL>"}`; the answer is `{"token": "..."}`. |
| `central.billing.api.billing_api.*` | Billing calls from the site's Cloud Settings |
| `central.api.email_oauth.get_active_providers` | List the providers a mailbox can connect with through Frappe Cloud right now. `POST` with no body; the answer is a list of provider keys, such as `["microsoft"]`. |
| `central.api.email_oauth.start` | Start connecting a mailbox through Frappe Cloud's OAuth app. `POST` `{"provider", "state", "code_challenge", "return_url"}`; the answer is `{"authorize_url", "client_id", "scopes"}`. |
| `central.api.email_oauth.relay_token` | Exchange a mailbox's sign-in code or refresh token at the provider with Frappe Cloud's app secret. `POST` `{"provider", "grant_type", ...}`; the answer is the provider's token response. |
| `central.api.oauth.get_active_providers` | List the providers an account can connect with through Frappe Cloud right now. `POST` with no body. |
| `central.api.oauth.start` | Start connecting an account, such as a QuickBooks company. `POST` `{"provider", "state", "code_challenge", "return_url"}`; the answer is `{"authorize_url", "client_id", "scopes"}`. |
| `central.api.oauth.relay_token` | Exchange a sign-in code or refresh token at the provider with Frappe Cloud's app secret. `POST` `{"provider", "grant_type", ...}`. For an account with webhooks, a sign-in also returns `account_id` and `webhook_secret`, and a refresh must send both. |
| `central.api.oauth.relay_revoke` | Revoke a grant at the provider with Frappe Cloud's app secret. `POST` `{"provider", "token"}`. |
| `central.api.oauth.disconnect` | Stop sending the site the webhooks of a connected account. `POST` `{"provider", "account_id"}`. Central accepts it only from the site that the webhooks go to. |

The provider sends the browser to the `callback` method in Central directly, not through Pilot, and Central sends it back to the site's `return_url`.

Pilot waits 10 seconds for Central's answer, and 28 seconds for a `central.api.oauth.*` method, because Central calls the provider during a sign-in. The site waits 30 seconds for Pilot.

### Renaming And Domains

`POST /sites/<name>/actions/rename` takes `{"new_name": "...", "keep_old_hostname": true}` and queues `rename-site`. The new name is validated the same way a new site's is, and both names are claimed as task resources so nothing can create or drop either while the site is moving between them. `keep_old_hostname` defaults to true and keeps the old hostname on the site, so open tabs and existing links keep working; pass false to release a pooled name a fleet reuses. `make_primary` defaults to false. Pass true to make the new name the site's `host_name`, so the links the site builds use it and its other domains redirect to it. The Central VM hostname of the site (`site-*`) also redirects to it, except `/api/method/ping`, which Central probes for readiness. A rename also replaces the site's `pilot_auth_token` with one scoped to the new name. See [Renaming without downtime](commands.md#renaming-without-downtime).

`PATCH /settings` takes `{"letsencrypt": {"email": "ops@example.com"}}` to set the Let's Encrypt account email in `bench.toml`. An invalid address gets a 422 `invalid_settings`. It does not issue certificates.

`PATCH /settings` takes `{"gunicorn": {"workers": 4, "threads": 8, "timeout": 120}}` to set the web workers, and `{"workers": [{"queues": ["default"], "count": 2, "timeout": null}]}` to replace the background worker groups. A `null` or blank `gunicorn.workers` means one per CPU, and `GET /settings` reports that count as `gunicorn.default_workers`. Either change regenerates the process configs and restarts a running workload.

`GET /settings/common-site-config` returns `sites/common_site_config.json` without the keys Pilot writes itself (Redis and port settings, `workers`, `maintenance_mode`, mail and S3 settings, `default_site`, `dns_multitenant`); `GET /settings/common-site-config/managed-keys` lists them. Secret-like keys, such as `encryption_key`, are write-only here and in site configuration: they read back as `********`, and a patch can set or remove them. `PATCH` merges a JSON object into the file; a `null` value removes a key. A patch that names a managed or protected key, or sends `********` as a value, gets a 422 `protected_configuration`, and a damaged file gets a 422 `malformed_common_site_config` and is not rewritten. It needs a bench session.

`POST /settings/admin-domain` takes `{"domain": "...", "tls": true|false}` (`tls` optional) and queues `change-admin-domain`, which registers the route with the domain provider, writes `bench.toml`, reissues the certificate when TLS is on, and republishes nginx. The previous hostname is released only once the switch has committed.

Both operations re-point any matching `central.hostname_aliases` entry, so a VM hostname keeps reaching the thing it named. Every route that claims a hostname - creating a site, renaming one, moving the admin - also takes the task resource `host:<hostname>`, so two of them cannot run at once for the same name. That key is host-wide - benches share one nginx and one `/etc/letsencrypt` - so it conflicts with active tasks on every bench of the host, not only its own.

### Site Code Editor

The code editor routes serve two scopes. `/editor/*?app=<name>` opens an app folder. `/sites/<name>/editor/*` opens the site's own `sites/<name>/` folder, but never shows or changes `site_config.json`, `backups`, `private/backups`, `private/files`, `public/files`, `logs` or `locks` (`EditorScope.site_excluded`), and has no git: the editor hides source control and blame there. Both take `?base=<folder>` to open a folder below their root. `admin.backend.core.editor.scope.EditorScope` owns each scope's root, base, excluded paths and saved state. `enable_code_editor` turns both on or off. The pages are `/editor/<app>` and `/editor/site/<name>`.

To embed the site editor, load `/_pilot/editor/site/<name>?base=<folder>` in an iframe on that site. The site's nginx serves the editor, the dashboard sign-in page (`/_pilot/login`) and only the `bootstrap`, `health`, `auth/session` and `/sites/<name>/editor/` API routes under `/_pilot`, and sends them to the Admin on loopback with `X-Forwarded-Prefix: /_pilot`. Without a session, the editor opens the sign-in page, which returns to the editor. Both pages follow the host page's theme: `data-theme="dark"` (Desk) or the `dark` class (frappe-ui apps). A sign-in there uses the Admin password and 2FA, but scripts on the site's pages share its origin, so the session is scoped `site_editor` to the site that answers to the host, opens only that site's editor, and lasts at most 3 hours. Its cookie is `pilot_sid` with `Path=/_pilot/`, so it never replaces the site's own `sid`. nginx sends Pilot only that cookie, as `sid`.

### Site Storage

`GET /sites/storage` returns every site's `private_bytes`, `public_bytes`, `database_bytes`, and `total_bytes`, plus the `collected_at` of the reading. `database_bytes` is what the schema holds on disk, allocated-but-freed pages included, since nothing else can use that space until the tables are rebuilt.

Measuring means a `du` per site directory and one schema-size query, so the route serves `logs/site-storage.json` instead - written by the `pilot-storage` systemd timer every six hours (`pilot.core.site.storage`). Reading never measures, however old the report is; the route falls back to measuring only when there is no report at all, which is the first read on a bench whose timer has not run yet.

`POST /sites/<name>/actions/refresh-storage` queues `refresh-storage-usage` to measure again on demand. One report covers every site on the bench, so the task re-measures all of them and concurrent requests fold into one run.

### Bench Storage

`GET /storage` returns the root disk, the database breakdown and the bench folder breakdown. The database part comes from a few queries on each request; the size of the database data directory comes from the bench report, so no request walks the disk. The bench part is `logs/bench-storage.json` (`pilot.core.bench.storage`), or `null` before the first measure. `bench_task` is the `refresh-bench-storage` task that measures it now, with its status, if any.

`GET /storage?refresh_if_stale=1` also queues that task when the report is missing or older than 10 minutes and no measure runs. The page sends it on every load and polls every 2 seconds while `bench_task` is set, so a measure that fails or never starts is queued again after it ends. `POST /storage/actions/refresh` queues the task on demand, or returns the task that already runs.

The task scans the bench folder once with `DiskScan` (`pilot/internal/disk_scan.py`). It splits the folder into about 256 parts, runs `du -k` on 4 parts at a time, and keeps only the sizes the page shows. It never follows symlinks, and a folder it cannot read counts as empty. The bench total equals `du -sk` of the bench folder. Anything that no labeled part counts is listed under `others`. Four workers suit an IOPS-capped disk such as gp3; more workers only queue at the disk and take IOPS from the database.

### Backups And Restore

Pilot writes backup runs to `sites/<site>/backups`. Frappe prunes `private/backups` on every backup and every hour, so Pilot keeps its runs out of that directory and its retention policy is the only pruner. `POST /sites/<name>/backups` returns `409` while another task owns the site, such as a restore, rename or drop.

`POST /sites/<name>/actions/restore` queues `restore-site`. The body has `parts`, a list of `database`, `public`, `private`, and `config`, an optional `skip_failing_patches` boolean, and one source:

| Source | Body | Notes |
|---|---|---|
| A run of a site on this bench | `source_site`, `backup_timestamp` | A run that only exists offsite is downloaded first. Omit `source_site` to use the target's own run. |
| A fresh backup of a site on this bench | `source_site` | The source site is backed up first. |
| The latest backup of a remote Frappe site | `remote_site`, `password`, `backup_timestamp` | Get `backup_timestamp` from `remote-backups`. The restore stops if the remote has a newer backup by then. To restore a newer state, take a backup on the remote site first. |
| An offsite backup of a Frappe Cloud v1 site | `frappe_cloud_backup` | Connect to Frappe Cloud first. The download links are kept out of the task record. |

A remote source needs a bench session and an `https://` site. The Administrator password is checked before the task is queued and is kept out of the task record.

`POST /sites/<name>/actions/remote-backups` takes `remote_site` and `password` and returns the remote's latest backup as `{"backups": [{"timestamp", "created_at", "parts"}]}`. Frappe exposes only its latest backup, so the list has one entry, or none when the remote has no backup from the last 30 days.

`POST /sites/<name>/actions/restore-upload` takes the same `parts` and `skip_failing_patches` (`"true"`) as multipart form fields, plus the files `database`, `public`, `private`, and `config` (the site config backup). This route accepts bodies of at least 1024 MB, or `client_max_body_size` when that is larger.

A restore puts the site in maintenance mode, restores only the chosen parts, and migrates it. It restores the files before the database. From a remote site or Frappe Cloud, the file archives and a MariaDB database stream into the site as they download, so they need no copy on disk. The site stays in maintenance mode for the download time. `skip_failing_patches` passes `--skip-failing` to the migration. It takes no backup of the site first. A database from another site brings that site's encryption key. The `config` part merges the source site config into this site, except the keys that belong to this site: `db_*`, `redis_*`, `pilot_*`, `atlas_*`, `rds_db`, `maintenance_mode`, `pause_scheduler`, `email_sender_name`, and the keys a site-scoped config change cannot set either, such as `host_name`, `domains`, `route`, `ssl`, `cert_name`, `backup_retention`, `installed_apps`, `cloud_server_url`, and `cloud_settings_embed_url`. A config restored without its database keeps this site's `encryption_key`, so the passwords in this site's database stay readable. If a step fails, the site stays in maintenance mode. Restoring from another site needs a bench session; a site token can only restore its own backups.

#### Server access lock

On a server that Central locks, such as an open free trial, a site token cannot change the site configuration (`PATCH /sites/<name>/configuration`), take a backup (`POST /sites/<name>/backups`), download a backup file, or get the download links of an offsite backup. A backup restores on another site, so a trial cannot take its data out. Pilot asks Central (`central.api.pilot.get_server_access`) on each such request. A locked server answers 403 `upgrade_required`. When Central does not answer, or a server that Central manages cannot read its credential, Pilot answers 503 `central_unavailable`. A bench session and a server without Central are never locked.

#### Chunked uploads

The dashboard sends large backup files in chunks of up to 256 MB, because one request cannot carry them. The routes take a bench session, or a site token for its own site.

| Route | Purpose |
|---|---|
| `POST /sites/<name>/uploads` | Takes `{"files": {part: {"filename", "size"}}}`. Returns `upload_id` and `chunk_size`. Refuses files larger than the free disk space. |
| `PUT /sites/<name>/uploads/<upload_id>/files/<part>?offset=N` | The raw chunk bytes. `offset` must be the bytes received so far; a chunk sent again rewrites from its offset. A gap returns 409. Returns `received`. |
| `GET /sites/<name>/uploads/<upload_id>` | The `size` and `received` bytes of each file, to resume after an error. |
| `DELETE /sites/<name>/uploads/<upload_id>` | Cancels the upload and removes its files. |

`POST /sites/<name>/actions/restore` with `upload_id` restores the uploaded files once each one is complete. The restore then owns the files and removes them when it ends. Each new upload removes the uploads that got no chunk for 3 hours. On the admin nginx vhost, only the chunk route and `restore-upload` accept bodies of at least 1024 MB. The chunk route streams to the admin without request buffering and without the WAF, because the WAF cannot inspect raw backup bytes.

#### Frappe Cloud v1

A site on Frappe Cloud v1 is restored after its team approves the access. All routes need a bench session. Frappe Cloud is `[frappe_cloud] url` in `common_config.toml`.

| Route | Purpose |
|---|---|
| `POST /sites/<name>/integrations/frappe-cloud` | Takes `remote_site`, any domain of the site. Returns `status`, `remote_site`, `approval_url`, and an 8-character `code`. |
| `GET /sites/<name>/integrations/frappe-cloud` | The status of the request: `Pending`, `Approved`, `Rejected`, `Revoked`, or `Expired`. |
| `DELETE /sites/<name>/integrations/frappe-cloud` | Revokes the request and deletes the token. |
| `GET /sites/<name>/integrations/frappe-cloud/backups?start=0` | Five offsite backups from `start`, newest first, and `running_backup`. |
| `POST /sites/<name>/integrations/frappe-cloud/backups` | Takes an offsite backup with files. Returns its `name`. |
| `GET /sites/<name>/integrations/frappe-cloud/backups/<backup>` | The backup `status` and the `job_url` of its job on Frappe Cloud. |

A user of the team opens `approval_url` and enters the code within 10 minutes. Five wrong codes reject the request. The approval gives access for 12 hours. Pilot keeps the token in `config/frappe_cloud/<site>.json` with mode 0600. The restore task revokes the token before it downloads the files. The download links stay valid for 24 hours.

### Site Actions

`POST /sites/<name>/actions/build-assets` queues `build` for the apps the site runs. Assets are shared by every site on the bench that has those apps, so the task also takes the `bench:update` lock and waits for an update or another build.

### App Branches

`POST /apps/<name>/actions/switch-branch` takes `{"branch": "..."}` and queues `switch-branch`. The task validates, reinstalls, and builds the app on the new branch, and returns to the old branch if a step fails. It then backs up and migrates every site that has the app, through one migration operation that takes over the task's locks. If a migration fails, restoring that operation returns the app to its previous branch and restores the site databases.

### Database Performance Report

`GET /database/performance-report` returns the read-only findings behind the analyzer's Query Analysis and Index Analysis panels: `time_consuming_queries`, `full_table_scan_queries`, `unused_indexes`, `redundant_indexes`, and the `performance_schema_enabled` flag.

The first three sections come from MariaDB's Performance Schema, so they are empty and the flag is `false` whenever `performance_schema` is off - the instrumentation is a startup setting, and MariaDB collects nothing until the server restarts with it on. `redundant_indexes` reads `information_schema.STATISTICS` instead and stays populated either way. The UI keys off the flag to explain the empty panels rather than reporting them as an error.

`?site=<name>` narrows every section to that site's schema; without it the report covers every user schema on the server, system schemas excluded. Only MariaDB implements it - other engines raise, and the route answers 422.

### Live Metrics

`GET /metrics` returns the host's current CPU, load, memory, and root disk readings from `psutil`, plus network and disk I/O rates measured as the delta since the previous call. The Analytics live view polls it every 10 seconds for its top bar and live charts, so it must stay cheap: no `du`, no database queries, nothing that can fail on file permissions. Directory and database sizes belong to `GET /storage` and `GET /sites/storage`.

The live view loads `/metrics` and `/monitor/history` independently. If `/metrics` fails, the top bar shows the error and the application charts still refresh from `/monitor/history`.

### Setup

Every `/setup/*` route needs a session, like the rest of the API. The Admin password is set when the bench is created (`pilot new`), so there is no unauthenticated window: a browser reaches the wizard through the `?sid=` link that `pilot start` prints, or by signing in with that password. `POST /benches` returns a `setup_link` token for the same purpose.

`PUT /setup/configuration` accepts only the fields the wizard owns: `app_repo`, `app_branch`, `db_type`, `db_mode`, and the `mariadb_*`/`postgres_*` connection fields. Any other key gets a 422 - including `admin_password`. Change the remaining `bench.toml` settings through the settings API.

## Errors

Raise HTTP errors at the route boundary. Core objects should raise domain exceptions such as config or bench errors.

Routes should translate known domain errors into clear HTTP status codes and messages. Unexpected errors should remain visible in logs.

## Events And Logs

Task event and log endpoints expose task runner state. The Admin UI depends on step events, final status, and streaming logs for long operations.

Do not parse task output in route handlers except through the task runner APIs.

## Adding Endpoints

1. Place the route in the closest group. 2. Add a request/response model if the shape is not trivial. 3. Resolve the domain object and delegate. 4. Queue a task for long work. 5. Add backend tests for success and error behavior. 6. Run `pilot admin api-reference` to update the [route reference](admin-api-reference.md). A test fails when it is out of date.
