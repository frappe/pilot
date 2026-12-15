# Prebuilt Assets

An app can build its JS, CSS, and SPA files in its own GitHub CI and publish them for each commit. Pilot then downloads the files for the exact commit that it deploys and does not build them on the server. Builds are the slowest step of an install or update, and they use the most memory, so this makes deploys faster and safer on small servers.

Apps that publish nothing continue to work. Pilot builds their assets on the server.

## How It Works

1. A push to a branch of the app starts the app's assets workflow.
2. The workflow builds the app against the matching Frappe branch.
3. The workflow uploads `<app>-<commit>.tar.gz` and `<app>-<commit>.tar.gz.sha256` to the GitHub release `assets-<branch>` of the app. A `/` in the branch name becomes `-`.
4. The workflow deletes the files of older commits, as the [retention inputs](#keep-or-delete-old-assets) set.
5. When Pilot installs or updates the app, it downloads the archive for the checked-out commit, checks the checksum, and puts the files in place.

The archive holds `<app>/public/dist`, each declared SPA, and the files the build writes that git ignores under `<app>/public` and `<app>/www`, such as a generated CSS file. Its manifest also holds the app's entries of `assets.json` and `assets-rtl.json`, and Pilot merges them in place of the app's old entries. The framework app `frappe` uses the same workflow. Its archive also holds the Studio editor and the islands that desk draws, such as charts. Each app's archive holds the page islands of its own Frappe UI pages, in `<app>/public/dist/island/pages`. When an archive does not hold them, Pilot builds that app's page islands after the download. Older Frappe, on any branch the change of frappe/frappe#49270 has not reached, built every app's page islands into its own dist; with such a Frappe, a bench where no other app has Frappe UI pages uses Frappe's as they are, and otherwise Pilot builds every app's page islands after the download. An app that exports Studio apps (`studio/<name>/`) also publishes their build, `<app>/public/app_builds`. Frappe builds them in Python, so for such an app the workflow also installs Frappe's Python package, without `mysqlclient`. When an archive does not hold them, Pilot builds them after the download with Frappe's Studio editor. Before a server build of such an app, Pilot installs the JS dependencies of the editor, which a prebuilt Frappe does not have. An app that has no `package.json` and no `*.bundle.*` files publishes an empty archive, so that benches do not build it.

The release `assets-<branch>` is a pre-release that holds files only. It is not a version release of the app. Do not edit it.

## Set Up an App

Do these steps in the app repository.

### 1. Add the Workflow

Add `.github/workflows/assets.yml`:

```yaml
name: Pre-build assets

on:
  push:
    branches: [develop, version-16, version-16-hotfix]

jobs:
  assets:
    name: Pre-build assets
    uses: frappe/pilot/.github/workflows/app-assets.yml@develop
    permissions:
      contents: write
```

List in `branches` each branch that benches install. The workflow needs `contents: write` to create the release and upload files.

### 2. Declare Each SPA

Do this step only when the app builds a SPA, such as a Vue frontend. Apps that have only the esbuild bundles in `<app>/public/dist` need no setting.

Declare where each SPA is built, in `pyproject.toml`. These are the keys that Frappe Cloud also reads, so an app that runs on Frappe Cloud can have them already. Paths are relative to the repository root. A path that starts with `../` is relative to `build_dir`, as in a Vite config, and must stay inside the repository.

| Key | Value |
|---|---|
| `build_dir` | The directory that has the SPA's `package.json`. |
| `out_dir` | The directory where the SPA build writes its files. |
| `index_html_path` | The HTML file that the SPA build writes. |

An app with one SPA uses one table:

```toml
[tool.bench.assets]
build_dir = "./frontend"
out_dir = "./gameplan/public/frontend"
index_html_path = "./gameplan/www/g.html"
```

An app with more than one SPA uses one table for each SPA:

```toml
[[tool.bench.assets]]
build_dir = "./frontend"
out_dir = "./hrms/public/frontend"
index_html_path = "./hrms/www/hrms.html"

[[tool.bench.assets]]
build_dir = "./roster"
out_dir = "./hrms/public/roster"
index_html_path = "./hrms/www/roster.html"
```

The workflow fails when the app's `package.json` has a `build` script and the app declares no SPA. Without this check, the published files would not include the SPA.

### 3. Push and Check

Push to one of the branches. When the workflow is complete, the release `assets-<branch>` of the app shows the two files for the commit.

On a bench, install or update the app. The task log shows `Downloading prebuilt assets for <app> at <commit>`.

## Workflow Inputs

Set inputs under `with:` in the job.

| Input | Default | Use |
|---|---|---|
| `ref` | The pushed commit | The commit to build. Set this input when the workflow makes a commit after the push and must build that commit, for example a release workflow that commits a version bump. |
| `keep-untagged` | `30` | The number of newest untagged commits that keep their assets. At least 1. |
| `keep-tagged` | `0` | The number of newest tagged commits that keep their assets. `0` keeps all of them. |
| `frappe-branch` | From the branch | The Frappe branch to build against. A `version-NN` or `version-NN-hotfix` branch builds against `version-NN`, and all other branches build against `develop`. Set this input when the branch name does not tell the Frappe branch, for example for a `main` branch that benches run on a stable Frappe: `frappe-branch: ${{ github.ref_name == 'main' && 'version-16' || 'develop' }}`. |

```yaml
jobs:
  assets:
    name: Pre-build assets
    uses: frappe/pilot/.github/workflows/app-assets.yml@develop
    with:
      keep-untagged: 10
      keep-tagged: 0
      frappe-branch: version-16
    permissions:
      contents: write
```

## Keep or Delete Old Assets

Each push adds the files of one commit. After each upload, the workflow deletes the files of older commits. It counts tagged and untagged commits apart. A commit is tagged when a git tag points to it.

A bench that runs a commit without published assets builds them on the server. It does not fail.

| Branch | Suggested setting | Reason |
|---|---|---|
| A release branch, such as `version-16` | The defaults | Benches run tagged releases for a long time, so `keep-tagged: 0` keeps all of them. |
| A busy branch without releases, such as `develop` | `keep-untagged: 5` to `10` | Benches on this branch usually run a recent commit. |
| A branch that a bench follows at its head | `keep-untagged` larger than the number of pushes between two updates | A bench that updates once a week needs the commit it updated to. |

GitHub allows 1000 files in one release, which is 500 commits. When a release branch gets near 500 tagged releases, set `keep-tagged`.

When you tag a commit after its push, its files stay from then on, if the workflow did not delete them before.

## When Pilot Uses Prebuilt Assets

| Operation | Prebuilt assets |
|---|---|
| Install an app (`pilot get-app`, Admin) | Yes. `pilot get-app --skip-assets` skips all asset setup. |
| Initialize a bench (`pilot init`, framework app) | Yes. With `--skip-frontend` it still downloads, but builds from source when no archive is published. |
| Update the bench or an app | Yes |
| Switch an app's branch | Yes |
| Create a site when an app has no built assets yet | Yes, but `pilot new-site --skip-assets` skips it. |
| `pilot build` | Yes |
| `pilot build --force` | No, always builds |
| Admin **Build assets** for a site or the bench | No, always builds |

Pilot also builds on the server when the app has local changes in git, because the published files do not include those changes. Files that the asset build itself writes do not count as local changes: each declared `out_dir` and `index_html_path`, and any `components.d.ts` that Vue generates. A build that changes other tracked files, such as `yarn.lock`, makes the app build on the server from then on, so keep the build from changing them. When a server build fails, Pilot records the content hash of each lockfile that the build's own installs changed or created, in `.git/pilot-failed-build-lockfiles.json` of the app. A recorded lockfile does not count as a local change while its content stays the same, so a failed build does not rule out prebuilt assets for the next build. Pilot does not change the files. An edit to a recorded lockfile counts again.

## Download Results

| Result | Pilot does |
|---|---|
| No archive for the commit | Builds on the server, unless `pilot new-site --skip-assets` was passed. The log shows `No prebuilt assets for <app> at <commit>`. |
| The download fails | Builds on the server. The log shows the reason. |
| The archive matches its checksum and its commit | Replaces each published path whole, so files that the new build removed do not stay. |
| The checksum, the commit, or a path in the archive is wrong | Stops with an error and keeps the current files. A wrong archive is not hidden behind a build. |

## Test a Build Locally

The workflow runs this script. Run it to test an app before you push:

```bash
git clone https://github.com/frappe/pilot
pilot/scripts/build-app-assets.sh <app checkout> <frappe branch> <output dir>
```

It needs git, Python 3.11 or later, and Node.js 24. An app with Studio apps also needs uv, which the script installs into `~/.local` when it is missing. It installs JS dependencies with the same rules as Pilot on a server. See [JS dependencies](production.md#js-dependencies). When yarn or pnpm is missing, it installs the tool into `~/.local`. It writes the archive and its checksum to the output directory.

## Reusing dependencies and translations

Pilot still fetches assets for the checked-out commit. It reuses installed JS packages or a matching local cache when possible. For Frappe, CI also publishes a separate `frappe-node-<commit>.tar.gz`. Pilot only downloads it when packages are needed and the project inputs, OS, architecture, libc and Node ABI match. Pilot checks its checksum against the main manifest. An unavailable or incompatible archive falls back to the package manager.

When the previous build's file list is available, CI also publishes `frappe-delta-<commit>.tar.gz`. It contains new and changed dependency files and a list of files to reuse. Pilot verifies the contents and permissions of each local file before linking it into a staging directory. Only files in the new release make it into the replacement directory. This removes obsolete dependencies and preserves the current installation if verification fails.

If the smaller download is unavailable or a required local file is missing or changed, Pilot tries the full dependency archive. A download that fails its checksum stops the update. The app's JavaScript and CSS still come from the release for the current commit.

For apps with gettext sources and a compatible Frappe compiler, CI includes translations in the main archive. Pilot compares the compiler and source files before installing changed catalogs. Older releases without these files still work.

To prepare translations separately, run the following from a build bench with the same apps, revisions and Python dependencies as the deployment. Use a new output directory and a Frappe version supporting a separate translation output root.

```sh
env/bin/python ~/pilot/scripts/prebuild-translations.py build /tmp/pilot-catalogs
```

Transfer the entire directory from a trusted build system. Run this from the target bench after updating apps and before starting services.

```sh
env/bin/python ~/pilot/scripts/prebuild-translations.py install /tmp/pilot-catalogs
```

This optional step checks the compiler, source files and catalogs before replacing changed files individually. Rebuild a mismatched bundle. Review obsolete catalogs before removal. Ordinary builds still work without a bundle.

## Troubleshooting

| Problem | Cause | Fix |
|---|---|---|
| CI error `has a build script but declares no [tool.bench.assets]` | The app builds a SPA that it did not declare. | [Declare each SPA](#2-declare-each-spa). |
| CI error `the build did not produce <path>` | `out_dir` or `index_html_path` is not where the SPA build writes. | Correct the path in `pyproject.toml`. |
| CI upload fails with 403 | The job has no write permission. | Add `permissions: contents: write` to the job. |
| `No prebuilt assets for <app> at <commit>` | The workflow did not run for this commit, it is still running, or it deleted the files. | Add the branch to `on.push.branches`, wait for the workflow, or increase `keep-untagged`. |
| `do not match their checksum` or `were built for another commit` | The files on the release are damaged or were replaced. | Run the workflow again for the commit. To continue now, run `pilot build --force`. |

## Limits

- Only public GitHub repositories are supported.
- Pilot looks up the release by the branch that is checked out. An app on a detached HEAD is built on the server.
