from unittest.mock import patch

from pilot.managers.nginx import NginxManager
from pilot.patches.refresh_nginx_config import run
from tests.pilot.patches.test_allow_query_in_waf import make_bench


def test_rewrites_every_production_bench_once(tmp_path):
    make_bench(tmp_path, "live", production=True, waf=False)
    make_bench(tmp_path, "dev", production=False, waf=False)
    rewritten = []

    with patch.object(NginxManager, "apply_config", lambda self: rewritten.append(self.bench.path.name)):
        run(tmp_path)
        run(tmp_path)

    assert rewritten == ["live"]
