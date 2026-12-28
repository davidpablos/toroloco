"""Tests for configuration loading, env overrides, and CLI commands."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from toroloco.cli import app
from toroloco.config.settings import AppConfig, CrawlScopeMode, StorageMode

runner = CliRunner()


def test_config_yaml_and_env_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg_file = tmp_path / "toroloco.yaml"
    cfg_file.write_text(
        """
storage:
  db_path: ./custom.db
  mode: metadata_only
scope:
  mode: onion_only
  max_depth: 3
  max_pages: 100
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("TOROLOCO_TOR_NODES", "tor-a:9050:9051,tor-b:9060:9061")
    monkeypatch.setenv("TOROLOCO_TOR_CONTROL_PASSWORD", "env-pw")
    monkeypatch.setenv("TOROLOCO_STORAGE_MODE", "text_and_metadata")
    monkeypatch.setenv("TOROLOCO_SCOPE", "clearnet_via_tor")
    monkeypatch.setenv("TOROLOCO_MAX_CONCURRENCY", "12")

    cfg = AppConfig.from_yaml(cfg_file)
    assert cfg.storage.mode == StorageMode.TEXT_AND_METADATA
    assert cfg.scope.mode == CrawlScopeMode.CLEARNET_VIA_TOR
    assert cfg.scope.max_depth == 3
    assert cfg.crawler.max_concurrency == 12
    assert len(cfg.tor.nodes) == 2
    assert cfg.tor.nodes[0].socks_url == "socks5h://tor-a:9050"
    assert cfg.tor.nodes[1].socks_url == "socks5h://tor-b:9060"
    assert cfg.tor.nodes[1].control_password == "env-pw"


def test_cli_version_init_db_stats_and_export(tmp_path: Path) -> None:
    res_ver = runner.invoke(app, ["version"])
    assert res_ver.exit_code == 0
    assert "socks5h://" in res_ver.stdout

    db_path = tmp_path / "cli.db"
    res_init = runner.invoke(app, ["init-db", "--db", str(db_path)])
    assert res_init.exit_code == 0
    assert db_path.exists()

    res_stats = runner.invoke(app, ["stats", "--db", str(db_path)])
    assert res_stats.exit_code == 0
    assert "Pages Stored" in res_stats.stdout

    export_out = tmp_path / "out.jsonl"
    res_exp = runner.invoke(
        app,
        ["export", "--format", "jsonl", "--output", str(export_out), "--db", str(db_path)],
    )
    assert res_exp.exit_code == 0
    assert export_out.exists()
