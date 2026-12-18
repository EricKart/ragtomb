from pathlib import Path

import pytest
from typer.testing import CliRunner

from ragtomb import config as cfg
from ragtomb.cli import app

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "src/ragtomb/templates/ragtomb.yaml"
DEMO = ROOT / "examples/demo.ragtomb.yaml"


@pytest.mark.parametrize(
    ("raw", "seconds"), [("250ms", 0.25), ("30s", 30.0), ("10m", 600.0), ("1h", 3600.0), (5, 5.0)]
)
def test_parse_duration(raw, seconds):
    assert cfg.parse_duration(raw) == seconds


def test_template_loads_with_env():
    c = cfg.load(TEMPLATE, env={"ALICE_TOKEN": "a", "BOB_TOKEN": "b"})
    assert c.identities["alice"].headers["Authorization"] == "Bearer a"
    assert c.run.max_wait == 600.0
    assert c.ask.timeout == 30.0


def test_missing_env_var_is_an_error():
    with pytest.raises(cfg.ConfigError, match="ALICE_TOKEN"):
        cfg.load(TEMPLATE, env={"BOB_TOKEN": "b"})


def test_redacted_never_contains_secrets(monkeypatch):
    monkeypatch.setenv("ALICE_TOKEN", "super-secret")
    dumped = str(cfg.redacted(TEMPLATE))
    assert "super-secret" not in dumped
    assert "Bearer ***" in dumped


def test_demo_config_loads():
    c = cfg.load(DEMO, env={})
    assert c.source.update is not None


def test_scenario_without_hook_is_rejected():
    raw = cfg.load_raw(DEMO)
    del raw["source"]["revoke"]
    with pytest.raises(ValueError, match="revoke"):
        cfg.Config.model_validate(raw)


def test_cli_init_writes_template(tmp_path):
    out = tmp_path / "ragtomb.yaml"
    res = CliRunner().invoke(app, ["init", str(out)])
    assert res.exit_code == 0
    assert out.read_text() == TEMPLATE.read_text()


def test_unbuilt_commands_exit_2():
    assert CliRunner().invoke(app, ["run"]).exit_code == 2


def test_redacted_hides_store_addresses_typed_into_the_config(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text('whitebox:\n  pgvector: { dsn: "host=h password=hunter2", table: chunks }\n'
                 '  redis_cache: { url: "redis://:hunter2@h:6379", scan: "cache:*" }\n')
    d = cfg.redacted(p)
    assert "hunter2" not in str(d) and d["whitebox"]["pgvector"] == {"dsn": "***", "table": "chunks"}
