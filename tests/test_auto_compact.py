import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
from claude_status.features import REGISTRY, run_enabled
import json

from claude_status.features.auto_compact import (
    PAUSE_REQUEST, PING, RESUME, AutoCompact, AutoCompactSettings, maybe_compact, maybe_pause_compact,
)
from claude_status.features.base import Context, Feature, Settings

TMUX = {"TMUX_PANE": "%1"}
SETTINGS = AutoCompactSettings(enabled=True, tokens=100_000, within=90)


def ctx(tmp_path, **overrides):
    fields = dict(
        session_id="sess-1", total_in=120_000, ctx_size=1_000_000, cache_remaining=60, tool_in_flight=False,
        background_tasks=False, awaiting_response=False, last_prompt="hi", last_compaction=None, env=TMUX,
        now=1_000_000.0, state_dir=tmp_path,
    )
    return Context(**{**fields, **overrides})


def fire(tmp_path, settings=SETTINGS, typed=False, **overrides):
    spawned = []
    fired = maybe_compact(ctx(tmp_path, **overrides), settings, _spawn=spawned.append, _has_input=lambda env: typed)
    return fired, spawned


def test_fires_and_spawns_terminal_command(tmp_path):
    fired, spawned = fire(tmp_path)
    assert fired
    assert spawned == [["tmux", "send-keys", "-t", "%1", "-l", "/compact", ";", "run-shell", "sleep 0.5", ";",
                        "send-keys", "-t", "%1", "Enter"]]


def typed(spawned):
    return [cmd[5] for cmd in spawned]


def test_token_threshold_picks_compact_or_ping(tmp_path):
    assert typed(fire(tmp_path, session_id="a", total_in=100_000)[1]) == ["/compact"]
    assert typed(fire(tmp_path, session_id="b", total_in=99_999)[1]) == [PING]


def test_window_boundaries(tmp_path):
    assert fire(tmp_path, cache_remaining=90)[0]
    assert not fire(tmp_path, cache_remaining=91)[0]
    assert fire(tmp_path, cache_remaining=1)[0]


def test_never_when_cache_expired_or_unknown(tmp_path):
    assert not fire(tmp_path, cache_remaining=0)[0]
    assert not fire(tmp_path, cache_remaining=None)[0]


def test_not_while_tool_in_flight(tmp_path):
    assert not fire(tmp_path, tool_in_flight=True)[0]


def test_not_while_a_request_awaits_its_reply(tmp_path):
    assert not fire(tmp_path, awaiting_response=True)[0]
    assert not fire(tmp_path, awaiting_response=True, total_in=50_000)[0]
    assert not list(tmp_path.iterdir())


def test_pings_instead_of_compact_while_background_tasks_run(tmp_path):
    fired, spawned = fire(tmp_path, background_tasks=True)
    assert fired and typed(spawned) == [PING]
    assert (tmp_path / "claude-compact-sess-1").exists()
    assert not (tmp_path / "claude-keepwarm-sess-1").exists()


def test_busy_pings_ignore_keep_warm_minutes(tmp_path):
    for keep_warm in (0, 5):
        settings = AutoCompactSettings(enabled=True, tokens=100_000, within=90, keep_warm_minutes=keep_warm)
        for minute in range(0, 120, 5):
            fired, spawned = fire(tmp_path, settings, session_id=f"s{keep_warm}", background_tasks=True,
                                  last_prompt=PING, now=1_000_000.0 + 60 * minute)
            assert fired and typed(spawned) == [PING]


def test_compacts_once_background_tasks_finish(tmp_path):
    assert typed(fire(tmp_path, background_tasks=True)[1]) == [PING]
    assert typed(fire(tmp_path, last_prompt=PING, now=1_000_300.0)[1]) == ["/compact"]


def test_keep_warm_pings_still_run_below_tokens_while_background_tasks_run(tmp_path):
    assert typed(fire(tmp_path, background_tasks=True, total_in=50_000)[1]) == [PING]
    assert (tmp_path / "claude-keepwarm-sess-1").exists()


def test_not_while_user_is_typing_and_retries_later(tmp_path):
    fired, spawned = fire(tmp_path, typed=True)
    assert not fired and spawned == []
    assert not list(tmp_path.iterdir())
    assert fire(tmp_path, cache_remaining=55, now=1_000_005.0)[0]


def test_needs_session_id_and_known_terminal(tmp_path):
    assert not fire(tmp_path, session_id="")[0]
    assert not fire(tmp_path, env={})[0]
    assert not list(tmp_path.iterdir())


def test_once_per_cache_expiry(tmp_path):
    assert fire(tmp_path, cache_remaining=60, now=1_000_000.0)[0]
    # later ticks of the same idle period, expiry estimate jittering by a second
    assert not fire(tmp_path, cache_remaining=55, now=1_000_005.0)[0]
    assert not fire(tmp_path, cache_remaining=29, now=1_000_032.0)[0]


def test_fires_again_for_a_new_cache_expiry(tmp_path):
    assert fire(tmp_path, cache_remaining=60, now=1_000_000.0)[0]
    assert fire(tmp_path, cache_remaining=60, now=1_000_000.0 + 3600)[0]


def test_sessions_are_independent(tmp_path):
    assert fire(tmp_path, session_id="a")[0]
    assert fire(tmp_path, session_id="b")[0]


def test_unwritable_marker_means_no_spawn(tmp_path):
    fired, spawned = fire(tmp_path / "missing-dir")
    assert not fired and spawned == []


BELOW = dict(total_in=50_000)


def ping_window(tmp_path, minute, settings=SETTINGS, **overrides):
    """Fire in the window whose cache expires `minute` minutes after the first one."""
    return fire(tmp_path, settings, now=1_000_000.0 + 60 * minute, **{**BELOW, **overrides})


def test_pings_stop_after_keep_warm_minutes(tmp_path):
    settings = AutoCompactSettings(enabled=True, tokens=100_000, within=90, keep_warm_minutes=20)
    assert ping_window(tmp_path, 0, settings, last_prompt="real question")[0]
    for minute in (5, 10, 15):
        assert ping_window(tmp_path, minute, settings, last_prompt=PING)[0]
    assert not ping_window(tmp_path, 20, settings, last_prompt=PING)[0]
    assert not ping_window(tmp_path, 25, settings, last_prompt=PING)[0]


def test_another_prompt_starts_a_new_streak(tmp_path):
    settings = AutoCompactSettings(enabled=True, tokens=100_000, within=90, keep_warm_minutes=5)
    assert ping_window(tmp_path, 0, settings)[0]
    assert not ping_window(tmp_path, 5, settings, last_prompt=PING)[0]
    assert ping_window(tmp_path, 10, settings, last_prompt="hi again")[0]
    assert ping_window(tmp_path, 15, settings, last_prompt=None)[0]


def test_lost_streak_state_starts_a_new_streak(tmp_path):
    settings = AutoCompactSettings(enabled=True, tokens=100_000, within=90, keep_warm_minutes=5)
    assert ping_window(tmp_path, 0, settings, last_prompt=PING)[0]
    (tmp_path / "claude-keepwarm-sess-1").unlink()
    assert ping_window(tmp_path, 5, settings, last_prompt=PING)[0]


def test_keep_warm_zero_disables_pings(tmp_path):
    settings = AutoCompactSettings(enabled=True, tokens=100_000, within=90, keep_warm_minutes=0)
    fired, spawned = ping_window(tmp_path, 0, settings)
    assert not fired and spawned == []
    assert not list(tmp_path.iterdir())


def test_ping_once_per_cache_expiry_and_not_while_typing(tmp_path):
    assert not fire(tmp_path, typed=True, **BELOW)[0]
    assert not list(tmp_path.iterdir())
    assert fire(tmp_path, **BELOW)[0]
    assert not fire(tmp_path, cache_remaining=55, now=1_000_005.0, **BELOW)[0]


def test_no_ping_below_keep_warm_min_tokens(tmp_path):
    settings = AutoCompactSettings(enabled=True, tokens=100_000, within=90, keep_warm_min_tokens=10_000)
    fired, spawned = fire(tmp_path, settings, total_in=9_999)
    assert not fired and spawned == []
    assert not list(tmp_path.iterdir())
    assert typed(fire(tmp_path, settings, total_in=10_000)[1]) == [PING]


def test_compact_does_not_count_towards_the_streak(tmp_path):
    assert fire(tmp_path)[0]
    assert not (tmp_path / "claude-keepwarm-sess-1").exists()


def test_feature_registered_and_default_off():
    assert isinstance(REGISTRY["auto_compact"], AutoCompact)
    assert AutoCompactSettings().enabled is False


def test_run_enabled_skips_disabled_features(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(AutoCompact, "run", lambda self, c, s: calls.append(s))
    run_enabled({"auto_compact": AutoCompactSettings(enabled=False)}, ctx(tmp_path))
    assert calls == []
    run_enabled({"auto_compact": SETTINGS}, ctx(tmp_path))
    assert calls == [SETTINGS]


def test_run_enabled_isolates_failures(tmp_path, monkeypatch, capsys):
    class Boom(Feature):
        name = "boom"
        Settings = Settings

        def run(self, c, s):
            raise RuntimeError("kaput")

    seen = []

    class Fine(Feature):
        name = "fine"
        Settings = Settings

        def run(self, c, s):
            seen.append(c)

    monkeypatch.setattr("claude_status.features.REGISTRY", {"boom": Boom(), "fine": Fine()})
    run_enabled({"boom": Settings(enabled=True), "fine": Settings(enabled=True)}, ctx(tmp_path))
    assert len(seen) == 1
    assert "kaput" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# maybe_pause_compact
# ---------------------------------------------------------------------------

HALF = dict(total_in=100_000, ctx_size=200_000)
BUSY = dict(HALF, awaiting_response=True)
PAUSE_FILE = "claude-pause-sess-1"


def pause(tmp_path, settings=SETTINGS, typed=False, **overrides):
    spawned = []
    fired = maybe_pause_compact(ctx(tmp_path, **overrides), settings, _spawn=spawned.append,
                                _has_input=lambda env: typed)
    return fired, [cmd[5] for cmd in spawned]


def phase(tmp_path):
    p = tmp_path / PAUSE_FILE
    return json.loads(p.read_text()) if p.exists() else None


def test_busy_at_pause_percent_requests_a_pause_once(tmp_path):
    assert pause(tmp_path, **BUSY) == (True, [PAUSE_REQUEST])
    assert phase(tmp_path) == {"phase": "requested", "at": 1_000_000.0}
    assert pause(tmp_path, **BUSY, now=1_000_005.0) == (False, [])


def test_tool_in_flight_counts_as_busy(tmp_path):
    assert pause(tmp_path, **HALF, tool_in_flight=True) == (True, [PAUSE_REQUEST])


def test_no_pause_request_below_percent_idle_off_or_outside_tmux(tmp_path):
    assert pause(tmp_path, **{**BUSY, "total_in": 99_999}) == (False, [])
    assert pause(tmp_path, **HALF) == (False, [])
    assert pause(tmp_path, AutoCompactSettings(enabled=True, pause_percent=0), **BUSY) == (False, [])
    assert pause(tmp_path, **{**BUSY, "ctx_size": 0}) == (False, [])
    assert pause(tmp_path, **BUSY, env={"ITERM_SESSION_ID": "w0t0p0:ABCD-1234"}) == (False, [])
    assert pause(tmp_path, **BUSY, session_id="") == (False, [])
    assert not list(tmp_path.iterdir())


def test_typed_input_holds_every_step(tmp_path):
    assert pause(tmp_path, typed=True, **BUSY) == (False, [])
    assert phase(tmp_path) is None
    pause(tmp_path, **BUSY)
    assert pause(tmp_path, typed=True, **HALF) == (False, [])
    assert phase(tmp_path)["phase"] == "requested"
    pause(tmp_path, **HALF, now=1_000_010.0)
    assert pause(tmp_path, typed=True, **HALF, last_compaction=1_000_060.0) == (False, [])
    assert phase(tmp_path)["phase"] == "compacting"


def test_unwritable_state_types_nothing(tmp_path):
    assert pause(tmp_path / "missing-dir", **BUSY) == (False, [])


def test_compacts_when_idle_then_resumes_after_compaction(tmp_path):
    pause(tmp_path, **BUSY)
    assert pause(tmp_path, **BUSY, now=1_000_005.0) == (False, [])
    assert pause(tmp_path, **HALF, background_tasks=True, now=1_000_008.0) == (False, [])
    assert pause(tmp_path, **HALF, now=1_000_010.0) == (True, ["/compact"])
    assert phase(tmp_path) == {"phase": "compacting", "at": 1_000_010.0}
    assert pause(tmp_path, **HALF, last_compaction=999_000.0, now=1_000_030.0) == (False, [])
    assert pause(tmp_path, total_in=8_000, ctx_size=200_000, last_compaction=1_000_050.0,
                 now=1_000_055.0) == (True, [RESUME])
    assert phase(tmp_path) is None


def test_manual_compaction_cancels_a_pending_request(tmp_path):
    pause(tmp_path, **BUSY)
    assert pause(tmp_path, total_in=8_000, ctx_size=200_000) == (False, [])
    assert phase(tmp_path) is None


def test_activity_after_compaction_ends_the_flow_without_resume(tmp_path):
    pause(tmp_path, **BUSY)
    pause(tmp_path, **HALF, now=1_000_010.0)
    assert pause(tmp_path, **BUSY, last_compaction=1_000_050.0, now=1_000_100.0) == (False, [])
    assert phase(tmp_path) is None


def test_compaction_that_never_lands_times_out(tmp_path):
    pause(tmp_path, **BUSY)
    pause(tmp_path, **HALF, now=1_000_010.0)
    assert pause(tmp_path, **HALF, now=1_000_010.0 + 15 * 60) == (False, [])
    assert phase(tmp_path) is not None
    assert pause(tmp_path, **HALF, now=1_000_011.0 + 15 * 60) == (False, [])
    assert phase(tmp_path) is None


def test_corrupt_state_is_ignored(tmp_path):
    (tmp_path / PAUSE_FILE).write_text("{not json")
    assert pause(tmp_path, **BUSY) == (True, [PAUSE_REQUEST])


def test_idle_compaction_waits_while_a_pause_flow_runs(tmp_path):
    pause(tmp_path, **BUSY)
    assert not fire(tmp_path)[0]
    (tmp_path / PAUSE_FILE).unlink()
    assert fire(tmp_path)[0]
