from unittest.mock import patch

import pytest

from pilot.internal.patch_state import mark_applied
from pilot.managers.nginx import NginxManager
from pilot.patches.check_proxy_with_decoded_path import run
from tests.pilot.patches.test_allow_query_in_waf import make_bench


@pytest.mark.parametrize("previous", [None, "check_proxy_with_decoded_path", "refresh_nginx_config"])
def test_rewrites_every_production_bench_once(tmp_path, previous):
    make_bench(tmp_path, "live", production=True, waf=False)
    make_bench(tmp_path, "dev", production=False, waf=False)
    if previous:
        mark_applied(tmp_path / "live", previous)
    rewritten = []

    with patch.object(NginxManager, "apply_config", lambda self: rewritten.append(self.bench.path.name)):
        run(tmp_path)
        run(tmp_path)

    assert rewritten == ["live"]
