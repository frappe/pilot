set -euo pipefail
mkdir -p benches/ci-bench releases
cp dist/* dist2/* releases/
cp tests/fixtures/ci_common_config.toml benches/common_config.toml
sed '12,15d' tests/fixtures/ci_bench.toml >benches/ci-bench/bench.toml
cat benches/ci-bench/bench.toml
export TEST_URL="file://$PWD/releases"
p=.github/bench1061
cat >runner.py <<'PY'
import os,sys
from pilot.core.app.prebuilt_assets import PrebuiltAssets
from pilot.cli import main
PrebuiltAssets.release_url=os.environ["TEST_URL"]
download=PrebuiltAssets._download
def fetch(url,path):
 result=download(url,path)
 print('RELEASE',path.name,path.stat().st_size)
 return result
PrebuiltAssets._download=staticmethod(fetch)
main()
PY
step() {
 echo "STEP $1"
 python "$p/measure.py" python runner.py "$@"
}
step init -b ci-bench --commit cae3bbde6536fe9319fa4935a45540fe06ecb9be --no-dev
step new-site site1.localhost --admin-password admin
b="$PWD/benches/ci-bench"
test -f "$b/sites/site1.localhost/site_config.json"
redis-server "$b/config/redis_cache.conf" --daemonize yes
redis-server "$b/config/redis_queue.conf" --daemonize yes
ping_site() {
 (cd "$b/sites"; exec "$b/env/bin/python" -m frappe.utils.bench_helper frappe --site site1.localhost serve --noreload --port 8000) >web.log 2>&1 &
 wp=$!
 curl --retry 10 --retry-connrefused --retry-delay 2 -fsS -H 'Host: site1.localhost' http://127.0.0.1:8000/api/method/ping |grep pong || { tail -40 web.log; exit 1; }
 kill "$wp"
 wait "$wp" || true
}
ping_site
git -C "$b/apps/frappe" fetch "$PWD/update.bundle" HEAD
git -C "$b/apps/frappe" merge --ff-only FETCH_HEAD
step build frappe
(cd "$b/sites"; python "$GITHUB_WORKSPACE/$p/measure.py" "$b/env/bin/python" -m frappe.utils.bench_helper frappe --site site1.localhost migrate)
ping_site
(cd "$b/apps/frappe"; node -e "require('socket.io');require('esbuild').transformSync('let x=2');if(!require('is-odd')(3))process.exit(1)"; grep -l pilot-test-v2 frappe/public/dist/js/desk.bundle.*.js)
