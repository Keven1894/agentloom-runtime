"""Which model plays which role, what it costs, and how much a run may spend.

``.agentloom/workflow.json`` in the instance (model names and prices change; code does not)::

    {
      "schema_version": 1,
      "models": {
        "<model id>": {"family": "openai", "key": "OPENAI_API_KEY", "effort": "medium", "max_output_tokens": 16000,
                       "usd_per_mtok": {"input": 2, "cached": 0.1, "cache_write": 2.5, "output": 10}}
      },
      "roles": {"worker": "<model id>", "reviewer": "<model id>", "reader": "<model id>"},
      "limits": {"usd_per_run": 5, "usd_per_month": 30, "rework_rounds": 2}
    }

``key`` is the **name** of the entry in the environment or the instance's ``.env``; the value is never in this file.
A Google model also needs ``"tier": "paid"``: on the free tier Google uses prompts and answers to improve its products,
so nothing is sent there. ``agentloom-workflow check`` tests the claim against the key.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

CONFIG_PATH = ".agentloom/workflow.json"
#: A family is recognised by the model's name, so a label in the config cannot pass one vendor off as another.
FAMILY_NAMES = {
    "openai": re.compile(r"^(?:gpt-|o\d)"),
    "google": re.compile(r"^(?:gemini-|gemma-)"),
    "anthropic": re.compile(r"^claude-"),
}
EFFORTS = ("low", "medium", "high", "xhigh")
PRICE_KEYS = ("input", "cached", "cache_write", "output")


class ConfigError(ValueError):
    """The workflow configuration cannot be used."""


@dataclass(frozen=True)
class ModelSpec:
    model: str
    family: str
    key: str
    usd: Mapping[str, float]
    effort: str = "medium"
    max_output_tokens: int = 16000
    tier: str = "paid"

    def refusal(self) -> Optional[str]:
        """Why nothing may be sent to this model, or ``None``."""
        if self.tier != "paid":
            return (f"{self.model} is configured with the {self.tier} tier: the vendor uses that content to improve its "
                    "products. Turn on billing for the key, then set \"tier\": \"paid\"")
        return None


@dataclass(frozen=True)
class WorkflowConfig:
    models: Mapping[str, ModelSpec]
    roles: Mapping[str, str]
    usd_per_run: float
    usd_per_month: float
    rework_rounds: int = 2
    extra: Mapping[str, Any] = field(default_factory=dict)

    def model_for(self, role: str) -> ModelSpec:
        if role not in self.roles:
            raise ConfigError(f"no model is configured for the role {role!r}")
        return self.models[self.roles[role]]

    def require_independent(self, roles: Iterable[str]) -> None:
        """Every one of ``roles`` must be a different family; otherwise nothing runs."""
        seen: dict[str, str] = {}
        for role in roles:
            family = self.model_for(role).family
            if family in seen:
                raise ConfigError(f"{seen[family]} and {role} are both {family} models: work and its checks must "
                                  "come from different families")
            seen[family] = role


def parse_config(data: Mapping[str, Any]) -> WorkflowConfig:
    if data.get("schema_version") != 1:
        raise ConfigError("schema_version must be 1")
    models: dict[str, ModelSpec] = {}
    for name, raw in (data.get("models") or {}).items():
        family = raw.get("family")
        if family not in FAMILY_NAMES:
            raise ConfigError(f"{name}: family must be one of {', '.join(sorted(FAMILY_NAMES))}")
        if not FAMILY_NAMES[family].match(name):
            raise ConfigError(f"{name} is not the name of a model of the {family} family")
        prices = raw.get("usd_per_mtok") or {}
        missing = [k for k in PRICE_KEYS if not isinstance(prices.get(k), (int, float)) or prices[k] < 0]
        if missing:
            raise ConfigError(f"{name}: usd_per_mtok needs {', '.join(missing)}; without prices the limit cannot hold")
        effort = raw.get("effort", "medium")
        if effort not in EFFORTS:
            raise ConfigError(f"{name}: effort must be one of {', '.join(EFFORTS)}")
        if not raw.get("key"):
            raise ConfigError(f"{name}: key must name the entry that holds the API key")
        models[name] = ModelSpec(name, family, raw["key"], {k: float(prices[k]) for k in PRICE_KEYS}, effort,
                                 int(raw.get("max_output_tokens", 16000)),
                                 raw.get("tier", "free" if family == "google" else "paid"))
    roles = dict(data.get("roles") or {})
    unknown = sorted({m for m in roles.values() if m not in models})
    if unknown:
        raise ConfigError(f"roles name models that are not described: {', '.join(unknown)}")
    limits = data.get("limits") or {}
    per_run, per_month = limits.get("usd_per_run"), limits.get("usd_per_month")
    if not all(isinstance(x, (int, float)) and x > 0 for x in (per_run, per_month)):
        raise ConfigError("limits.usd_per_run and limits.usd_per_month must be set")
    rounds = limits.get("rework_rounds", 2)
    if not isinstance(rounds, int) or not 0 <= rounds <= 5:
        raise ConfigError("limits.rework_rounds must be 0 to 5")
    config = WorkflowConfig(models, roles, float(per_run), float(per_month), rounds,
                            {k: v for k, v in data.items() if k not in ("schema_version", "models", "roles", "limits")})
    if {"worker", "reviewer"} <= roles.keys():
        config.require_independent(("worker", "reviewer"))
    return config


def load_config(root: Path | str) -> WorkflowConfig:
    path = Path(root) / CONFIG_PATH
    if not path.is_file():
        raise ConfigError(f"no {CONFIG_PATH} under {root}")
    try:
        return parse_config(json.loads(path.read_text(encoding="utf-8")))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{CONFIG_PATH} is not valid JSON: {exc}") from None


class Keyring:
    """API keys by entry name, from the environment, then the instance's ``.env``. Never printed or logged."""

    def __init__(self, root: Path | str, environ: Optional[Mapping[str, str]] = None):
        self._environ = os.environ if environ is None else environ
        self._file: dict[str, str] = {}
        path = Path(root) / ".env"
        if path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                match = re.match(r"\s*(?:export\s+)?([A-Za-z_][\w.-]*)\s*=\s*(.*?)\s*$", line)
                if match:
                    self._file[match.group(1)] = match.group(2).strip("\"'")

    def __repr__(self) -> str:
        return f"Keyring({len(self._file)} entries)"

    def get(self, name: str) -> str:
        value = self._environ.get(name) or self._file.get(name) or ""
        if not value:
            raise ConfigError(f"the key entry {name!r} is missing or empty")
        return value
