import json
import pathlib
from contextlib import suppress
from dataclasses import dataclass

from claude_status import terminal
from claude_status.features.base import Context, Feature, Settings

_SAME_EXPIRY_TOLERANCE = 5
PING = "Cache keep-alive ping, not a request. Ignore it and reply only: ok"
PAUSE_REQUEST = ("Context compaction is needed. Finish the step you are on, then stop and wait without starting "
                 "the next one. I'll run /compact and then ask you to resume.")
RESUME = "Compaction is done. Please resume."
_COMPACT_TIMEOUT = 15 * 60


@dataclass(frozen=True)
class AutoCompactSettings(Settings):
    tokens: int = 150_000
    within: int = 30
    keep_warm_minutes: int = 60
    keep_warm_min_tokens: int = 10_000
    pause_percent: int = 50


def _already_fired(marker: pathlib.Path, expiry: int) -> bool:
    try:
        return abs(int(marker.read_text()) - expiry) <= _SAME_EXPIRY_TOLERANCE
    except (OSError, ValueError):
        return False


def _read_streak_start(path: pathlib.Path) -> int | None:
    try:
        return int(path.read_text())
    except (OSError, ValueError):
        return None


def _pause_file(ctx: Context) -> pathlib.Path:
    return ctx.state_dir / f"claude-pause-{ctx.session_id}"


def _read_pause(path: pathlib.Path) -> dict | None:
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    if (isinstance(state, dict) and state.get("phase") in ("requested", "compacting")
            and isinstance(state.get("at"), (int, float))):
        return state
    return None


def _clear(path: pathlib.Path) -> None:
    with suppress(OSError):
        path.unlink(missing_ok=True)


def maybe_pause_compact(ctx: Context, settings: AutoCompactSettings, *, _spawn=terminal.spawn_detached,
                        _has_input=terminal.has_typed_input) -> bool:
    """While the model is busy and the context is at or above `pause_percent` of the window, type
    `PAUSE_REQUEST`, once per such context; when the model is next idle, /compact; when that compaction
    lands, `RESUME`. True when a step typed something.

    tmux only: every step needs an empty input box, which also holds it back while a permission dialog
    is open. A compaction by hand before /compact is typed cancels the flow; any activity after the
    compaction lands, or no compaction within `_COMPACT_TIMEOUT`, ends it without `RESUME`.
    """
    if not ctx.session_id or not ctx.env.get("TMUX_PANE"):
        return False
    path = _pause_file(ctx)
    state = _read_pause(path)
    busy = ctx.awaiting_response or ctx.tool_in_flight
    full = (settings.pause_percent > 0 and ctx.ctx_size > 0
            and ctx.total_in * 100 >= ctx.ctx_size * settings.pause_percent)
    if state is None:
        if not (full and busy):
            return False
        text, new_state = PAUSE_REQUEST, {"phase": "requested", "at": ctx.now}
    elif state["phase"] == "requested":
        if not full:
            _clear(path)
            return False
        if busy or ctx.background_tasks:
            return False
        text, new_state = "/compact", {"phase": "compacting", "at": ctx.now}
    else:
        if ctx.last_compaction is None or ctx.last_compaction <= state["at"]:
            if ctx.now - state["at"] > _COMPACT_TIMEOUT:
                _clear(path)
            return False
        if busy or ctx.background_tasks:
            _clear(path)
            return False
        text, new_state = RESUME, None
    if _has_input(ctx.env):
        return False
    try:
        if new_state is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(json.dumps(new_state))
    except OSError:
        return False
    _spawn(terminal.type_line(ctx.env, text))
    return True


def maybe_compact(ctx: Context, settings: AutoCompactSettings, *, _spawn=terminal.spawn_detached,
                  _has_input=terminal.has_typed_input) -> bool:
    """Before the prompt cache expires, type /compact into the session's terminal, or `PING` while the
    context is below `tokens` but at least `keep_warm_min_tokens`. At most one of them per cache expiry.

    Pings in a row keep the cache warm for about `keep_warm_minutes` past the expiry the first of them
    extended (0 = no pings); the streak continues only while the last prompt in the transcript is `PING`,
    so any other prompt starts a new one.
    While background subagents or shells run, a context at or above `tokens` gets `PING` instead of
    /compact, with no `keep_warm_minutes` limit.
    Skipped while a tool call is in flight (typing Enter could approve a pending permission prompt),
    while a request awaits its reply (the cache countdown only restarts when the reply lands),
    while text is typed in the input box, and while `maybe_pause_compact` is under way. A tick skipped
    for typed text leaves no marker, so a later tick of the same window can still fire.
    """
    remaining = ctx.cache_remaining
    if (not ctx.session_id or ctx.tool_in_flight or ctx.awaiting_response or remaining is None
            or not 0 < remaining <= settings.within or _pause_file(ctx).exists()):
        return False
    expiry = int(ctx.now + remaining)
    streak_file = ctx.state_dir / f"claude-keepwarm-{ctx.session_id}"
    streak_start = None
    if ctx.total_in >= settings.tokens:
        text = PING if ctx.background_tasks else "/compact"
    elif ctx.total_in < settings.keep_warm_min_tokens:
        return False
    else:
        streak_start = _read_streak_start(streak_file) if ctx.last_prompt == PING else None
        streak_start = expiry if streak_start is None else streak_start
        if expiry - streak_start >= settings.keep_warm_minutes * 60:
            return False
        text = PING
    cmd = terminal.type_line(ctx.env, text)
    if cmd is None:
        return False
    marker = ctx.state_dir / f"claude-compact-{ctx.session_id}"
    if _already_fired(marker, expiry) or _has_input(ctx.env):
        return False
    try:
        marker.write_text(str(expiry))
        if streak_start is not None:
            streak_file.write_text(str(streak_start))
    except OSError:
        return False
    _spawn(cmd)
    return True


class AutoCompact(Feature):
    name = "auto_compact"
    Settings = AutoCompactSettings

    def run(self, ctx: Context, settings: AutoCompactSettings) -> None:
        maybe_pause_compact(ctx, settings) or maybe_compact(ctx, settings)
