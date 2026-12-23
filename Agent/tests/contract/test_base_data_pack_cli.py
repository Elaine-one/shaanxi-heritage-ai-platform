# -*- coding: utf-8 -*-
"""Agent.scripts.base_data_pack CLI parsing and fail-closed validator tests."""
import argparse
import json
from pathlib import Path

import pytest

from Agent.knowledge.ingestion.base_data_pack import BaseDataPackError
from Agent.scripts import base_data_pack as cli
from Agent.scripts import sync_heritage_corpus as corpus


def test_license_constants_come_from_single_source():
    assert cli.DEFAULT_LICENSE == corpus.DEFAULT_LICENSE
    assert cli.DEFAULT_CORPUS_TITLE == corpus.DEFAULT_CORPUS_TITLE
    assert cli.DEFAULT_CORPUS_DESCRIPTION == corpus.DEFAULT_CORPUS_DESCRIPTION


def test_log_dir_accepted_before_and_after_subcommand(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "_run_validate", lambda args: seen.append(vars(args)) or 0)
    assert cli.main(["--log-dir", "before-dir", "validate", "--pack-dir", "pack"]) == 0
    assert cli.main(["validate", "--pack-dir", "pack", "--log-dir", "after-dir"]) == 0
    assert cli.main(["validate", "--pack-dir", "pack"]) == 0
    assert [item["log_dir"] for item in seen] == ["before-dir", "after-dir", None]
    assert all(item["pack_dir"] == "pack" for item in seen)


def test_emit_records_log_and_prints_json(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(cli, "record_ops_run", lambda *a, **kw: calls.append((a, kw)))
    cli._emit({"ok": True}, argparse.Namespace(log_dir=None))
    out = capsys.readouterr().out
    assert json.loads(out) == {"ok": True}
    assert calls[0][0] == (cli.COMMAND, {"ok": True})
    assert calls[0][1] == {"directory": None}


def test_chroma_dir_rejects_protected_indexes_and_requires_isolated_name(tmp_path):
    for forbidden in (
        Path("Agent/data/knowledge/canonical"),
        Path("Agent/data/knowledge/canonical/nested"),
        Path("Agent/data/legacy/chromadb"),
    ):
        with pytest.raises(BaseDataPackError):
            cli._validate_chroma_dir(forbidden)
    plain = tmp_path / "chroma"
    assert cli._validate_chroma_dir(plain) == plain.resolve()
    with pytest.raises(BaseDataPackError):
        cli._validate_isolated_chroma_dir(plain)
    isolated = tmp_path / "chroma_test"
    assert cli._validate_isolated_chroma_dir(isolated) == isolated.resolve()


def test_protected_database_and_test_schema_guards():
    for protected in ("heritage_db", "heritage_agent_v1"):
        with pytest.raises(BaseDataPackError):
            cli._reject_protected_database(protected, role="目标数据库")
    with pytest.raises(BaseDataPackError):
        cli._reject_protected_database("Bad-Name", role="目标数据库")
    cli._reject_protected_database("isolated_target", role="目标数据库")
    with pytest.raises(BaseDataPackError):
        cli._reject_test_only_schema("isolated_schema", role="测试 schema")
    cli._reject_test_only_schema("isolated_test_schema", role="测试 schema")
