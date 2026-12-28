"""pytest 公共夹具：每个测试用独立沙盒目录，写入互不污染、也不落进仓库 .sandbox。"""

import pytest


@pytest.fixture(autouse=True)
def _isolate_sandbox(tmp_path_factory, monkeypatch):
    sandbox = tmp_path_factory.mktemp("sandbox") / "vault"
    monkeypatch.setenv("MEMLAYERS_SANDBOX_DIR", str(sandbox))
    yield sandbox
