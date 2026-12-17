"""The idle window is anchored on the bot's **reply**, not on the user's message.

Why: a turn that spends twenty minutes in tool calls keeps the clock running from the moment the
user spoke, so the sampler comes due *while the agent is still working* and the release queue fills
with proactive rounds that the very next turn interrupts. Observed in production on 2026-12-07:
a user message at 16:15:38, an agent turn that ran until 16:32:49, and a proactive release at
16:22:30 — seven minutes before the bot had said anything at all.

The rule these tests pin down:

* a real user message arms **nothing** — it only opens the window and marks the session as owing a
  reply;
* the window is sampled from the moment the reply actually lands (``transform_llm_output``);
* while the reply is owed, every tick is a no-op: no release, no queue entry;
* a turn that dies without ever producing a reply leaves the session silent — **fail silent, never
  a catch-up send**. There is deliberately no "re-anchor from the transcript" fallback;
* a gateway restart clears the in-flight queue and the reply anchor, and touches no counter.
"""

from __future__ import annotations

import support
from proactive import config as cfg_mod
from proactive import contract as C
from proactive import policy
from proactive.state import SessionState

# 2026-10-16 12:00 in Asia/Shanghai — outside both fixtures' DND windows.
T0 = support.epoch("Asia/Shanghai", 2026, 10, 16, 12, 0)
MINUTE = 60.0

# The production shape: a 5–9 minute window.
LIVE = dict(
    support.CONFIG_A,
    min_idle_seconds=300,
    max_idle_seconds=540,
    window_max_attempts=4,
    window_min_visible=1,
    day_max_silent=4,
    day_max_attempts=50,
)


def _fresh(cfg, now=T0) -> SessionState:
    return SessionState(day=cfg_mod.local_day(now, cfg))


# ── a user message must not start the clock ──────────────────────────────────────────────────


def test_user_message_arms_no_clock():
    """A real user message only marks \"a reply is owed\" — it must not sample a deadline."""
    cfg = support.config(LIVE)
    state = policy.on_user_message(_fresh(cfg), cfg, T0, support.FixedRng(0.0), anchor_at=T0)

    assert state.awaiting_reply is True, "the session owes a reply after a user message"
    assert state.deadline == 0.0, (
        "a user message must not arm the window; the timer starts when the reply lands"
    )


def test_release_is_blocked_until_the_reply_lands():
    """Twenty minutes of ticks between the user message and the reply release nothing."""
    cfg = support.config(LIVE)
    state = policy.on_user_message(_fresh(cfg), cfg, T0, support.FixedRng(0.0), anchor_at=T0)

    for offset in range(0, 20 * 60 + 1, 30):
        state, action, reason = policy.evaluate_release(state, cfg, T0 + offset, support.FixedRng(0.0))
        assert action == "skip", f"released at +{offset}s while a reply was still owed"
        assert reason == C.REASON_AWAITING_REPLY
        assert state.pending is None, "a skipped tick must not queue a round"


def test_long_tool_turn_releases_nothing_mid_turn():
    """The production case: 16:15:38 user message, 17 minutes of work, reply at 16:32:49."""
    cfg = support.config(LIVE)
    state = policy.on_user_message(_fresh(cfg), cfg, T0, support.FixedRng(0.0), anchor_at=T0)

    for offset in range(0, 17 * 60 + 1, 30):
        state, action, reason = policy.evaluate_release(state, cfg, T0 + offset, support.FixedRng(0.0))
        assert action == "skip" and reason == C.REASON_AWAITING_REPLY

    # 16:32:49 — the bot finally answers.
    spoken_at = T0 + 17 * 60 + 11
    state = policy.on_reply(state, cfg, spoken_at, support.FixedRng(0.0))

    assert state.awaiting_reply is False
    assert state.anchor_at == spoken_at, "the anchor is the moment the bot spoke"
    assert state.deadline == spoken_at + 300, "the window starts when the bot says something"

    # Nothing fires one second before the sampled deadline; the release lands exactly on it.
    _, action, _ = policy.evaluate_release(state, cfg, state.deadline - 1, support.FixedRng(0.0))
    assert action == "skip"
    state, action, _ = policy.evaluate_release(state, cfg, state.deadline, support.FixedRng(0.0))
    assert action == "allow"


# ── a turn that never answers must fail silent ────────────────────────────────────────────────


def test_no_reply_means_silence_never_a_catch_up_send():
    """If the reply never lands the session stays quiet for good — by design, no fallback."""
    cfg = support.config(LIVE)
    state = policy.on_user_message(_fresh(cfg), cfg, T0, support.FixedRng(0.0), anchor_at=T0)

    # A full day of ticks, well past DND and past any plausible idle window.
    for offset in range(0, 24 * 3600 + 1, 30):
        state, action, _ = policy.evaluate_release(state, cfg, T0 + offset, support.FixedRng(0.0))
        assert action == "skip", f"a round was released at +{offset}s with no reply ever delivered"
        assert state.pending is None


# ── restart: clear the queue and the anchor, keep the books ──────────────────────────────────


def test_startup_clears_the_queue_and_the_anchor_only():
    """A restart voids the in-flight ticket and re-anchors; every counter survives it."""
    cfg = support.config(LIVE)
    state = _fresh(cfg)
    state.attempt_count = 15
    state.visible_count = 15
    state.silent_count = 2
    state.attempt_since_user = 3
    state.visible_since_user = 1
    state.last_user_at = T0
    state.anchor_at = T0
    state.deadline = T0 + 300
    state.awaiting_reply = True
    state.pending = {"released_at": T0 + 10, "session_id": "s-1"}

    restarted = policy.on_startup(state, cfg, T0 + 600, support.FixedRng(0.0))

    assert restarted.pending is None, "the in-flight release died with the process"
    assert restarted.awaiting_reply is False, "a restart is a clean idle start"
    assert restarted.anchor_at == T0 + 600
    assert restarted.deadline == T0 + 600 + 300, "a restart must not fire on a stale deadline"

    assert restarted.attempt_count == 15, "the day's books survive a restart"
    assert restarted.visible_count == 15
    assert restarted.silent_count == 2
    assert restarted.attempt_since_user == 3
    assert restarted.visible_since_user == 1
    assert restarted.last_user_at == T0, "the last user message time is not the reply anchor"


# ── persistence compatibility ────────────────────────────────────────────────────────────────


def test_state_persisted_before_the_field_existed_still_loads():
    """Old blobs have no ``awaiting_reply``: they must load as "no reply owed", not be dropped."""
    legacy = {
        "anchor_at": T0,
        "deadline": T0 + 300,
        "day": "2026-10-16",
        "status": C.STATUS_ACTIVE,
        "last_user_at": T0,
        "last_release_at": 0.0,
        "dnd_hold": False,
        "dnd_blocked_at": 0.0,
        "pending": None,
        "attempt_count": 0,
        "visible_count": 0,
        "silent_count": 0,
        "visible_since_user": 0,
        "attempt_since_user": 0,
    }

    restored = SessionState.from_dict(legacy)

    assert restored is not None, "a pre-existing session must not be treated as unconfigured"
    assert restored.awaiting_reply is False
    assert restored.deadline == T0 + 300
