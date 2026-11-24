import pathlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import ClassVar


@dataclass(frozen=True)
class Context:
    """Snapshot of one status line tick. Features read the session only through this.

    `last_prompt` is the text of the latest main-thread user prompt, None if unknown.
    `ctx_size` is the context window size in tokens, 0 if unknown.
    `last_compaction` is the epoch time the latest compaction finished, None if none is in the transcript tail.
    """
    session_id: str
    total_in: int
    ctx_size: int
    cache_remaining: int | None
    tool_in_flight: bool
    background_tasks: bool
    awaiting_response: bool
    last_prompt: str | None
    last_compaction: float | None
    env: Mapping[str, str]
    now: float
    state_dir: pathlib.Path


@dataclass(frozen=True)
class Settings:
    """Base for per-feature settings; subclasses add fields, every one with a default."""
    enabled: bool = False


class Feature:
    name: ClassVar[str]
    Settings: ClassVar[type[Settings]]

    def run(self, ctx: Context, settings) -> None:
        raise NotImplementedError
