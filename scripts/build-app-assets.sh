#!/usr/bin/env bash
set -euo pipefail

if [ $# -ne 3 ]; then
    echo "usage: $0 <app checkout> <frappe branch> <output dir>" >&2
    exit 2
fi

app_dir=$(realpath "$1")
frappe_branch=$2
mkdir -p "$3"
out_dir=$(realpath "$3")

hooks=$(find "$app_dir" -mindepth 2 -maxdepth 2 -name hooks.py -not -path "*/node_modules/*" | head -n 1)
if [ -z "$hooks" ]; then
    echo "error: no <app>/hooks.py in $app_dir" >&2
    exit 1
fi
app=$(basename "$(dirname "$hooks")")
github_url=${PILOT_GITHUB_URL:-https://github.com}
commit=$(git -C "$app_dir" rev-parse HEAD)

# [tool.bench.assets] as Frappe Cloud reads it, or an array of such tables for an app with
# several SPAs. Prints "<build_dir> <out_dir> <index_html_path>" per SPA, relative to the checkout.
spa_settings() {
    python3 - "$app_dir/pyproject.toml" <<'EOF'
import posixpath
import sys
import tomllib

try:
    with open(sys.argv[1], "rb") as f:
        assets = tomllib.load(f).get("tool", {}).get("bench", {}).get("assets", [])
except FileNotFoundError:
    assets = []
for spa in [assets] if isinstance(assets, dict) else assets:
    build_dir = posixpath.normpath(str(spa.get("build_dir", "")) or ".")
    paths = [build_dir]
    for key in ("out_dir", "index_html_path"):
        path = str(spa.get(key, ""))
        # Vite-style "../" paths are relative to build_dir, others to the checkout.
        base = build_dir if path.startswith("../") else "."
        path = posixpath.normpath(posixpath.join(base, path)) if path else ""
        if path.startswith(".."):
            sys.exit(f"error: {key} {spa[key]!r} points outside the app")
        paths.append(path)
    print(" ".join(path if path not in ("", ".") else "-" for path in paths))
EOF
}
# A substitution, so a malformed pyproject.toml stops the build.
spa_output=$(spa_settings)
spas=()
if [ -n "$spa_output" ]; then
    while IFS= read -r spa; do spas+=("$spa"); done <<< "$spa_output"
fi
has_build_script() {
    python3 -c 'import json, sys; sys.exit("build" not in json.load(open(sys.argv[1])).get("scripts", {}))' \
        "$app_dir/package.json" 2>/dev/null
}
# Frappe's own build script is the esbuild bundler, not a SPA.
if [ "$app" != frappe ] && [ ${#spas[@]} -eq 0 ] && has_build_script; then
    echo "error: $app has a build script but declares no [tool.bench.assets]; declare each SPA it builds" >&2
    exit 1
fi

echo "==> Building $app at $commit against frappe $frappe_branch"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
bench="$work/bench"
mkdir -p "$bench/apps" "$bench/sites/assets"
# When the app is frappe itself, the checkout is the framework that gets built.
apps=(frappe)
if [ "$app" != frappe ]; then
    git clone --quiet --depth 1 --branch "$frappe_branch" "$github_url/frappe/frappe" "$bench/apps/frappe"
    apps+=("$app")
fi
# The hooks.py `required_apps` as GitHub slugs; a bare name is a frappe/ repository.
required_apps() {
    python3 - "$hooks" <<'EOF'
import ast
import sys

for node in ast.parse(open(sys.argv[1]).read()).body:
    if isinstance(node, ast.Assign) and any(getattr(target, "id", "") == "required_apps" for target in node.targets):
        for name in ast.literal_eval(node.value):
            print(name if "/" in name else f"frappe/{name}")
EOF
}
# A substitution, so a malformed hooks.py stops the build.
required_output=$(required_apps)
# Frontends import from sibling checkouts of the apps they require, such as CRM's @whatsapp/ui.
for slug in $required_output; do
    [ "${slug##*/}" = frappe ] && continue
    branch_args=()
    if git ls-remote --exit-code --heads "$github_url/$slug" "$frappe_branch" > /dev/null; then
        branch_args=(--branch "$frappe_branch")
    fi
    echo "==> Checking out required app $slug"
    git clone --quiet --depth 1 ${branch_args[@]+"${branch_args[@]}"} "$github_url/$slug" "$bench/apps/${slug##*/}"
done
# A copy, not a symlink: frappe-ui finds the app by walking up the real path to apps/.
cp -a "$app_dir" "$bench/apps/$app"
app_dir="$bench/apps/$app"
printf '%s\n' "${apps[@]}" > "$bench/sites/apps.txt"
# esbuild writes into sites/assets/<app>/dist; Frappe links that to the app's public/.
for name in "${apps[@]}"; do
    ln -s "$bench/apps/$name/$name/public" "$bench/sites/assets/$name"
done
# Some SPAs import their dev ports from here at build time; these are Frappe's defaults.
echo '{"webserver_port": 8000, "socketio_port": 9000}' > "$bench/sites/common_site_config.json"

# App build scripts such as `pnpm --filter frontend build` need the pnpm installed into ~/.local/bin.
pilot_root=$(dirname "$(dirname "$(realpath "$0")")")
export PATH="$PATH:$HOME/.local/bin"
install_js_dependencies() {
    PYTHONPATH="$pilot_root" python3 -m pilot.core.app.node_packages "$@"
}

echo "==> Installing JS dependencies"
if [ "$app" != frappe ]; then
    install_js_dependencies "$bench/apps/frappe"
fi
build_dirs=()
# Bash 3 treats an empty array as unset under nounset.
for spa in ${spas[@]+"${spas[@]}"}; do
    read -r build_dir _ _ <<< "$spa"
    [ "$build_dir" != "-" ] && build_dirs+=("$build_dir")
done
install_js_dependencies "$app_dir" ${build_dirs[@]+"${build_dirs[@]}"}

# As `bench build` does: bundles import "<app>/public/node_modules/...", such as Frappe's desk.bundle.scss.
for name in "${apps[@]}"; do
    if [ -d "$bench/apps/$name/node_modules" ]; then
        ln -sfn "$bench/apps/$name/node_modules" "$bench/apps/$name/$name/public/node_modules"
    fi
done

echo "==> Building"
# FRAPPE_DOCKER_BUILD skips the Redis cache refresh; there is no Redis here.
(cd "$bench/apps/frappe" && FRAPPE_DOCKER_BUILD=1 yarn run production --apps "$app" --run-build-command)
# `bench build` builds the islands desk draws, such as charts, and its `after_app_build` hook
# builds page islands; yarn does neither. Page islands here hold only Frappe's pages, which a
# bench with no other app's pages uses as they are.
if [ "$app" = frappe ]; then
    for script in build-framework.js build-pages.js; do
        if [ -f "$app_dir/ui/vite/island/$script" ]; then
            (cd "$app_dir" && node "ui/vite/island/$script" --production)
        fi
    done
fi

# Exported Studio apps are studio/<name>/<scrubbed name>.json; Frappe's own studio/frontend is the editor.
has_studio_apps() {
    python3 -c 'import sys; from pathlib import Path; sys.exit(not any(
        path.stem == path.parent.name.replace(" ", "_").replace("-", "_").lower()
        for path in Path(sys.argv[1]).glob("studio/*/*.json")))' "$app_dir"
}
# The `after_app_build` hook builds them in Python into <app>/public/app_builds, so this needs
# Frappe's Python package. The build reads no database, so mysqlclient and its headers are left out.
prepare_python() {
    [ ! -x "$work/env/bin/python" ] || return 0
    command -v uv > /dev/null || curl -LsSf https://astral.sh/uv/install.sh | sh
    echo "mysqlclient; python_version < '0'" > "$work/overrides.txt"
    # Editable, so Frappe finds the editor in this clone; uv takes the Python Frappe requires.
    (cd "$bench/apps/frappe" && uv venv --quiet "$work/env")
    VIRTUAL_ENV="$work/env" uv pip install --quiet --override "$work/overrides.txt" -e "$bench/apps/frappe"
}
if [ -f "$bench/apps/frappe/studio/frontend/package.json" ] && has_studio_apps; then
    echo "==> Building Studio apps"
    install_js_dependencies "$bench/apps/frappe/studio/frontend"
    prepare_python
    (cd "$bench/sites" && PYTHONPATH="$app_dir" "$work/env/bin/python" -c \
        'import sys; from frappe.studio.build import build_standard_apps; build_standard_apps(sys.argv[1:])' "$app")
fi

# Older branches cannot direct the compiler to a separate output directory.
if [ -f "$bench/apps/frappe/frappe/gettext/translate.py" ] &&
    grep -q FRAPPE_BENCH_ROOT "$bench/apps/frappe/frappe/utils/__init__.py" &&
    compgen -G "$app_dir/$app/locale/*.po" >/dev/null; then
    echo "==> Compiling translations for $app"
    prepare_python
    (cd "$bench" && PYTHONPATH="$app_dir" "$work/env/bin/python" \
        "$pilot_root/scripts/prebuild-translations.py" build "$work/translations" --app "$app")
fi

# esbuild bundles are optional (an app may only ship a SPA); declared SPA paths are not.
paths=()
[ -d "$app_dir/$app/public/dist" ] && paths+=("$app/public/dist")
[ -d "$app_dir/$app/public/app_builds" ] && paths+=("$app/public/app_builds")
for spa in ${spas[@]+"${spas[@]}"}; do
    read -r _ out index <<< "$spa"
    for path in "$out" "$index"; do
        [ "$path" = "-" ] && continue
        if [ ! -e "$app_dir/$path" ]; then
            echo "error: the build did not produce $path" >&2
            exit 1
        fi
        paths+=("$path")
    done
done
# Ignored files the build writes outside dist and the SPAs, such as a generated tailwind.css.
while IFS= read -r path; do
    path=${path%/}
    case "$path" in */node_modules | */node_modules/*) continue ;; esac
    covered=
    for published in ${paths[@]+"${paths[@]}"}; do
        case "$path" in "$published" | "$published"/*) covered=1 ;; esac
    done
    [ -z "$covered" ] && paths+=("$path")
done < <(git -C "$app_dir" ls-files --others --ignored --exclude-standard --directory -- "$app/public" "$app/www")

if [ ${#paths[@]} -eq 0 ]; then
    # Only an app with nothing to build may publish nothing.
    if [ -f "$app_dir/package.json" ] || [ -n "$(find "$app_dir/$app/public" -name '*.bundle.*' -print -quit 2>/dev/null)" ]; then
        echo "error: $app has no assets to publish" >&2
        exit 1
    fi
    echo "==> $app has no assets; publishing an empty archive"
fi

echo "==> Packing"
# The app's assets.json entries, including keys file names do not tell (islands).
PYTHONPATH="$pilot_root" python3 - "$app" "$commit" "$bench/sites/assets" "$app_dir" "$out_dir" ${paths[@]+"${paths[@]}"} > "$work/manifest.json" <<'EOF'
import json
import sys
from pathlib import Path

app, commit, assets_dir, app_dir, out_dir, *paths = sys.argv[1:]
manifest = {"app": app, "commit": commit, "paths": paths}
if app == "frappe" and (Path(app_dir) / "yarn.lock").exists():
    from pilot.core.app.prebuilt_node import pack

    import os

    index = os.getenv("PILOT_NODE_INDEX")
    manifest["node"] = pack(Path(app_dir), Path(out_dir) / f"frappe-node-{commit}.tar.gz", Path(index) if index else None)
for name in ("assets.json", "assets-rtl.json"):
    source = Path(assets_dir) / name
    entries = json.loads(source.read_text()) if source.exists() else {}
    manifest[name] = {key: url for key, url in entries.items() if url.startswith(f"/assets/{app}/")}
print(json.dumps(manifest, indent=1))
EOF
archive="$app-$commit.tar.gz"
tar_args=(-C "$work" manifest.json)
[ ! -d "$work/translations" ] || tar_args+=(translations)
[ ${#paths[@]} -gt 0 ] && tar_args+=(-C "$app_dir" "${paths[@]}")
tar -czf "$out_dir/$archive" "${tar_args[@]}"
(cd "$out_dir" && shasum -a 256 "$archive" > "$archive.sha256")
echo "==> Wrote $out_dir/$archive"
