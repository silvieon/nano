from __future__ import annotations

import pytest

import support
from harness import Cluster

pytestmark = pytest.mark.distributed


@pytest.fixture
def make_cluster(tmp_path, request):
    if support.cargo() is None:
        pytest.skip("cargo is required to build nano-runtime")
    clusters: list[Cluster] = []

    def make() -> Cluster:
        c = Cluster(tmp_path / f"cluster{len(clusters)}")
        clusters.append(c)
        return c

    yield make

    failed = getattr(request.node, "rep_call", None)
    for c in clusters:
        if failed is not None and failed.failed:
            print(c.logs())
        c.stop()


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    setattr(item, f"rep_{rep.when}", rep)
