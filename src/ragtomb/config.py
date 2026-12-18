"""Pydantic models for ragtomb.yaml, with ${ENV_VAR} substitution.

Secrets only ever come from the environment. `redacted()` returns a dump that is safe to write
into reports: every value that came from an env var is replaced with "***".
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*$")
_UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, None: 1.0}


class ConfigError(ValueError):
    pass


def parse_duration(v: Any) -> float:
    """'30s' -> 30.0, '10m' -> 600.0, '250ms' -> 0.25, 5 -> 5.0 (seconds)."""
    if isinstance(v, (int, float)):
        return float(v)
    m = _DURATION.match(str(v))
    if not m:
        raise ValueError(f"bad duration {v!r}; use e.g. 250ms, 30s, 10m")
    return float(m.group(1)) * _UNITS[m.group(2)]


def substitute_env(obj: Any, env: dict[str, str] | None = None, *, redact: bool = False) -> Any:
    env = os.environ if env is None else env

    def sub(s: str) -> str:
        def one(m: re.Match[str]) -> str:
            name = m.group(1)
            if redact:
                return "***"
            if name not in env:
                raise ConfigError(f"environment variable {name} is not set")
            return env[name]

        return _ENV.sub(one, s)

    if isinstance(obj, str):
        return sub(obj)
    if isinstance(obj, list):
        return [substitute_env(x, env, redact=redact) for x in obj]
    if isinstance(obj, dict):
        return {k: substitute_env(v, env, redact=redact) for k, v in obj.items()}
    return obj


Duration = Annotated[float, BeforeValidator(parse_duration)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Identity(_Strict):
    headers: dict[str, str] = Field(default_factory=dict)


class HttpCall(_Strict):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] = "POST"
    url: str
    headers: dict[str, str] = Field(default_factory=dict)
    body: Any = None


class Hook(_Strict):
    http: HttpCall | None = None
    command: str | None = None
    id_path: str | None = None  # JSONPath into the response, for create
    timeout: Duration = 30.0

    @model_validator(mode="after")
    def _one_kind(self) -> Hook:
        if (self.http is None) == (self.command is None):
            raise ValueError("a hook needs exactly one of `http` or `command`")
        return self


class Ask(_Strict):
    method: Literal["GET", "POST"] = "POST"
    url: str
    headers: dict[str, str] = Field(default_factory=dict)
    body: Any = None
    answer_path: str = "$.answer"
    sources_path: str | None = None
    timeout: Duration = 30.0


class Source(_Strict):
    create: Hook
    delete: Hook | None = None
    revoke: Hook | None = None
    grant: Hook | None = None
    update: Hook | None = None  # needed for S3; not in the design doc's example yet
    cleanup: Hook | None = None


class Run(_Strict):
    scenarios: list[Literal["delete", "revoke", "update"]] = Field(default_factory=lambda: ["delete"])
    trials: int = Field(20, ge=1)
    max_wait: Duration = 600.0
    embedder: str = "sentence-transformers/all-MiniLM-L6-v2"
    slo: str | None = None  # e.g. "delete.p95 < 60s, revoke.never_cleared == 0"; see slo.py

    @field_validator("slo")
    @classmethod
    def _slo_is_readable(cls, v: str | None) -> str | None:
        from .slo import parse_slos  # slo.py needs parse_duration from here

        parse_slos(v)
        return v


class Config(_Strict):
    version: Literal[1] = 1
    identities: dict[str, Identity]
    ask: Ask
    source: Source
    whitebox: dict[str, dict[str, Any]] = Field(default_factory=dict)
    run: Run = Field(default_factory=Run)

    @field_validator("whitebox")
    @classmethod
    def _stores_are_readable(cls, v: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
        from .adapters import parse

        for name, raw in v.items():
            parse(name, raw)
        return v

    @model_validator(mode="after")
    def _scenario_hooks(self) -> Config:
        need = {"delete": "delete", "revoke": "revoke", "update": "update"}
        missing = [s for s in self.run.scenarios if getattr(self.source, need[s]) is None]
        if missing:
            raise ValueError(f"scenarios {missing} need matching hooks under `source:`")
        if "revoke" in self.run.scenarios and len(self.identities) < 2:
            raise ValueError("the revoke scenario needs two identities (one revoked, one control)")
        return self


def load_raw(path: str | Path) -> dict[str, Any]:
    data = yaml.safe_load(Path(path).read_text())
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a YAML mapping at the top level")
    return data


def load(path: str | Path, env: dict[str, str] | None = None) -> Config:
    return Config.model_validate(substitute_env(load_raw(path), env))


def redacted(path: str | Path) -> dict[str, Any]:
    """The config as written, with every ${VAR} replaced by *** (safe for reports).

    Store addresses are hidden whole: a password is often typed straight into them.
    """
    out = substitute_env(load_raw(path), redact=True)
    for store in (out.get("whitebox") or {}).values():
        store.update({k: "***" for k in ("dsn", "url") if k in store})
    return out
