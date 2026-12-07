"""The Doctor's per-attempt model policy, as edited from the console.

Stored in ``runtime_state {_id: "model_policy"}``; the Doctor reads it for
every claimed task (spider_doctor.model_policy, ADR-008). Precedence there:
attempt ``rules`` over weighted ``split`` over ``default_model`` over the
Doctor's configured Codex model. ``budget_fallback_model`` replaces a
Codex-routed choice while the subscription budget gate defers.

The Doctor tolerates malformed documents; validating here keeps an operator
typo from silently degrading to the default.
"""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Broker model names: provider/model:tag style, no whitespace.
_MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$")


def _model_name(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if not _MODEL_NAME.fullmatch(value):
        raise ValueError(f"invalid model name {value!r}")
    return value


class AttemptRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    attempt: int = Field(ge=1, le=100)
    model: str

    @field_validator("model")
    @classmethod
    def _check_model(cls, value: str) -> str:
        return _model_name(value) or ""


class SplitPart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str
    weight: int = Field(ge=1, le=1000)

    @field_validator("model")
    @classmethod
    def _check_model(cls, value: str) -> str:
        return _model_name(value) or ""


class ModelPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rules: list[AttemptRule] = Field(default_factory=list, max_length=20)
    split: list[SplitPart] = Field(default_factory=list, max_length=20)
    default_model: str | None = None
    budget_fallback_model: str | None = None

    @field_validator("default_model", "budget_fallback_model", mode="before")
    @classmethod
    def _blank_is_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("default_model", "budget_fallback_model")
    @classmethod
    def _check_model(cls, value: str | None) -> str | None:
        return _model_name(value)

    @model_validator(mode="after")
    def _no_duplicates(self) -> ModelPolicy:
        attempts = [rule.attempt for rule in self.rules]
        if len(attempts) != len(set(attempts)):
            raise ValueError("a rule for the same attempt is given twice")
        models = [part.model for part in self.split]
        if len(models) != len(set(models)):
            raise ValueError("a split model is given twice")
        self.rules = sorted(self.rules, key=lambda rule: rule.attempt)
        return self

    def document(self) -> dict:
        return self.model_dump(mode="json")
