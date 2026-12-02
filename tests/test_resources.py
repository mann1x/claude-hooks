"""Resource manager: the decision rules, the store on SQLite (real
threads and processes), the CLI, and — with a DSN — the Postgres waiter."""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from claude_hooks.resources.store import parse_iso

from claude_hooks.resources import model
from claude_hooks.resources.model import (
    EXCLUSIVE, QUIET, SHARED, Claim, Item, SpecError, decide, items_conflict,
    parse_item)
from claude_hooks.resources.store import Owner, ResourceStore

REPO = Path(__file__).resolve().parents[1]


def C(seq, *specs, state="waiting", session="s"):
    return Claim(id=f"c{seq}", seq=seq, items=tuple(parse_item(s) for s in specs),
                 state=state, session_id=session)


# ─── rules ──────────────────────────────────────────────────────────────

class TestConflicts:
    @pytest.mark.parametrize("a,b,conflict", [
        ("solidpc/gpu0:s", "solidpc/gpu0:s", False),
        ("solidpc/gpu0:s", "solidpc/gpu0:x", True),
        ("solidpc/gpu0:x", "solidpc/gpu0:x", True),
        ("solidpc/gpu0:x", "solidpc/gpu1:x", False),
        ("solidpc:x", "solidpc/gpu0:s", True),
        ("solidpc:s", "solidpc/gpu0:x", False),
        ("solidpc/gpu0:x", "solidpc:s", False),
        ("solidpc/gpu0:q", "solidpc/gpu1:s", True),
        ("solidpc/gpu0:q", "solidpc:s", True),
        ("solidpc:q", "solidpc/gpu0:s", True),
        ("solidpc:q", "bs2/gpu0:x", False),
        ("solidpc/gpu0:x", "solidpcx/gpu0:x", False),
    ])
    def test_matrix(self, a, b, conflict):
        assert items_conflict(parse_item(a), parse_item(b)) is conflict
        assert items_conflict(parse_item(b), parse_item(a)) is conflict


class TestSpecs:
    def test_defaults_and_aliases(self):
        assert parse_item("SolidPC/GPU0") == Item("solidpc/gpu0", EXCLUSIVE, 1)
        assert parse_item("ollama-cloud:shared:2") == Item(
            "ollama-cloud", SHARED, 2)
        assert parse_item("bs2:q").mode == QUIET

    @pytest.mark.parametrize("bad", ["", "a b", "x:loud", "x:s:0", "x:s:1:2",
                                     "/", "a//b:z"])
    def test_rejects(self, bad):
        with pytest.raises(SpecError):
            parse_item(bad)


class TestDecide:
    def test_shared_coexist_within_capacity(self):
        cap = {"ollama-cloud": 3}
        w = [C(i, "ollama-cloud:s") for i in range(1, 5)]
        got = decide([], w, cap)
        assert [c.seq for c in got] == [1, 2, 3]

    def test_exclusive_waiter_is_not_starved_by_later_shared(self):
        held = [C(1, "gpu0:s", state="granted")]
        w = [C(2, "gpu0:x"), C(3, "gpu0:s")]
        assert decide(held, w, {}) == []

    def test_unrelated_later_claim_passes_a_blocked_one(self):
        held = [C(1, "gpu0:x", state="granted")]
        w = [C(2, "gpu0:x"), C(3, "gpu1:x")]
        assert [c.seq for c in decide(held, w, {})] == [3]

    def test_multi_item_claim_is_all_or_nothing(self):
        held = [C(1, "solidpc/gpu1:x", state="granted")]
        w = [C(2, "solidpc/gpu0:x", "solidpc/gpu1:x")]
        assert decide(held, w, {}) == []
        assert [c.seq for c in decide([], w, {})] == [2]

    def test_quiet_waits_for_the_whole_host(self):
        held = [C(1, "solidpc/gpu1:s", state="granted")]
        assert decide(held, [C(2, "solidpc/gpu0:q")], {}) == []
        assert [c.seq for c in decide(held, [C(2, "bs2/gpu0:q")], {})] == [2]

    def test_two_claims_of_one_session_conflict(self):
        held = [C(1, "gpu0:x", state="granted", session="same")]
        assert decide(held, [C(2, "gpu0:x", session="same")], {}) == []

    def test_covers(self):
        held = C(1, "gpu0:x", "solidpc:s", state="granted")
        assert model.covers(held, [parse_item("gpu0:s")])
        assert not model.covers(held, [parse_item("gpu0:q")])
        assert not model.covers(held, [parse_item("gpu1:x")])
        quiet = C(2, "solidpc/gpu0:q", state="granted")
        assert model.covers(quiet, [parse_item("solidpc/gpu1:x"),
                                    parse_item("solidpc:x")])
        assert not model.covers(quiet, [parse_item("bs2/gpu0:s")])


class TestBackfill:
    """A later claim goes ahead of an earlier waiter only when it is sure
    to be gone before that waiter could start (2026-11-30: a 2-minute
    build sat behind a quiet request that was itself waiting on a shared
    holder)."""
    NOW = 1_000_000.0

    def W(self, seq, *specs, ttl=0, end=None, state="waiting", session=None):
        c = C(seq, *specs, state=state, session=session or f"s{seq}")
        c.ttl_s = ttl
        if end is not None:
            c.extra["end"] = end
        return c

    def decide(self, held, waiting, cap=None):
        return [c.seq for c in decide(held, waiting, cap or {}, now=self.NOW,
                                      end_of=lambda c: c.extra.get("end"))]

    def test_a_short_shared_claim_passes_a_quiet_waiter_blocked_by_a_holder(self):
        romulus = self.W(1, "solidpc:s", state="granted", end=self.NOW + 3600)
        quiet = self.W(2, "solidpc:q", ttl=7200)
        build = self.W(3, "solidpc:s", ttl=600)
        assert self.decide([romulus], [quiet, build]) == [3]

    def test_one_that_would_outlast_the_holder_waits(self):
        romulus = self.W(1, "solidpc:s", state="granted", end=self.NOW + 3600)
        quiet = self.W(2, "solidpc:q")
        build = self.W(3, "solidpc:s", ttl=3601)
        assert self.decide([romulus], [quiet, build]) == []

    def test_no_ttl_keeps_strict_fifo(self):
        romulus = self.W(1, "solidpc:s", state="granted", end=self.NOW + 3600)
        assert self.decide([romulus], [self.W(2, "solidpc:q"),
                                       self.W(3, "solidpc:s")]) == []

    def test_a_holder_with_no_end_lets_any_ttl_pass_but_not_an_unlimited_one(self):
        romulus = self.W(1, "solidpc:s", state="granted")
        quiet = self.W(2, "solidpc:q")
        assert self.decide([romulus], [quiet, self.W(3, "solidpc:s",
                                                     ttl=86400)]) == [3]
        assert self.decide([romulus], [quiet, self.W(3, "solidpc:s")]) == []

    def test_strict_fifo_without_now(self):
        romulus = self.W(1, "solidpc:s", state="granted", end=self.NOW + 3600)
        w = [self.W(2, "solidpc:q"), self.W(3, "solidpc:s", ttl=60)]
        assert decide([romulus], w, {}) == []

    def test_a_waiter_free_to_start_is_never_passed(self):
        quiet = self.W(1, "solidpc:q")
        assert self.decide([], [quiet, self.W(2, "solidpc:s", ttl=60)]) == [1]

    def test_never_past_a_conflicting_holder(self):
        held = self.W(1, "gpu0:x", state="granted", end=self.NOW + 3600)
        assert self.decide([held], [self.W(2, "gpu0:s", ttl=60)]) == []

    def test_the_reservation_follows_an_earlier_waiter(self):
        held = self.W(1, "gpu0:x", state="granted", end=self.NOW + 600)
        a = self.W(2, "gpu0:x", ttl=3600)          # starts at +600
        b = self.W(3, "gpu0:x")                    # no earlier than +600
        c = self.W(4, "gpu0:s", ttl=500)           # gone by +500: passes both
        assert self.decide([held], [a, b, c]) == []  # gpu0:x is held
        free = self.W(1, "solidpc:s", state="granted", end=self.NOW + 600)
        q1 = self.W(2, "solidpc:q", ttl=3600)
        q2 = self.W(3, "solidpc:q")
        assert self.decide([free], [q1, q2, self.W(4, "solidpc:s",
                                                   ttl=500)]) == [4]
        assert self.decide([free], [q1, q2, self.W(4, "solidpc:s",
                                                   ttl=700)]) == []

    def test_capacity_reservation_counts_the_earliest_free_units(self):
        cap = {"ollama-cloud": 2}
        h1 = self.W(1, "ollama-cloud:s", state="granted", end=self.NOW + 100)
        h2 = self.W(2, "ollama-cloud:s", state="granted", end=self.NOW + 5000)
        big = self.W(3, "ollama-cloud:s:2")         # needs both: +5000
        assert self.decide([h1, h2], [big, self.W(4, "gpu0:x")], cap) == [4]
        one = self.W(3, "ollama-cloud:s")           # one unit: +100
        late = self.W(4, "ollama-cloud:s", ttl=60)
        # h1 frees a unit at +100; ``late`` is not granted (no unit free now).
        assert self.decide([h1, h2], [one, late], cap) == []

    def test_why_waiting_says_which_ttl_would_go_ahead(self):
        romulus = self.W(1, "solidpc:s", state="granted", end=self.NOW + 3600)
        quiet = self.W(2, "solidpc:q")
        probe = self.W(9, "solidpc:s")
        b = model.why_waiting(probe, [romulus], [quiet], {}, now=self.NOW,
                              end_of=lambda c: c.extra.get("end"))
        assert b.kind == "queue" and b.ttl_limit_s == 3600
        assert "--ttl 60m or less would be granted now" in b.describe()
        b = model.why_waiting(probe, [self.W(1, "solidpc:s", state="granted")],
                              [quiet], {}, now=self.NOW,
                              end_of=lambda c: c.extra.get("end"))
        assert "any --ttl" in b.describe()
        assert model.why_waiting(probe, [romulus], [quiet], {}).ttl_limit_s is None


class TestForecast:
    """What an agent would get if it asked now (network API ``forecast``):
    the facts it decides on — queue, come back or skip (2026-12-02)."""
    NOW = 1_000_000.0
    W = TestBackfill.W

    def fc(self, probe, held=(), waiting=(), cap=None):
        return model.forecast(probe, list(held), list(waiting), cap or {},
                              now=self.NOW, end_of=lambda c: c.extra.get("end"))

    def probe(self, *specs, ttl=600):
        p = self.W(0, *specs, ttl=ttl, session="probe")
        p.id = "probe"
        return p

    def test_free_is_grantable_now(self):
        f = self.fc(self.probe("solidpc/gpu0:x"))
        assert f.grantable and f.start == self.NOW and f.wait_s == 0
        assert f.bounded and f.queue_ahead == 0
        assert f.items == [(parse_item("solidpc/gpu0:x"), [])]

    def test_a_holder_with_an_end_gives_the_wait_and_who(self):
        gpu = self.W(1, "solidpc/gpu0:x", state="granted", end=self.NOW + 3600)
        f = self.fc(self.probe("solidpc/gpu0:x"), held=[gpu])
        assert not f.grantable and f.start == self.NOW + 3600
        assert f.wait_s == 3600 and f.items[0][1] == [gpu]
        assert f.backfill_ttl_s is None      # a holder: no TTL gets in

    def test_a_holder_with_no_end_is_unbounded_not_long(self):
        gpu = self.W(1, "solidpc/gpu0:x", state="granted")
        f = self.fc(self.probe("solidpc/gpu0:x"), held=[gpu])
        assert not f.bounded and f.wait_s is None

    def test_a_short_claim_backfills_past_a_blocked_waiter(self):
        romulus = self.W(1, "solidpc:s", state="granted", end=self.NOW + 3600)
        quiet = self.W(2, "solidpc:q", ttl=7200)
        f = self.fc(self.probe("solidpc:s", ttl=600), [romulus], [quiet])
        assert f.grantable and f.wait_s == 0 and f.queue_ahead == 1

    def test_a_long_one_queues_behind_the_waiter_and_is_told_what_fits(self):
        romulus = self.W(1, "solidpc:s", state="granted", end=self.NOW + 3600)
        quiet = self.W(2, "solidpc:q", ttl=7200)
        f = self.fc(self.probe("solidpc:s", ttl=7200), [romulus], [quiet])
        assert not f.grantable
        assert f.start == self.NOW + 3600 + 7200   # quiet holds its TTL first
        assert f.queue_ahead == 1 and f.items[0][1] == [quiet]
        assert f.backfill_ttl_s == 3600

    def test_a_waiter_with_no_ttl_ahead_makes_it_unbounded(self):
        romulus = self.W(1, "solidpc:s", state="granted", end=self.NOW + 3600)
        quiet = self.W(2, "solidpc:q")
        f = self.fc(self.probe("solidpc:s", ttl=7200), [romulus], [quiet])
        assert not f.bounded and f.backfill_ttl_s == 3600

    def test_several_items_one_start_and_blockers_per_item(self):
        gpu = self.W(1, "bs2/gpu1:x", state="granted", end=self.NOW + 900)
        f = self.fc(self.probe("solidpc/gpu0:x", "bs2/gpu1:x"), held=[gpu])
        assert f.start == self.NOW + 900
        assert [w for _, w in f.items] == [[], [gpu]]

    def test_capacity_is_named_when_no_single_holder_blocks(self):
        a = self.W(1, "ollama-cloud:s", state="granted", end=self.NOW + 60)
        f = self.fc(self.probe("ollama-cloud:s"), held=[a],
                    cap={"ollama-cloud": 1})
        assert not f.grantable and f.start == self.NOW + 60
        assert f.items[0][1] == [None]

    def test_it_never_disagrees_with_a_grant(self):
        romulus = self.W(1, "solidpc:s", state="granted", end=self.NOW + 3600)
        quiet = self.W(2, "solidpc:q", ttl=7200)
        for ttl in (60, 3599, 3600, 3601, 7200):
            p = self.probe("solidpc:s", ttl=ttl)
            f = self.fc(p, [romulus], [quiet])
            p.seq = 99
            granted = [c.id for c in decide([romulus], [quiet, p], {},
                                            now=self.NOW,
                                            end_of=lambda c: c.extra.get("end"))]
            assert f.grantable == ("probe" in granted), ttl

    def test_writes_nothing_to_the_claims_given(self):
        quiet = self.W(2, "solidpc:q", ttl=7200)
        before = dict(quiet.__dict__)
        p = self.probe("solidpc:s")
        self.fc(p, [], [quiet])
        assert quiet.__dict__ == before and p.seq == 0 and p.state == "waiting"


# ─── store (SQLite) ─────────────────────────────────────────────────────

class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "res.db")


def mk(db, *, host="solidpc", alive=None, clock=None):
    return ResourceStore("sqlite", db, host=host,
                         alive=alive or (lambda pid, st: True),
                         clock=clock or time.time)


def owner(session, host="solidpc", pid=None):
    return Owner(session_id=session, alias=session, host=host, pid=pid,
                 pid_started=1.0 if pid else None)


def items(*specs):
    return [parse_item(s) for s in specs]


class TestStore:
    def test_grant_queue_release_hands_over(self, db):
        st = mk(db)
        a = st.request(items("solidpc/gpu0"), owner("A"), reason="kld")
        assert a.granted
        b = st.request(items("solidpc/gpu0"), owner("B"), reason="gate")
        assert not b.granted and b.position == 1
        assert "held by A@solidpc#A" in b.block.describe()
        assert "kld" in b.block.describe()
        done, refused = st.release([a.claim.id], session_id="A")
        assert [c.id for c in done] == [a.claim.id] and not refused
        assert st.get(b.claim.id).granted

    def test_release_of_another_sessions_claim_needs_force(self, db):
        st = mk(db)
        a = st.request(items("x"), owner("A"))
        done, refused = st.release([a.claim.id], session_id="B")
        assert not done and [c.id for c in refused] == [a.claim.id]
        done, _ = st.release([a.claim.id], session_id="B", force=True)
        assert done
        assert st.events(5)[0]["event"] == "force_released"

    def test_holder_gone_releases_and_grants_next(self, db):
        alive = {"pid": True}
        st = mk(db, alive=lambda pid, started: alive["pid"])
        a = st.request(items("gpu0"), owner("A", pid=4242))
        b = st.request(items("gpu0"), owner("B"))
        assert a.granted and not b.granted
        alive["pid"] = False
        assert st.get(a.claim.id) is None
        assert st.get(b.claim.id).granted
        assert any(e["event"] == "holder_gone" for e in st.events(10))

    def test_remote_claim_lives_by_its_lease(self, db):
        clock = Clock()
        here = mk(db, host="pandorum", clock=clock)
        there = mk(db, host="solidpc", clock=clock,
                   alive=lambda pid, st: True)
        a = there.request(items("bs2/gpu0"), owner("A", "solidpc", pid=7),
                          lease_s=600)
        clock.t += 500
        assert here.get(a.claim.id) is not None
        there.renew()                       # solidpc renews its own claims
        clock.t += 500
        assert here.get(a.claim.id) is not None
        clock.t += 601
        assert here.get(a.claim.id) is None
        assert here.events(3)[0]["event"] == "lease_lapsed"

    def test_ttl_expires(self, db):
        clock = Clock()
        st = mk(db, clock=clock)
        a = st.request(items("eleven2go"), owner("A", pid=1), ttl_s=60)
        clock.t += 59
        assert st.get(a.claim.id) is not None
        clock.t += 2
        assert st.get(a.claim.id) is None

    def test_a_queued_claims_ttl_starts_at_its_grant(self, db):
        # 2026-10-24: queued 2nd behind a 2 h job with --ttl 2h, the claim
        # would have expired in the queue before it was ever held.
        clock = Clock()
        st = mk(db, clock=clock)
        a = st.request(items("eleven2go"), owner("A", pid=1))
        b = st.request(items("eleven2go"), owner("B", pid=2), ttl_s=60)
        assert not b.granted and b.claim.expires_at == ""
        clock.t += 3600
        assert st.get(b.claim.id) is not None      # still queued
        st.release([a.claim.id], force=True)
        held = st.get(b.claim.id)
        assert held.granted
        # The expiry status shows is the grant's, not the request's.
        assert parse_iso(held.claim.expires_at) == pytest.approx(clock.t + 60)
        clock.t += 59
        assert st.get(b.claim.id) is not None
        clock.t += 2
        assert st.get(b.claim.id) is None
        assert st.events(1)[0]["event"] == "expired"

    def test_a_grant_from_older_code_is_still_bounded_by_its_ttl(self, db):
        clock = Clock()
        st = mk(db, clock=clock)
        a = st.request(items("eleven2go"), owner("A", pid=1), ttl_s=60)
        st._run(lambda cur: cur.execute(st._q(
            "UPDATE resource_claims SET expires_at = '' WHERE id = ?"),
            (a.claim.id,)))
        clock.t += 59
        assert st.get(a.claim.id) is not None
        clock.t += 2
        assert st.get(a.claim.id) is None

    def test_a_table_from_before_ttl_s_is_migrated_in_place(self, db):
        st = mk(db)
        st._run(lambda cur: None)
        if st.dialect != "sqlite":
            pytest.skip("the ALTER is exercised on sqlite")
        conn = st._connect()
        conn.execute("ALTER TABLE resource_claims DROP COLUMN ttl_s")
        conn.commit()
        conn.close()
        old = mk(db)
        assert old.snapshot() == []                 # read before migrating
        a = old.request(items("eleven2go"), owner("A", pid=1), ttl_s=60)
        assert a.granted and a.claim.ttl_s == 60

    def test_reuse_returns_the_covering_claim(self, db):
        st = mk(db)
        a = st.request(items("gpu0:x", "solidpc:s"), owner("A"))
        again = st.request(items("gpu0:s"), owner("A"))
        assert again.reused and again.claim.id == a.claim.id
        other = st.request(items("gpu0:x"), owner("A"), reuse=False)
        assert not other.granted and other.self_blocked

    def test_a_job_following_another_process_is_never_reused(self, db):
        # 2026-10-22: a queued follow-up bench (--follow-pid its own
        # script) inherited the session id of the bench it queued behind,
        # was answered ALREADY HELD with the bench's claim, and ran at once.
        alive = {200: True, 300: True}
        st = mk(db, alive=lambda pid, started: alive.get(pid, True))
        st.define("ollama-cloud", capacity=2)
        bench = st.request(items("ollama-cloud:s:2"), owner("A", pid=200))
        follow = st.request(items("ollama-cloud:s:2"), owner("A", pid=300))
        assert bench.granted
        assert not follow.reused and not follow.granted
        assert not follow.self_blocked        # ends when pid 200 does
        alive[200] = False
        assert st.get(follow.claim.id).granted

    def test_self_blocked_only_behind_the_same_process(self, db):
        st = mk(db)
        st.request(items("gpu0:x"), owner("A", pid=200))
        detached = st.request(items("gpu0:x"), owner("A", pid=300))
        assert not detached.granted and detached.block.by is not None
        assert not detached.self_blocked      # pid 200 ends on its own
        same = st.request(items("gpu0:x"), owner("A", pid=200), reuse=False)
        assert same.self_blocked

    def test_a_claim_on_a_dead_process_is_refused_not_crashed(self, db):
        st = mk(db, alive=lambda pid, started: False)
        with pytest.raises(SpecError):
            st.request(items("gpu0"), owner("A", pid=99))
        assert st.status()[0] == []

    def test_capacity_from_definition(self, db):
        st = mk(db)
        st.define("ollama-cloud", capacity=2)
        outs = [st.request(items("ollama-cloud:s"), owner(f"S{i}"))
                for i in range(3)]
        assert [o.granted for o in outs] == [True, True, False]
        assert "capacity" in outs[2].block.describe()
        st.define("ollama-cloud", capacity=3)          # raised: let it in
        assert st.get(outs[2].claim.id).granted

    def test_session_release_by_resource(self, db):
        st = mk(db)
        st.request(items("gpu0"), owner("A"))
        st.request(items("gpu1"), owner("A"))
        done, _ = st.release(session_id="A", resources=["gpu1"])
        assert [c.label() for c in done] == ["gpu1:exclusive"]
        outs, _, _ = st.status()
        assert [o.claim.label() for o in outs] == ["gpu0:exclusive"]

    def test_waiter_wakes_when_released(self, db):
        st = mk(db)
        a = st.request(items("gpu0"), owner("A"))
        b = st.request(items("gpu0"), owner("B"))
        got = {}

        def waiter():
            w = mk(db)                     # its own connection, as a CLI is
            t0 = time.monotonic()
            got["out"] = w.wait(b.claim.id, timeout_s=20)
            got["s"] = time.monotonic() - t0

        t = threading.Thread(target=waiter)
        t.start()
        time.sleep(0.3)
        st.release([a.claim.id], session_id="A")
        t.join(25)
        assert got["out"] is not None and got["out"].granted
        assert got["s"] < 3

    def test_waiter_times_out_and_reports(self, db):
        st = mk(db)
        st.request(items("gpu0"), owner("A"))
        b = st.request(items("gpu0"), owner("B"))
        out = mk(db).wait(b.claim.id, timeout_s=0.6)
        assert out is not None and not out.granted

    def test_concurrent_deciders_grant_one(self, db):
        mk(db).status()                    # schema first
        results = []
        barrier = threading.Barrier(8)

        def grab(i):
            s = mk(db)
            barrier.wait()
            results.append(s.request(items("gpu0"), owner(f"S{i}")).granted)

        ts = [threading.Thread(target=grab, args=(i,)) for i in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        assert sorted(results) == [False] * 7 + [True]


# ─── extend (ch-19) ─────────────────────────────────────────────────────

class TestExtend:
    """A held claim's end moves in place: same id, same grant, same place
    in the queue. Release + acquire handed the GPU to the next FIFO waiter
    (backup_models, 2026-10-24: ``renew`` moved only the lease)."""

    def test_moves_the_end_and_keeps_the_id_and_the_queue(self, db):
        clock = Clock()
        st = mk(db, clock=clock)
        a = st.request(items("bs2/gpu0"), owner("A", pid=1), ttl_s=3600)
        # B follows a live process: a pid-less one would lapse on its lease.
        b = st.request(items("bs2/gpu0"), owner("B", pid=2))
        was = a.claim.expires_at
        done, refused = st.extend([a.claim.id], session_id="A", ttl_s=7200)
        assert not refused and [(c.id, w) for c, w in done] == [(a.claim.id, was)]
        now = st.get(a.claim.id)
        assert now.granted and now.claim.granted_at == a.claim.granted_at
        assert parse_iso(now.claim.expires_at) == pytest.approx(clock.t + 7200)
        assert st.get(b.claim.id).position == 1
        clock.t += 3700                     # past the old end
        assert st.get(a.claim.id).granted
        assert not st.get(b.claim.id).granted
        ev = st.events(5)
        assert [e["event"] for e in ev[:2]] == ["postponed", "extended"]
        assert ev[0]["claim_id"] == b.claim.id      # the waiter is told

    def test_by_adds_to_the_current_end_and_nothing_shortens(self, db):
        clock = Clock()
        st = mk(db, clock=clock)
        a = st.request(items("x"), owner("A", pid=1), ttl_s=3600)
        end = parse_iso(a.claim.expires_at)
        done, _ = st.extend(session_id="A", resources=["x"], by_s=600)
        assert parse_iso(done[0][0].expires_at) == pytest.approx(end + 600)
        # 10 min from now is earlier than the end: nothing changes.
        assert st.extend(session_id="A", resources=["x"], ttl_s=600) == ([], [])

    def test_a_claim_with_no_end_is_left_alone(self, db):
        st = mk(db)
        st.request(items("x"), owner("A", pid=1))
        assert st.extend(session_id="A", ttl_s=60) == ([], [])

    def test_a_queued_claim_keeps_the_longer_ttl_for_its_grant(self, db):
        st = mk(db)
        st.request(items("x"), owner("A", pid=1))
        q = st.request(items("x"), owner("B"), ttl_s=600)
        unlimited = st.request(items("x"), owner("C"))
        done, _ = st.extend(session_id="B", ttl_s=3600)
        assert [c.ttl_s for c, _ in done] == [3600]
        assert st.get(q.claim.id).position == 1
        assert st.extend(session_id="C", ttl_s=60) == ([], [])
        assert st.get(unlimited.claim.id).claim.ttl_s == 0

    def test_another_sessions_claim_needs_force(self, db):
        st = mk(db)
        a = st.request(items("x"), owner("A", pid=1), ttl_s=60)
        done, refused = st.extend([a.claim.id], session_id="B", ttl_s=600)
        assert not done and [c.id for c in refused] == [a.claim.id]
        done, _ = st.extend([a.claim.id], session_id="B", ttl_s=600, force=True)
        assert done

    def test_needs_a_duration(self, db):
        with pytest.raises(SpecError):
            mk(db).extend(session_id="A")

    def test_a_waiter_is_told_and_keeps_its_booking(self, db):
        clock = Clock()
        st = mk(db, clock=clock)
        a = st.request(items("gpu0"), owner("A", pid=1), ttl_s=3600)
        b = st.request(items("gpu0"), owner("B"))
        seen = []

        def on_extended(out, was):
            seen.append((out.block.by.id, was, out.block.by.expires_at))
            return True

        def extend_soon():
            time.sleep(0.6)
            mk(db, clock=clock).extend([a.claim.id], session_id="A",
                                       ttl_s=7200)
        t = threading.Thread(target=extend_soon)
        t.start()
        out = st.wait(b.claim.id, timeout_s=10, on_extended=on_extended)
        t.join()
        assert seen and seen[0][0] == a.claim.id
        assert seen[0][1] == a.claim.expires_at and seen[0][2] > seen[0][1]
        assert out is not None and not out.granted
        assert st.get(b.claim.id) is not None          # still booked

    def test_a_blocker_getting_its_first_end_is_no_extension(self, db):
        st = mk(db)
        a = st.request(items("gpu0"), owner("A", pid=1))
        b = st.request(items("gpu0"), owner("B"), ttl_s=600)   # queued
        c = st.request(items("gpu0"), owner("C"))
        st.release([a.claim.id], session_id="A")    # b granted: end set
        calls = []
        out = st.wait(c.claim.id, timeout_s=0.3,
                      on_extended=lambda o, w: calls.append(w) or True)
        assert out.block.by.id == b.claim.id and not calls


# ─── CLI ────────────────────────────────────────────────────────────────

def cli(*argv, env=None, timeout=60):
    e = dict(os.environ)
    e.update(env or {})
    e["CLAUDE_HOOKS_CLIENT_PID"] = "0"
    return subprocess.run([sys.executable, "-m", "claude_hooks.resources.cli",
                           *argv], cwd=REPO, env=e, capture_output=True,
                          text=True, timeout=timeout)


class TestCli:
    def test_acquire_busy_then_wait_gets_it_after_release(self, tmp_path):
        env = {"CLAUDE_HOOKS_RESOURCES_DB": str(tmp_path / "r.db")}
        a = cli("--session", "A", "acquire", "solidpc/gpu0", "-r", "kld",
                env=env)
        assert a.returncode == 0 and "GRANTED" in a.stdout
        cid = a.stdout.split()[1].rstrip(":")
        b = cli("--session", "B", "acquire", "solidpc/gpu0", env=env)
        assert b.returncode == 1 and "held by claude-hooks@" in b.stderr
        assert "#A" in b.stderr and "kld" in b.stderr
        e = dict(os.environ, **env, CLAUDE_HOOKS_CLIENT_PID="0")
        w = subprocess.Popen([sys.executable, "-m", "claude_hooks.resources.cli",
                              "--session", "B", "wait", "solidpc/gpu0",
                              "--timeout", "30s"], cwd=REPO, env=e,
                             stdout=subprocess.PIPE, text=True)
        time.sleep(1.5)
        r = cli("--session", "A", "release", "--claim", cid, env=env)
        assert r.returncode == 0
        out, _ = w.communicate(timeout=30)
        assert w.returncode == 0 and "GRANTED" in out and "QUEUED" in out

    def test_run_holds_for_the_command_only(self, tmp_path):
        env = {"CLAUDE_HOOKS_RESOURCES_DB": str(tmp_path / "r.db")}
        r = cli("--session", "A", "run", "bs2/gpu1", "-r", "t", "--",
                sys.executable, "-c",
                "import subprocess,sys,os;"
                "r=subprocess.run([sys.executable,'-m','claude_hooks.resources.cli',"
                "'check','bs2/gpu1'],capture_output=True,text=True);"
                "sys.exit(7 if 'BUSY' in r.stdout else 0)", env=env)
        assert r.returncode == 7, r.stdout + r.stderr
        assert cli("check", "bs2/gpu1", env=env).returncode == 0

    def test_quiet_check(self, tmp_path):
        env = {"CLAUDE_HOOKS_RESOURCES_DB": str(tmp_path / "r.db"),
               "CLAUDE_HOOKS_HOST": "solidpc"}
        assert cli("quiet-check", env=env).returncode == 0
        assert cli("--session", "A", "acquire", "solidpc/gpu0:quiet",
                   env=env).returncode == 0
        q = cli("--session", "B", "quiet-check", env=env)
        assert q.returncode == 1 and "QUIET" in q.stdout

    def test_follow_pid_ties_the_claim_to_a_detached_job(self, tmp_path):
        env = {"CLAUDE_HOOKS_RESOURCES_DB": str(tmp_path / "r.db")}
        job = subprocess.Popen([sys.executable, "-c",
                                "import time; time.sleep(60)"])
        try:
            a = cli("--session", "A", "acquire", "bs2/gpu0", "--follow-pid",
                    str(job.pid), env=env)
            assert a.returncode == 0, a.stderr
            assert cli("check", "bs2/gpu0", env=env).returncode == 1
        finally:
            job.kill()
            job.wait()
        assert cli("check", "bs2/gpu0", env=env).returncode == 0
        assert cli("acquire", "x", "--follow-pid", "999999999",
                   env=env).returncode == 2

    def test_extend_and_renew_ttl_move_the_end_in_place(self, tmp_path):
        env = {"CLAUDE_HOOKS_RESOURCES_DB": str(tmp_path / "r.db")}
        a = cli("--session", "A", "acquire", "bs2/gpu0", "--ttl", "1h", env=env)
        cid = a.stdout.split()[1].rstrip(":")
        e = cli("--session", "A", "extend", "bs2/gpu0", "--ttl", "3h", env=env)
        assert e.returncode == 0 and f"EXTENDED {cid}" in e.stdout
        r = cli("--session", "A", "renew", "--by", "1h", env=env)
        assert r.returncode == 0 and f"EXTENDED {cid}" in r.stdout
        assert cli("--session", "A", "extend", "bs2/gpu0",
                   env=env).returncode == 2
        assert cli("--session", "B", "extend", "--claim", cid, "--ttl", "5h",
                   env=env).returncode == 1

    def test_book_queues_and_exits_3(self, tmp_path):
        env = {"CLAUDE_HOOKS_RESOURCES_DB": str(tmp_path / "r.db")}
        cli("--session", "A", "acquire", "x", env=env)
        b = cli("--session", "B", "book", "x", "-r", "next", env=env)
        assert b.returncode == 3 and "QUEUED" in b.stdout
        assert "wait --claim" in b.stdout

    def test_a_waiter_exits_4_when_the_claim_ahead_is_extended(self, tmp_path):
        env = {"CLAUDE_HOOKS_RESOURCES_DB": str(tmp_path / "r.db")}
        cli("--session", "A", "acquire", "x", "--ttl", "1h", env=env)
        e = dict(os.environ, **env, CLAUDE_HOOKS_CLIENT_PID="0")
        w = subprocess.Popen([sys.executable, "-m", "claude_hooks.resources.cli",
                              "--session", "B", "wait", "x", "--timeout", "30s"],
                             cwd=REPO, env=e, stdout=subprocess.PIPE, text=True)
        time.sleep(1.5)
        assert cli("--session", "A", "extend", "x", "--by", "1h",
                   env=env).returncode == 0
        out, _ = w.communicate(timeout=30)
        assert w.returncode == 4, out
        assert "EXTENDED" in out and "wait --claim" in out
        cid = out.split("QUEUED ")[1].split()[0]
        st = cli("status", env=env)
        assert f"id {cid}" in st.stdout              # booking kept
        # Resumed on the kept booking, it wakes on the next extension too.
        w = subprocess.Popen([sys.executable, "-m", "claude_hooks.resources.cli",
                              "--session", "B", "wait", "--claim", cid,
                              "--timeout", "30s"],
                             cwd=REPO, env=e, stdout=subprocess.PIPE, text=True)
        time.sleep(1.5)
        assert cli("--session", "A", "extend", "x", "--by", "1h",
                   env=env).returncode == 0
        out, _ = w.communicate(timeout=30)
        assert w.returncode == 4 and "EXTENDED" in out, out

    def test_bad_spec_is_usage_error(self, tmp_path):
        env = {"CLAUDE_HOOKS_RESOURCES_DB": str(tmp_path / "r.db")}
        assert cli("acquire", "Bad Name", env=env).returncode == 2


# ─── Postgres (live, opt-in) ────────────────────────────────────────────

PG = os.environ.get("CLAUDE_HOOKS_RESOURCES_TEST_DSN", "")


@pytest.mark.skipif(not PG, reason="set CLAUDE_HOOKS_RESOURCES_TEST_DSN")
class TestPostgresLive:
    """Runs in a throw-away schema, never the shared tables."""

    @pytest.fixture
    def pgdsn(self):
        import psycopg
        schema_name = "res_test_" + uuid.uuid4().hex[:8]
        with psycopg.connect(PG, autocommit=True) as c:
            c.execute(f"CREATE SCHEMA {schema_name}")
        sep = "&" if "?" in PG else "?"
        yield f"{PG}{sep}options=-csearch_path%3D{schema_name}"
        with psycopg.connect(PG, autocommit=True) as c:
            c.execute(f"DROP SCHEMA {schema_name} CASCADE")

    def test_a_table_from_before_ttl_s_is_migrated_in_place(self, pgdsn):
        import psycopg
        st = ResourceStore("postgres", pgdsn, host="solidpc",
                           alive=lambda p, s: True)
        st._run(lambda cur: None)
        with psycopg.connect(pgdsn, autocommit=True) as c:
            c.execute("ALTER TABLE resource_claims DROP COLUMN ttl_s")
        old = ResourceStore("postgres", pgdsn, host="solidpc",
                            alive=lambda p, s: True)
        assert old.snapshot() == []
        a = old.request(items("gpu0"), owner("A"))
        b = old.request(items("gpu0"), owner("B"), ttl_s=60)
        assert b.claim.ttl_s == 60 and b.claim.expires_at == ""
        old.release([a.claim.id], force=True)
        assert old.get(b.claim.id).claim.expires_at

    def test_listen_wakes_waiter_fast(self, pgdsn):
        st = ResourceStore("postgres", pgdsn, host="solidpc",
                           alive=lambda p, s: True)
        a = st.request(items("gpu0"), owner("A"))
        b = st.request(items("gpu0"), owner("B"))
        got = {}

        def waiter():
            w = ResourceStore("postgres", pgdsn, host="solidpc",
                              alive=lambda p, s: True)
            t0 = time.monotonic()
            got["out"] = w.wait(b.claim.id, timeout_s=30)
            got["s"] = time.monotonic() - t0

        t = threading.Thread(target=waiter)
        t.start()
        time.sleep(1.0)
        st.release([a.claim.id], session_id="A")
        t.join(35)
        assert got["out"].granted
        # Released after ~1 s; the poll alone would take 15 s.
        assert got["s"] < 5

    def test_concurrent_deciders_grant_one(self, pgdsn):
        ResourceStore("postgres", pgdsn, host="h").status()
        results = []
        barrier = threading.Barrier(6)

        def grab(i):
            s = ResourceStore("postgres", pgdsn, host="h",
                              alive=lambda p, st: True)
            barrier.wait()
            results.append(s.request(items("gpu0"), owner(f"S{i}")).granted)

        ts = [threading.Thread(target=grab, args=(i,)) for i in range(6)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        assert sorted(results) == [False] * 5 + [True]

    def test_an_extension_wakes_the_waiter_fast(self, pgdsn):
        st = ResourceStore("postgres", pgdsn, host="solidpc",
                           alive=lambda p, s: True)
        a = st.request(items("gpu0"), owner("A"), ttl_s=3600)
        b = st.request(items("gpu0"), owner("B"))
        got = {}

        def waiter():
            w = ResourceStore("postgres", pgdsn, host="solidpc",
                              alive=lambda p, s: True)
            t0 = time.monotonic()
            got["out"] = w.wait(b.claim.id, timeout_s=30,
                                on_extended=lambda o, was: True)
            got["s"] = time.monotonic() - t0

        t = threading.Thread(target=waiter)
        t.start()
        time.sleep(1.0)
        st.extend([a.claim.id], session_id="A", by_s=600)
        t.join(35)
        assert got["out"] is not None and not got["out"].granted
        # The NOTIFY, not the 15 s poll.
        assert got["s"] < 5


class TestNetApiStore:
    """What the network API needs from the store (ch-34): an agent's claim
    names its own host and lives by its lease, and only its hub (by the
    token's ``hub:<id>:`` prefix) may renew, extend or release it."""

    HUB = "hub:h1:"

    def agent(self, run, host="pandorum", hub=HUB):
        return Owner(session_id=f"{hub}{run}", alias=f"pandorum/{run}",
                     host=host, pid=None, pid_started=None)

    def test_manager_id_is_made_once_per_store(self, db, tmp_path):
        a = mk(db).manager_id()
        assert len(a) == 32 and mk(db).manager_id() == a
        assert mk(str(tmp_path / "other.db")).manager_id() != a

    def test_forecast_reads_the_live_table_and_books_nothing(self, db):
        clock = Clock()
        st = mk(db, clock=clock)
        assert st.forecast(items("solidpc/gpu0"), ttl_s=600).grantable
        st.request(items("solidpc/gpu0"), owner("A"), ttl_s=3600)
        f = st.forecast(items("solidpc/gpu0"), ttl_s=600)
        assert not f.grantable and f.wait_s == 3600
        assert f.items[0][1][0].session_id == "A"
        assert len(st.status()[0]) == 1

    def test_idempotent_retry_returns_the_queued_claim(self, db):
        st = mk(db)
        st.request(items("solidpc/gpu0"), owner("A"), ttl_s=3600)
        q = st.request(items("solidpc/gpu0"), self.agent("r1"), ttl_s=60,
                       lease_s=300, reuse=False, idempotent=True)
        again = st.request(items("solidpc/gpu0"), self.agent("r1"), ttl_s=60,
                           lease_s=300, reuse=False, idempotent=True)
        assert not q.granted and again.claim.id == q.claim.id and again.reused
        assert len(st.status()[0]) == 2
        with pytest.raises(model.SpecError, match="new key"):
            st.request(items("solidpc/gpu1"), self.agent("r1"), ttl_s=60,
                       reuse=False, idempotent=True)

    def test_an_agents_lease_is_renewed_across_hosts_by_its_hub(self, db):
        clock = Clock()
        st = mk(db, host="solidpc", clock=clock)
        c = st.request(items("solidpc/gpu0"), self.agent("r1"), ttl_s=3600,
                       lease_s=300, reuse=False, idempotent=True).claim
        clock.t += 200
        assert st.renew(claim_ids=[c.id]) == 0     # this host's claims only
        assert st.renew(claim_ids=[c.id], session_prefix="hub:h2:") == 0
        assert st.renew(claim_ids=[c.id], session_prefix=self.HUB) == 1
        clock.t += 200
        assert st.get(c.id) is not None            # 200 s since the renewal
        clock.t += 200
        assert st.get(c.id) is None                # lease lapsed
        assert st.events(1)[0]["event"] == "lease_lapsed"

    def test_a_hub_releases_its_own_claims_only_with_a_reason(self, db):
        st = mk(db)
        mine = st.request(items("solidpc/gpu0"), self.agent("r1"),
                          ttl_s=60, reuse=False).claim
        theirs = st.request(items("solidpc/gpu1"),
                            self.agent("r9", hub="hub:h2:"), ttl_s=60,
                            reuse=False).claim
        done, refused = st.release([theirs.id], session_prefix=self.HUB,
                                   by="done")
        assert not done and [c.id for c in refused] == [theirs.id]
        st.request(items("solidpc/gpu2"), self.agent("r2"), ttl_s=60,
                   reuse=False)
        done, _ = st.release(session_prefix=self.HUB, by="shutdown")
        assert {c.id for c in done} >= {mine.id}
        assert [c.session_id for c, *_ in [(o.claim,) for o in st.status()[0]]
                ] == [theirs.session_id]
        assert st.events(1)[0]["detail"] == "shutdown"

    def test_a_hub_extends_its_agents_claim_on_another_host(self, db):
        st = mk(db, host="solidpc")
        c = st.request(items("solidpc/gpu0"), self.agent("r1"), ttl_s=600,
                       reuse=False).claim
        done, refused = st.extend([c.id], ttl_s=3600,
                                  session_prefix=self.HUB)
        assert [x.id for x, _ in done] == [c.id] and not refused
        done, refused = st.extend([c.id], ttl_s=7200,
                                  session_prefix="hub:h2:")
        assert not done and [x.id for x in refused] == [c.id]


class TestBackfillStore:
    def test_the_screenshot_case_and_an_extension_capped_at_the_reservation(
            self, db):
        clock = Clock()
        st = mk(db, clock=clock)
        assert st.request(items("solidpc:s"), owner("romulus"),
                          ttl_s=3600).granted
        q = st.request(items("solidpc:q"), owner("xollama", pid=4242))
        assert not q.granted
        waiting = st.request(items("solidpc:s"), owner("ollama"))
        assert not waiting.granted
        assert "--ttl 60m or less" in waiting.block.describe()
        st.release(session_id="ollama")
        build = st.request(items("solidpc:s"), owner("ollama"), ttl_s=600)
        assert build.granted
        done, refused = st.extend(session_id="ollama", ttl_s=7200)
        (c, _), = done
        assert not refused
        assert parse_iso(c.expires_at) == clock.t + 3600   # romulus's end
        assert "capped at" in c.extra["extend_capped"]
        done, refused = st.extend(session_id="ollama", by_s=60)
        assert not done and [r.id for r in refused] == [c.id]
        # Romulus leaves: the quiet claim still waits for the build.
        st.release(session_id="romulus")
        assert not st.get(q.claim.id).granted
        clock.t += 3601
        assert st.get(q.claim.id).granted


class TestJump:
    """The operator authorizes a claim to go ahead of the queue: granted as
    soon as nothing held conflicts, the waiters it is in the way of are
    postponed, and their waiters are told (2026-11-30)."""
    NOW = 1_000_000.0

    def W(self, seq, *specs, ttl=0, end=None, state="waiting", jump=False):
        c = C(seq, *specs, state=state, session=f"s{seq}")
        c.ttl_s, c.jump = ttl, jump
        if end is not None:
            c.extra["end"] = end
        return c

    def plan(self, held, waiting, **kw):
        return model.plan(held, waiting, {}, now=self.NOW,
                          end_of=lambda c: c.extra.get("end"), **kw)

    def test_a_jump_past_the_holders_end_postpones_the_quiet_waiter(self):
        romulus = self.W(1, "solidpc:s", state="granted", end=self.NOW + 600)
        quiet = self.W(2, "solidpc:q", ttl=18000)
        build = self.W(3, "solidpc:s", ttl=600 + 1800, jump=True)
        _, before = self.plan([romulus], [quiet, build], allow_jump=False)
        grants, after = self.plan([romulus], [quiet, build])
        assert [c.seq for c in grants] == [3]
        assert model.postponed(before, after) == {
            quiet.id: (self.NOW + 600, self.NOW + 2400)}

    def test_a_jump_never_overrides_a_holder(self):
        held = self.W(1, "gpu0:x", state="granted", end=self.NOW + 600)
        grants, _ = self.plan([held], [self.W(2, "gpu0:s", ttl=60, jump=True)])
        assert grants == []

    def test_an_earlier_waiters_ttl_counts_in_a_later_reservation(self):
        romulus = self.W(1, "solidpc:s", state="granted", end=self.NOW + 600)
        q1 = self.W(2, "solidpc:q", ttl=3600)
        q2 = self.W(3, "solidpc:q", ttl=60)
        _, res = self.plan([romulus], [q1, q2])
        assert res[q1.id] == self.NOW + 600
        assert res[q2.id] == self.NOW + 600 + 3600


class TestJumpStore:
    def test_the_operators_case_end_to_end(self, db):
        clock = Clock()
        st = mk(db, clock=clock)
        assert st.request(items("solidpc:s"), owner("romulus"),
                          ttl_s=3600).granted
        q = st.request(items("solidpc:q"), owner("xollama", pid=4242),
                       ttl_s=18000)
        assert q.starts_at == clock.t + 3600
        with pytest.raises(SpecError, match="jump needs a ttl"):
            st.request(items("solidpc:s"), owner("ollama"), jump=True)
        build = st.request(items("solidpc:s"), owner("ollama", pid=4343),
                           ttl_s=3600 + 1800, jump=True)
        assert build.granted
        (w, was, then), = build.postponed
        assert w.id == q.claim.id and (was, then) == (clock.t + 3600,
                                                      clock.t + 5400)
        assert st.get(q.claim.id).starts_at == clock.t + 5400
        detail = st.last_event(q.claim.id, "postponed")
        assert "ollama" in detail and "jumped the queue" in detail
        st.release(session_id="romulus")
        clock.t += 3601
        assert not st.get(q.claim.id).granted        # the build still runs
        clock.t += 1800
        assert st.get(q.claim.id).granted

    def test_extend_jump_lifts_the_backfill_cap_and_tells_the_waiter(self, db):
        clock = Clock()
        st = mk(db, clock=clock)
        st.request(items("solidpc:s"), owner("romulus"), ttl_s=3600)
        q = st.request(items("solidpc:q"), owner("xollama", pid=4242))
        assert st.request(items("solidpc:s"), owner("ollama"),
                          ttl_s=600).granted          # backfilled
        done, _ = st.extend(session_id="ollama", ttl_s=5400)
        assert parse_iso(done[0][0].expires_at) == clock.t + 3600   # capped
        done, _ = st.extend(session_id="ollama", ttl_s=5400, jump=True)
        assert parse_iso(done[0][0].expires_at) == clock.t + 5400
        assert st.get(q.claim.id).starts_at == clock.t + 5400
        assert "extended" in st.last_event(q.claim.id, "postponed")

    def test_the_waiter_wakes_on_a_postponement(self, db):
        st = mk(db)
        st.request(items("solidpc:s"), owner("romulus"), ttl_s=3600)
        q = st.request(items("solidpc:q"), owner("xollama", pid=4242))
        seen = []

        def on_postponed(out, was, detail):
            seen.append((out.starts_at - was, detail))
            return True

        result = {}
        t = threading.Thread(target=lambda: result.update(out=mk(db).wait(
            q.claim.id, timeout_s=20, on_postponed=on_postponed)))
        t.start()
        time.sleep(1.0)
        assert mk(db).request(items("solidpc:s"), owner("ollama"),
                              ttl_s=5400, jump=True).granted
        t.join(25)
        assert not t.is_alive() and not result["out"].granted
        (delta, detail), = seen
        assert delta == pytest.approx(1800, abs=5) and "ollama" in detail


class TestJumpCli:
    def test_jump_grants_and_the_queued_waiter_exits_4(self, tmp_path):
        env = {"CLAUDE_HOOKS_RESOURCES_DB": str(tmp_path / "r.db")}
        assert cli("--session", "R", "acquire", "solidpc:s", "--ttl", "1h",
                   "--no-perf", env=env).returncode == 0
        e = dict(os.environ, **env, CLAUDE_HOOKS_CLIENT_PID="0")
        w = subprocess.Popen([sys.executable, "-m", "claude_hooks.resources.cli",
                              "--session", "X", "wait", "solidpc:quiet",
                              "--ttl", "5h", "--timeout", "40s"], cwd=REPO,
                             env=e, stdout=subprocess.PIPE, text=True)
        time.sleep(2.0)
        j = cli("--session", "O", "acquire", "solidpc:s", "--ttl", "90m",
                "--no-perf", "--jump", "-r", "build", env=env)
        assert j.returncode == 0 and "GRANTED" in j.stdout
        assert "POSTPONED" in j.stdout
        out, _ = w.communicate(timeout=40)
        assert w.returncode == 4, out
        assert "POSTPONED" in out and "build" in out and "expected start" in out
