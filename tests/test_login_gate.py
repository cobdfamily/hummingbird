"""The sign-in gate on its own: free failures, doubling waits, what a success clears, the
concurrency cap, and that a refused check never reaches the library. Time is a fake clock;
only the busy test waits, for a 50 ms slot timeout."""

from __future__ import annotations

import asyncio

import pytest

from hummingbird.login_gate import (
    BUSY_RETRY_AFTER_SECONDS,
    FIRST_WAIT_SECONDS,
    FORGET_AFTER_SECONDS,
    MAX_WAIT_SECONDS,
    LoginGate,
    LoginRefused,
    StrikeKind,
    wait_after,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeLibrary:
    """Accepts one password and counts every check that reaches it."""

    def __init__(self, password: str = "right") -> None:
        self.password = password
        self.calls = 0

    def attempt(self, password: str):
        async def run():
            self.calls += 1
            return "ok" if password == self.password else None
        return run


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def gate(clock) -> LoginGate:
    return LoginGate(clock=clock)


async def _fail(gate: LoginGate, library: FakeLibrary, user: str, client: str | None, times: int) -> None:
    for _ in range(times):
        assert await gate.check(user, client, library.attempt("wrong")) is None


# ---------------------------------------------------------------------------
# wait_after
# ---------------------------------------------------------------------------


def test_no_wait_within_the_free_allowance():
    free = StrikeKind.USERNAME.free_failures
    for failures in range(1, free + 1):
        assert wait_after(failures, StrikeKind.USERNAME) == 0.0


def test_wait_doubles_past_the_allowance_and_stops_at_the_cap():
    free = StrikeKind.USERNAME.free_failures
    assert wait_after(free + 1, StrikeKind.USERNAME) == FIRST_WAIT_SECONDS
    assert wait_after(free + 2, StrikeKind.USERNAME) == FIRST_WAIT_SECONDS * 2
    assert wait_after(free + 3, StrikeKind.USERNAME) == FIRST_WAIT_SECONDS * 4
    assert wait_after(free + 50, StrikeKind.USERNAME) == MAX_WAIT_SECONDS


def test_a_client_address_gets_more_free_failures_than_a_username():
    assert StrikeKind.CLIENT.free_failures > StrikeKind.USERNAME.free_failures


# ---------------------------------------------------------------------------
# Failures per username
# ---------------------------------------------------------------------------


async def test_username_waits_after_its_free_failures(gate):
    library = FakeLibrary()
    free = StrikeKind.USERNAME.free_failures
    await _fail(gate, library, "alice@example.ca", None, free + 1)
    calls_before = library.calls

    with pytest.raises(LoginRefused) as refused:
        await gate.check("alice@example.ca", None, library.attempt("right"))

    assert refused.value.status_code == 429
    assert refused.value.headers["Retry-After"] == str(int(FIRST_WAIT_SECONDS))
    # Refused before it reached the library
    assert library.calls == calls_before


async def test_retry_after_counts_down_with_the_clock(gate, clock):
    library = FakeLibrary()
    await _fail(gate, library, "alice", None, StrikeKind.USERNAME.free_failures + 1)
    clock.now += 10

    with pytest.raises(LoginRefused) as refused:
        await gate.check("alice", None, library.attempt("right"))

    assert refused.value.retry_after_seconds == int(FIRST_WAIT_SECONDS) - 10


async def test_check_runs_again_once_the_wait_is_over(gate, clock):
    library = FakeLibrary()
    await _fail(gate, library, "alice", None, StrikeKind.USERNAME.free_failures + 1)
    clock.now += FIRST_WAIT_SECONDS

    assert await gate.check("alice", None, library.attempt("right")) == "ok"


async def test_the_next_failure_doubles_the_wait(gate, clock):
    library = FakeLibrary()
    await _fail(gate, library, "alice", None, StrikeKind.USERNAME.free_failures + 1)
    clock.now += FIRST_WAIT_SECONDS
    await _fail(gate, library, "alice", None, 1)

    with pytest.raises(LoginRefused) as refused:
        await gate.check("alice", None, library.attempt("right"))

    assert refused.value.retry_after_seconds == int(FIRST_WAIT_SECONDS * 2)


async def test_case_and_spaces_in_a_username_share_one_count(gate):
    library = FakeLibrary()
    free = StrikeKind.USERNAME.free_failures
    await _fail(gate, library, "Alice@Example.ca ", None, free)
    await _fail(gate, library, "alice@example.ca", None, 1)

    with pytest.raises(LoginRefused):
        await gate.check("ALICE@example.ca", None, library.attempt("right"))


async def test_other_usernames_are_not_held_up(gate):
    library = FakeLibrary()
    await _fail(gate, library, "alice", None, StrikeKind.USERNAME.free_failures + 1)

    assert await gate.check("bob", None, library.attempt("right")) == "ok"


async def test_a_success_clears_the_usernames_failures(gate):
    library = FakeLibrary()
    free = StrikeKind.USERNAME.free_failures
    await _fail(gate, library, "alice", None, free)
    assert await gate.check("alice", None, library.attempt("right")) == "ok"

    # A fresh allowance: this many more failures still don't make it wait
    await _fail(gate, library, "alice", None, free)
    assert await gate.check("alice", None, library.attempt("right")) == "ok"


async def test_failures_are_forgotten_after_a_quiet_hour(gate, clock):
    library = FakeLibrary()
    free = StrikeKind.USERNAME.free_failures
    await _fail(gate, library, "alice", None, free)
    clock.now += FORGET_AFTER_SECONDS + 1

    # Counting starts again, so one more failure is still free
    await _fail(gate, library, "alice", None, 1)
    assert await gate.check("alice", None, library.attempt("right")) == "ok"


# ---------------------------------------------------------------------------
# Failures per client address
# ---------------------------------------------------------------------------


async def test_an_address_spraying_usernames_waits(gate):
    library = FakeLibrary()
    free = StrikeKind.CLIENT.free_failures
    for number in range(free + 1):
        await _fail(gate, library, f"user{number}", "203.0.113.9", 1)

    with pytest.raises(LoginRefused) as refused:
        await gate.check("someone-new", "203.0.113.9", library.attempt("right"))
    assert refused.value.status_code == 429


async def test_a_success_does_not_clear_the_addresses_failures(gate):
    library = FakeLibrary()
    free = StrikeKind.CLIENT.free_failures
    for number in range(free):
        await _fail(gate, library, f"user{number}", "203.0.113.9", 1)
    # The attacker's own account, signed in from the same address
    assert await gate.check("mine", "203.0.113.9", library.attempt("right")) == "ok"
    await _fail(gate, library, "victim", "203.0.113.9", 1)

    with pytest.raises(LoginRefused):
        await gate.check("victim", "203.0.113.9", library.attempt("right"))


async def test_other_addresses_are_not_held_up(gate):
    library = FakeLibrary()
    for number in range(StrikeKind.CLIENT.free_failures + 1):
        await _fail(gate, library, f"user{number}", "203.0.113.9", 1)

    assert await gate.check("bob", "198.51.100.7", library.attempt("right")) == "ok"


# ---------------------------------------------------------------------------
# Library trouble
# ---------------------------------------------------------------------------


async def test_a_library_error_is_not_counted_as_a_failure(gate):
    library = FakeLibrary()

    async def unreachable():
        raise ConnectionError("nnels.ca timed out")

    for _ in range(StrikeKind.USERNAME.free_failures + 1):
        with pytest.raises(ConnectionError):
            await gate.check("alice", None, unreachable)

    assert await gate.check("alice", None, library.attempt("right")) == "ok"


# ---------------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------------


async def test_a_check_that_cant_get_a_slot_is_refused_as_busy(clock):
    gate = LoginGate(max_concurrent=1, slot_wait_seconds=0.05, clock=clock)
    release = asyncio.Event()

    async def slow():
        await release.wait()
        return "ok"

    first = asyncio.create_task(gate.check("alice", None, slow))
    await asyncio.sleep(0)
    library = FakeLibrary()
    try:
        with pytest.raises(LoginRefused) as refused:
            await gate.check("bob", None, library.attempt("right"))
    finally:
        release.set()
        await first

    assert refused.value.status_code == 503
    assert refused.value.headers["Retry-After"] == str(BUSY_RETRY_AFTER_SECONDS)
    assert library.calls == 0


async def test_a_slot_is_given_back_after_every_outcome(clock):
    gate = LoginGate(max_concurrent=1, slot_wait_seconds=0.05, clock=clock)
    library = FakeLibrary()

    async def broken():
        raise ConnectionError("down")

    with pytest.raises(ConnectionError):
        await gate.check("alice", None, broken)
    assert await gate.check("alice", None, library.attempt("wrong")) is None
    assert await gate.check("alice", None, library.attempt("right")) == "ok"


async def test_a_check_queued_behind_a_failure_for_the_same_name_is_refused(clock):
    gate = LoginGate(max_concurrent=1, slot_wait_seconds=5, clock=clock)
    library = FakeLibrary()
    await _fail(gate, library, "alice", None, StrikeKind.USERNAME.free_failures)
    release = asyncio.Event()

    async def slow_wrong():
        await release.wait()
        return None

    # The first holds the slot and is about to fail past the allowance
    first = asyncio.create_task(gate.check("alice", None, slow_wrong))
    await asyncio.sleep(0)
    # The second passed the door before that failure, and is waiting for the slot
    second = asyncio.create_task(gate.check("alice", None, library.attempt("right")))
    await asyncio.sleep(0)
    calls_before = library.calls
    release.set()

    assert await first is None
    with pytest.raises(LoginRefused):
        await second
    assert library.calls == calls_before


async def test_a_waiting_name_is_refused_at_once_without_queueing_for_a_slot(clock):
    gate = LoginGate(max_concurrent=1, slot_wait_seconds=0.05, clock=clock)
    library = FakeLibrary()
    await _fail(gate, library, "alice", None, StrikeKind.USERNAME.free_failures + 1)
    release = asyncio.Event()

    async def slow():
        await release.wait()
        return "ok"

    # Someone else holds the only slot
    first = asyncio.create_task(gate.check("bob", None, slow))
    await asyncio.sleep(0)
    try:
        with pytest.raises(LoginRefused) as refused:
            await gate.check("alice", None, library.attempt("right"))
    finally:
        release.set()
        await first

    # Told to wait out its failures, not that the server is busy
    assert refused.value.status_code == 429


# ---------------------------------------------------------------------------
# The line for a slot
# ---------------------------------------------------------------------------


async def _hold_the_only_slot(gate: LoginGate):
    """Starts a check that holds the gate's only slot until the returned event is set."""
    release = asyncio.Event()

    async def slow():
        await release.wait()
        return "ok"

    holder = asyncio.create_task(gate.check("holder", None, slow))
    await asyncio.sleep(0)
    return holder, release


async def test_a_full_line_is_refused_as_busy_at_once(clock):
    gate = LoginGate(max_concurrent=1, max_waiting=1, slot_wait_seconds=5, clock=clock)
    holder, release = await _hold_the_only_slot(gate)
    library = FakeLibrary()
    waiter = asyncio.create_task(gate.check("first-in-line", None, library.attempt("right")))
    await asyncio.sleep(0)

    try:
        # Refused because the line is full, not after waiting out the 5 s
        with pytest.raises(LoginRefused) as refused:
            await asyncio.wait_for(gate.check("second-in-line", None, library.attempt("right")), timeout=1)
        assert refused.value.status_code == 503
    finally:
        release.set()
        await holder

    assert await waiter == "ok"
    assert library.calls == 1


async def test_a_waiter_that_times_out_gives_up_its_place_in_line(clock):
    gate = LoginGate(max_concurrent=1, max_waiting=1, slot_wait_seconds=0.05, clock=clock)
    holder, release = await _hold_the_only_slot(gate)
    library = FakeLibrary()

    with pytest.raises(LoginRefused):
        await gate.check("timed-out", None, library.attempt("right"))
    # The line has room again: this one waits for the slot instead of being refused at once
    gate._slot_wait_seconds = 5
    waiter = asyncio.create_task(gate.check("next", None, library.attempt("right")))
    await asyncio.sleep(0)
    release.set()
    await holder

    assert await waiter == "ok"


async def test_a_waiter_that_is_cancelled_gives_up_its_place_in_line(clock):
    gate = LoginGate(max_concurrent=1, max_waiting=1, slot_wait_seconds=5, clock=clock)
    holder, release = await _hold_the_only_slot(gate)
    library = FakeLibrary()
    gone = asyncio.create_task(gate.check("hung-up", None, library.attempt("right")))
    await asyncio.sleep(0)
    gone.cancel()
    with pytest.raises(asyncio.CancelledError):
        await gone

    waiter = asyncio.create_task(gate.check("next", None, library.attempt("right")))
    await asyncio.sleep(0)
    release.set()
    await holder

    assert await waiter == "ok"


def test_a_very_long_run_of_failures_stays_at_the_cap():
    """Thousands of failures kept alive by the hour-long memory mustn't
    overflow the float the wait is worked out in."""
    assert wait_after(2000, StrikeKind.USERNAME) == MAX_WAIT_SECONDS
    assert wait_after(10**6, StrikeKind.CLIENT) == MAX_WAIT_SECONDS
