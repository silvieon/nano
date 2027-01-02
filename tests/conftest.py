from __future__ import annotations

import pytest

import support


@pytest.fixture(scope="session")
def scheduler_bin():
    if support.cargo() is None:
        pytest.skip("cargo is not installed; Rust scheduler tests skipped")
    return support.scheduler_binary()


@pytest.fixture
def run_scheduler(scheduler_bin):
    return support.run_scheduler
