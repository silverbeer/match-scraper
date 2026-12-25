"""What the resolver remembers between polls: one JSON file (SB-2315)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

import structlog
from pydantic import BaseModel, Field

logger = structlog.get_logger()

Status = Literal["proposed", "running", "done", "rejected", "failed"]


class Action(BaseModel):
    """The one action a diagnosis proposes."""

    command: str = Field("", description="Exact command; empty when nothing to run")
    kind: Literal["none", "read-only", "dry-run", "writes-prod"] = Field("none")


class Diagnosis(BaseModel):
    what_happened: str = Field(..., description="One or two sentences, with evidence")
    why: str = Field(..., description="Cause, or best hypothesis and how to confirm")
    action: Action = Field(default_factory=Action)
    decider: Literal["agent", "person"] = Field("person")
    question: str = Field("", description="What the person must decide, if anything")
    cost_usd: float = Field(0.0, description="What the model run cost")


class Thread(BaseModel):
    alert_id: str
    status: Status = "proposed"
    diagnosis: Diagnosis | None = None
    seen: str = Field("0", description="Newest reply ts already handled")
    notes: list[str] = Field(default_factory=list, description="The person's steering")
    ticket: str = ""


class ResolverState(BaseModel):
    cursor: str = Field("", description="Newest top-level #sb-alerts ts handled")
    threads: dict[str, Thread] = Field(default_factory=dict, description="By parent ts")

    @classmethod
    def load(cls, path: str | Path) -> ResolverState:
        try:
            return cls.model_validate_json(Path(path).read_text())
        except (OSError, ValueError):
            return cls()

    def save(self, path: str | Path) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Closed threads older than the newest 200 are forgotten.
        if len(self.threads) > 200:
            keep = sorted(self.threads, key=float)[-200:]
            self.threads = {k: self.threads[k] for k in keep}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.model_dump(), indent=1))
        tmp.replace(path)
