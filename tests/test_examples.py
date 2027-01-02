"""Example plans must validate against the catalog the real daemons publish."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nano_codegen.daemon import Settings as CodegenSettings
from nano_codegen.daemon import build_daemon as codegen
from nano_document.daemon import build_daemon as document
from nano_fs.config import FsConfig
from nano_fs.daemon import build_daemon as filesystem
from nano_orchestrator.catalog import ToolCatalog
from nano_orchestrator.compiler import compile_execution_graph
from nano_orchestrator.models import ExecutionGraph
from nano_orchestrator.validation import validate_execution_graph
from nano_pronsole.daemon import Settings as PronsoleSettings
from nano_pronsole.daemon import build_daemon as pronsole
from nano_websearch.daemon import Settings as SearchSettings
from nano_websearch.daemon import build_daemon as websearch
from support import ROOT

EXAMPLES = sorted((ROOT / "examples").glob("*.json"))


@pytest.fixture(scope="module")
def catalog(tmp_path_factory) -> ToolCatalog:
    ws = tmp_path_factory.mktemp("ws")
    daemons = [
        filesystem(FsConfig.load({}, env={"NANO_FS_ROOTS": f"workspace={ws}"})),
        websearch(SearchSettings({}, env={})),
        document(),
        codegen(CodegenSettings(env={})),
        pronsole(PronsoleSettings({}, env={})),
    ]
    return ToolCatalog.from_describe(d.describe() for d in daemons)


def test_examples_exist():
    assert EXAMPLES


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: Path(p).name)
def test_example_validates_and_compiles(path, catalog):
    graph = ExecutionGraph.model_validate(json.loads(path.read_text(encoding="utf-8")))
    result = validate_execution_graph(graph, catalog)
    assert result.status == "pass", [f.message for f in result.failures]
    assert compile_execution_graph(graph).tasks
