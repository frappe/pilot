from unittest.mock import patch

import pytest

from pilot.core.bench import Bench
from pilot.internal.patch_state import is_applied
from pilot.managers.nginx import NginxManager
from pilot.patches.skip_doc_body_in_waf_content_checks import PATCH_NAME, run


def make_bench(root, name, production, waf):
    path = root / name
    path.mkdir()
    (path / "bench.toml").write_text(
        f'[bench]\nname = "{name}"\npython = "3.14"\n'
        f'[production]\nenabled = {str(production).lower()}\nprocess_manager = "systemd"\n'
        f'[admin]\ndomain = "admin.local"\n[waf]\nenabled = {str(waf).lower()}\n'
    )
    return Bench(path)


def test_rewrites_only_production_benches_with_waf_and_runs_once(tmp_path):
    make_bench(tmp_path, "waf", production=True, waf=True)
    make_bench(tmp_path, "nowaf", production=True, waf=False)
    make_bench(tmp_path, "dev", production=False, waf=True)
    rewritten = []

    def apply_config(self):
        rewritten.append(self.bench.path.name)

    with patch.object(NginxManager, "apply_config", apply_config):
        run(tmp_path)
        run(tmp_path)

    assert rewritten == ["waf"]
    assert all(is_applied(tmp_path / name, PATCH_NAME) for name in ("waf", "nowaf", "dev"))


def test_failed_rewrite_can_retry(tmp_path):
    bench = make_bench(tmp_path, "waf", production=True, waf=True)

    with (
        patch.object(NginxManager, "apply_config", side_effect=RuntimeError("nginx -t failed")),
        pytest.raises(RuntimeError, match="nginx -t failed"),
    ):
        run(tmp_path)
    assert not is_applied(bench.path, PATCH_NAME)

    with patch.object(NginxManager, "apply_config") as apply_config:
        run(tmp_path)
    apply_config.assert_called_once()
    assert is_applied(bench.path, PATCH_NAME)
