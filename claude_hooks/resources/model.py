"""What a claim is and when two claims cannot be held together.

No I/O here: the store reads every live claim, hands them to
:func:`decide`, and writes back what it returns, so the whole policy is
these few functions and their tests.

**Resources** are names in a hierarchy, ``/``-separated: ``solidpc``,
``solidpc/gpu0``, ``bs2/gpu1``, ``eleven2go/ollama``, ``pod/runpod-a100``,
``ollama-cloud``. The first segment is the *root* — for a machine, the
host. Nothing has to be declared first; a definition only adds a
capacity and a description.

**Modes**

- ``shared`` — use alongside others. Several shared claims on one
  resource coexist, up to the resource's ``capacity`` in units when it
  has one (``ollama-cloud`` with capacity 3: three one-unit holders).
- ``exclusive`` — sole use of the resource *and everything under it*: an
  exclusive ``solidpc`` excludes ``solidpc/gpu0`` too, while an exclusive
  ``solidpc/gpu0`` leaves ``solidpc/gpu1`` and a shared ``solidpc`` free.
- ``quiet`` — sole use of the resource's whole root: nobody else may hold
  anything on that host, so a performance measurement on ``solidpc/gpu0``
  is not disturbed by a build on the CPU or a job on the other GPU. A
  quiet host is also what background work checks before starting
  (:func:`claude_hooks.resources.api.quiet_holder`).

**Claims** hold one or more items and are granted all at once or not at
all, so "gpu0 exclusive plus the host quiet" can never end half-held, and
two sessions each holding half of what the other wants cannot deadlock.

**Order.** Waiting claims are served first come, first served: a claim
is granted only when it conflicts neither with what is held nor with any
*earlier* claim still waiting. A stream of small shared claims therefore
cannot starve an exclusive one queued before them.

**Backfill.** One exception, which never delays anyone queued: a later
claim may go ahead of an earlier waiter it conflicts with when the
waiter cannot start yet anyway and the later claim is sure to be gone
before it could. Each waiter gets a *reservation*, the earliest moment
it could start: the latest end among the holders it conflicts with, the
moment enough capacity frees up, and no earlier than the reservation of
any earlier waiter in its way. A holder with no end (no TTL) never ends
here. The later claim must conflict with nothing held, and its TTL,
counted from now, must end by the reservation of every earlier waiter it
would be in the way of, so only a claim with a TTL can backfill. A quiet
measurement queued behind a 3-hour job is not moved by a 5-minute build
granted in between (the case behind this, 2026-11-30: a shared build
queued behind a quiet request that was itself waiting on a shared
holder). An expired claim is dropped at the next settle, so the TTL is
the guarantee; a backfilled claim cannot be extended past it
(:func:`extend_limit`).

**Jump.** A claim made with ``jump`` (the operator's authorization, e.g.
a build that needs 30 minutes beyond a shared holder's end) skips the
queue: it is granted as soon as it conflicts with nothing held, and the
waiters it is in the way of are postponed. It needs a TTL. Their new
expected start comes from the reservations computed with and without it
(:func:`postponed`), and the store logs a ``postponed`` event per waiter
that a background waiter turns into a wake-up.

A claim never conflicts with itself; two claims of the same session do
conflict (one job per resource — opencoti bug-4004, two gates of one
session overlapping on the same GPU, both void).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional, Sequence

SHARED, EXCLUSIVE, QUIET = "shared", "exclusive", "quiet"
MODES = (SHARED, EXCLUSIVE, QUIET)
#: The end of a claim with no end.
NEVER = float("inf")
_MODE_ALIASES = {"s": SHARED, "sh": SHARED, "shared": SHARED,
                 "x": EXCLUSIVE, "ex": EXCLUSIVE, "excl": EXCLUSIVE,
                 "exclusive": EXCLUSIVE,
                 "q": QUIET, "quiet": QUIET}
#: How strong each mode is, for "already held" checks.
_STRENGTH = {SHARED: 0, EXCLUSIVE: 1, QUIET: 2}

_SEGMENT = r"[a-z0-9][a-z0-9._-]{0,62}"
_NAME_RX = re.compile(rf"^{_SEGMENT}(?:/{_SEGMENT}){{0,7}}$")


class SpecError(ValueError):
    pass


def normalize(name: str) -> str:
    """Lower-case, ``/``-separated, no empty segments. Raises
    :class:`SpecError` for anything else."""
    n = "/".join(p for p in str(name or "").strip().lower()
                 .replace("\\", "/").split("/") if p)
    if not _NAME_RX.match(n):
        raise SpecError(
            f"bad resource name {name!r}: segments of a-z 0-9 . _ -, "
            f"separated by /, e.g. solidpc/gpu0")
    return n


def root(name: str) -> str:
    return name.split("/", 1)[0]


def is_ancestor(a: str, b: str) -> bool:
    """``a`` strictly contains ``b`` (``solidpc`` ⊃ ``solidpc/gpu0``)."""
    return b.startswith(a + "/")


def parse_mode(text: str) -> str:
    mode = _MODE_ALIASES.get(str(text or "").strip().lower())
    if mode is None:
        raise SpecError(f"bad mode {text!r}: shared, exclusive or quiet")
    return mode


@dataclass(frozen=True)
class Item:
    resource: str
    mode: str = EXCLUSIVE
    units: int = 1

    def as_list(self) -> list:
        return [self.resource, self.mode, self.units]

    def __str__(self) -> str:
        unit = f":{self.units}" if self.units != 1 else ""
        return f"{self.resource}:{self.mode}{unit}"


def parse_item(spec: str, default_mode: str = EXCLUSIVE) -> Item:
    """``RES[:MODE[:UNITS]]`` — ``solidpc/gpu0``, ``solidpc:quiet``,
    ``ollama-cloud:shared:2``."""
    parts = str(spec or "").strip().split(":")
    if not parts or not parts[0]:
        raise SpecError(f"empty resource spec {spec!r}")
    if len(parts) > 3:
        raise SpecError(f"bad resource spec {spec!r}: RES[:MODE[:UNITS]]")
    mode = parse_mode(parts[1]) if len(parts) > 1 and parts[1] else default_mode
    units = 1
    if len(parts) == 3:
        try:
            units = int(parts[2])
        except ValueError:
            raise SpecError(f"bad units in {spec!r}") from None
        if units < 1:
            raise SpecError(f"units must be >= 1 in {spec!r}")
    return Item(normalize(parts[0]), mode, units)


def items_from(raw: Iterable) -> tuple[Item, ...]:
    """Items from their stored ``[[res, mode, units], …]`` form."""
    out = []
    for r in raw or ():
        res, mode, units = (list(r) + [EXCLUSIVE, 1])[:3]
        out.append(Item(normalize(res), parse_mode(mode), int(units or 1)))
    return tuple(out)


@dataclass
class Claim:
    """One request: its items, who made it and where it stands."""
    id: str
    seq: int
    items: tuple[Item, ...]
    state: str = "waiting"            # waiting | granted
    session_id: str = ""
    alias: str = ""
    host: str = ""
    pid: Optional[int] = None
    pid_started: Optional[float] = None
    reason: str = ""
    cwd: str = ""
    created_at: str = ""
    granted_at: str = ""
    renewed_at: str = ""
    expires_at: str = ""
    lease_s: int = 0
    #: Hold time asked for; ``expires_at`` is set from it at the grant.
    ttl_s: int = 0
    #: Does timing matter to the holder? True: a measurement, keep load
    #: off it; False: use beside it freely (copy a file, light work);
    #: None: not stated. A quiet claim is always True (:func:`perf_of`).
    perf: Optional[bool] = None
    #: Authorized to go ahead of the queue: granted as soon as it conflicts
    #: with nothing held, postponing the waiters it is in the way of. Needs
    #: a TTL, which bounds the postponement.
    jump: bool = False
    extra: dict = field(default_factory=dict)

    @property
    def owner(self) -> str:
        """``alias@host``, plus the session's short id: two sessions in
        one directory share an alias."""
        who = f"{self.alias or '?'}@{self.host or '?'}"
        return f"{who}#{self.session_id[:6]}" if self.session_id else who

    def label(self) -> str:
        return ", ".join(str(i) for i in self.items)


def perf_of(claim: "Claim") -> Optional[bool]:
    """Whether timing matters to ``claim``'s holder: always for a quiet
    claim (that is what quiet means), else what the holder stated, None
    when nothing was."""
    if any(i.mode == QUIET for i in claim.items):
        return True
    return claim.perf


def perf_tag(claim: "Claim") -> str:
    """The bracketed word ``status`` shows for :func:`perf_of`."""
    return {True: "perf-sensitive", False: "not perf-sensitive",
            None: "perf not stated"}[perf_of(claim)]


def perf_holder_in(claims: Iterable["Claim"], host: str, *,
                   mine: Optional[Callable[["Claim"], bool]] = None
                   ) -> Optional["Claim"]:
    """The first claim on ``host`` whose timing matters (:func:`perf_of`),
    skipping the caller's own (``mine``). The one reading behind
    ``api.perf_holder``, ``claude-hooks-res perf-check`` and the network
    API's ``perf-check``."""
    host = host.lower()
    for c in claims:
        if mine is not None and mine(c):
            continue
        if perf_of(c) and any(root(it.resource) == host for it in c.items):
            return c
    return None


def check_perf(items: Sequence[Item], perf: Optional[bool]) -> None:
    """Refuse a quiet claim declared not performance-sensitive."""
    if perf is False and any(i.mode == QUIET for i in items):
        raise SpecError("a quiet claim is performance-sensitive by "
                        "definition; drop --no-perf or claim shared / "
                        "exclusive")


def items_conflict(a: Item, b: Item) -> bool:
    """Can ``a`` and ``b``, held by two different claims, not coexist?
    Capacity is separate (:func:`blocker`)."""
    if a.mode == QUIET or b.mode == QUIET:
        return root(a.resource) == root(b.resource)
    if a.resource == b.resource:
        return not (a.mode == SHARED and b.mode == SHARED)
    if is_ancestor(a.resource, b.resource):
        return a.mode == EXCLUSIVE
    if is_ancestor(b.resource, a.resource):
        return b.mode == EXCLUSIVE
    return False


@dataclass(frozen=True)
class Block:
    """Why a claim cannot be granted now."""
    item: Item
    by: Optional[Claim]          # the conflicting claim, None for capacity
    kind: str                    # "conflict" | "capacity" | "queue"
    detail: str = ""
    #: Queue blocks only: the longest TTL that would let the claim go
    #: ahead now (backfill); NEVER = any TTL; None = not known.
    ttl_limit_s: Optional[float] = None

    def describe(self) -> str:
        if self.kind == "capacity":
            return f"{self.item.resource} is at capacity ({self.detail})"
        who = self.by.owner if self.by else "?"
        why = (f" — {self.by.reason}" if self.by and self.by.reason else "")
        verb = "queued before you by" if self.kind == "queue" else "held by"
        text = (f"{self.item} conflicts with "
                f"{self.by.label() if self.by else '?'} {verb} {who}{why}")
        return text + self.backfill_hint()

    def backfill_hint(self) -> str:
        """How to go ahead of the queue without delaying it, or ''."""
        lim = self.ttl_limit_s
        if self.kind != "queue" or lim is None:
            return ""
        if lim == NEVER:
            return ("; it waits on a holder with no end, so a claim with any "
                    "--ttl would be granted now without delaying it")
        if lim < 60:
            return ""
        return (f"; a claim with --ttl {int(lim // 60)}m or less would be "
                f"granted now without delaying it")


def blocker(claim: Claim, others: Sequence[Claim],
            capacity: dict[str, int], *, kind: str = "conflict"
            ) -> Optional[Block]:
    """The first reason ``claim`` cannot be held next to ``others``."""
    for it in claim.items:
        for other in others:
            if other.id == claim.id:
                continue
            for ot in other.items:
                if items_conflict(it, ot):
                    return Block(it, other, kind)
        cap = capacity.get(it.resource)
        if it.mode == SHARED and cap is not None:
            load = sum(ot.units for other in others if other.id != claim.id
                       for ot in other.items
                       if ot.resource == it.resource and ot.mode == SHARED)
            if load + it.units > cap:
                return Block(it, None, "capacity",
                             f"{load}/{cap} units in use or queued ahead, "
                             f"{it.units} asked")
    return None


EndOf = Callable[[Claim], Optional[float]]


def _conflicts(a: Claim, b: Claim) -> bool:
    return a.id != b.id and any(items_conflict(i, j)
                                for i in a.items for j in b.items)


def _in_the_way(claim: Claim, of: Claim, capacity: dict[str, int]) -> bool:
    """Would ``claim``, held, keep ``of`` from starting: a conflict, or a
    share of a resource with a capacity that ``of`` also shares."""
    if _conflicts(claim, of):
        return True
    capped = {i.resource for i in of.items
              if i.mode == SHARED and i.resource in capacity}
    return any(i.mode == SHARED and i.resource in capped for i in claim.items)


def _free_from(claim: Claim, held: Sequence[Claim], ends: dict[str, float],
               capacity: dict[str, int], now: float) -> float:
    """The earliest moment the holders let ``claim`` in: every holder it
    conflicts with gone, and enough capacity freed on each capped item."""
    t = now
    for h in held:
        if _conflicts(claim, h):
            t = max(t, ends.get(h.id, NEVER))
    for it in claim.items:
        cap = capacity.get(it.resource)
        if it.mode != SHARED or cap is None:
            continue
        uses = sorted(((ends.get(h.id, NEVER), ot.units) for h in held
                       if h.id != claim.id for ot in h.items
                       if ot.resource == it.resource and ot.mode == SHARED),
                      key=lambda e: e[0])
        load = sum(u for _, u in uses)
        for end, units in uses:
            if load + it.units <= cap:
                break
            load -= units
            t = max(t, end)
    return t


def plan(granted: Sequence[Claim], waiting: Sequence[Claim],
         capacity: dict[str, int], *, now: Optional[float] = None,
         end_of: Optional[EndOf] = None, allow_jump: bool = True
         ) -> tuple[list[Claim], dict[str, float]]:
    """The waiting claims to grant now, in ``seq`` order, and each claim
    left waiting's reservation (the earliest it could start; see the
    module's **Backfill**).

    FIFO among conflicting claims: a claim waits behind every earlier
    waiting claim it is in the way of, even when that one is itself
    blocked, which is what keeps an exclusive request from starving —
    unless its TTL ends by that claim's reservation, or it is a ``jump``
    claim. Without ``now`` no claim backfills (strict FIFO).

    A reservation assumes every claim holds its full TTL: holders until
    their end, an earlier waiter in the way from its own reservation for
    its TTL (no TTL: never done).
    """
    end_of = end_of or (lambda c: None)
    ends = {c.id: (end_of(c) or NEVER) for c in granted}
    held = list(granted)
    ahead: list[Claim] = []
    reserved: dict[str, float] = {}
    out: list[Claim] = []
    for w in sorted(waiting, key=lambda c: c.seq):
        in_way = [a for a in ahead if _in_the_way(w, a, capacity)]
        free = blocker(w, held, capacity) is None
        if free and (not in_way or (allow_jump and w.jump)):
            ok = True
        elif free and now is not None and w.ttl_s > 0:
            ok = all(now + w.ttl_s <= reserved[a.id] for a in in_way)
        else:
            ok = False
        if ok:
            out.append(w)
            held.append(w)
            ends[w.id] = now + w.ttl_s if (now is not None
                                           and w.ttl_s > 0) else NEVER
            continue
        if now is not None:
            reserved[w.id] = _reservation(w, held, ends, ahead, reserved,
                                          capacity, now)
        ahead.append(w)
    if now is not None and any(c.jump for c in out):
        # A jump granted later in the pass moves earlier waiters' starts:
        # reserve again against everything granted now.
        reserved = {}
        for w in ahead:
            reserved[w.id] = _reservation(
                w, held, ends, [a for a in ahead if a.seq < w.seq], reserved,
                capacity, now)
    return out, reserved


def _reservation(w: Claim, held: Sequence[Claim], ends: dict[str, float],
                 ahead: Sequence[Claim], reserved: dict[str, float],
                 capacity: dict[str, int], now: float) -> float:
    """``w``'s earliest start: the holders let it in, and every earlier
    waiter in its way has started and held its TTL (no TTL: never done)."""
    t = _free_from(w, held, ends, capacity, now)
    for a in ahead:
        if _conflicts(w, a):
            t = max(t, reserved[a.id] + a.ttl_s if a.ttl_s > 0 else NEVER)
    return t


def postponed(before: dict[str, float], after: dict[str, float]
              ) -> dict[str, tuple[float, float]]:
    """Waiters whose reservation moved later (by more than a second):
    ``{id: (was, now)}``."""
    return {cid: (before[cid], t) for cid, t in after.items()
            if cid in before and t > before[cid] + 1.0}


def decide(granted: Sequence[Claim], waiting: Sequence[Claim],
           capacity: dict[str, int], *, now: Optional[float] = None,
           end_of: Optional[EndOf] = None) -> list[Claim]:
    """The waiting claims to grant now, in ``seq`` order (:func:`plan`)."""
    return plan(granted, waiting, capacity, now=now, end_of=end_of)[0]


def backfill_limit(claim: Claim, granted: Sequence[Claim],
                   waiting: Sequence[Claim], capacity: dict[str, int], *,
                   now: float, end_of: Optional[EndOf] = None
                   ) -> Optional[float]:
    """The latest end ``claim`` may have and still go ahead of the earlier
    waiters it is in the way of (:data:`NEVER`: any finite one); None when
    it is in no earlier waiter's way."""
    earlier = [w for w in waiting if w.seq < claim.seq and w.id != claim.id]
    others = [g for g in granted if g.id != claim.id]
    _, reserved = plan(others, earlier, capacity, now=now, end_of=end_of)
    limits = [reserved[w.id] for w in earlier
              if w.id in reserved and _in_the_way(claim, w, capacity)]
    return min(limits) if limits else None


def extend_limit(claim: Claim, live: Sequence[Claim],
                 capacity: dict[str, int], *, now: float,
                 end_of: Optional[EndOf] = None) -> Optional[float]:
    """How late a granted ``claim`` may end: a claim that went ahead of an
    earlier waiter (backfill) must still be gone by that waiter's
    reservation. None: no limit."""
    granted = [c for c in live if c.state == "granted"]
    waiting = [c for c in live if c.state == "waiting"]
    return backfill_limit(claim, granted, waiting, capacity, now=now,
                          end_of=end_of)


def why_waiting(claim: Claim, granted: Sequence[Claim],
                waiting: Sequence[Claim], capacity: dict[str, int], *,
                now: Optional[float] = None,
                end_of: Optional[EndOf] = None) -> Optional[Block]:
    """What a waiting claim is waiting for: a holder first, else an
    earlier claim in the queue — with, given ``now``, the longest TTL
    that would let it go ahead (``Block.ttl_limit_s``)."""
    b = blocker(claim, granted, capacity)
    if b is not None:
        return b
    earlier = [w for w in waiting if w.seq < claim.seq]
    b = blocker(claim, list(granted) + earlier, capacity, kind="queue")
    if b is None or now is None:
        return b
    limit = backfill_limit(claim, granted, waiting, capacity, now=now,
                           end_of=end_of)
    if limit is None:
        return b
    return Block(b.item, b.by, b.kind, b.detail,
                 ttl_limit_s=(NEVER if limit == NEVER
                              else max(0.0, limit - now)))


@dataclass
class Forecast:
    """What a claim asked now would get, without asking (the network API's
    ``forecast``, for agents deciding whether to queue, come back or skip).

    ``start`` is the reservation :func:`plan` gives the probe as the last
    waiter: ``now`` when it would be granted at once, :data:`NEVER` when
    something ahead of it has no end. It is a lower bound — holders may
    finish early, and only a jump or an extension moves it later.
    """
    now: float
    grantable: bool
    start: float
    #: ``[(item, [claims in its way])]``, in the probe's item order: holders
    #: first, then earlier waiters (capacity is named by a ``None`` entry).
    items: list = field(default_factory=list)
    #: Earlier waiters the probe would queue behind.
    queue_ahead: int = 0
    #: The longest TTL granted now without delaying anyone: NEVER = any;
    #: None = no such TTL (a holder is in the way) or nothing to pass.
    backfill_ttl_s: Optional[float] = None

    @property
    def bounded(self) -> bool:
        return self.start != NEVER

    @property
    def wait_s(self) -> Optional[float]:
        return None if not self.bounded else max(0.0, self.start - self.now)


def forecast(probe: Claim, granted: Sequence[Claim],
             waiting: Sequence[Claim], capacity: dict[str, int], *,
             now: float, end_of: Optional[EndOf] = None) -> Forecast:
    """What ``probe`` (its items, TTL and ``jump``) would get if it were
    requested now, behind every claim already waiting. Writes nothing and
    decides through :func:`plan`, so it can never disagree with a grant."""
    probe = Claim(**{**probe.__dict__,
                     "seq": max([c.seq for c in [*granted, *waiting]],
                                default=0) + 1,
                     "state": "waiting", "extra": {}})
    grants, reserved = plan(granted, [*waiting, probe], capacity, now=now,
                            end_of=end_of)
    grantable = any(c.id == probe.id for c in grants)
    # Claims granted in the same pass ahead of the probe hold too.
    held_now = [*granted, *(c for c in grants if c.id != probe.id)]
    queued = [w for w in waiting if w.id not in {c.id for c in grants}]
    per_item = []
    for it in probe.items:
        one = Claim(id=probe.id, seq=probe.seq, items=(it,))
        ways = [c for c in held_now if _conflicts(one, c)]
        if blocker(one, held_now, capacity) is not None and not ways:
            ways.append(None)               # capacity, no single holder
        ways += [w for w in queued if _in_the_way(one, w, capacity)]
        per_item.append((it, ways))
    ahead = [w for w in queued if _in_the_way(probe, w, capacity)]
    limit = None
    if not grantable and blocker(probe, held_now, capacity) is None and ahead:
        lim = backfill_limit(probe, granted, [*waiting, probe], capacity,
                             now=now, end_of=end_of)
        if lim is not None:
            limit = NEVER if lim == NEVER else max(0.0, lim - now)
    return Forecast(now=now, grantable=grantable,
                    start=now if grantable else reserved.get(probe.id, NEVER),
                    items=per_item, queue_ahead=len(ahead),
                    backfill_ttl_s=limit)


def covers(held: Claim, wanted: Sequence[Item]) -> bool:
    """Does ``held`` already give everything ``wanted`` asks for (same
    resources, at least as strong a mode)?"""
    have = {i.resource: i for i in held.items}
    quiet_roots = {root(i.resource) for i in held.items if i.mode == QUIET}
    for w in wanted:
        if root(w.resource) in quiet_roots:
            continue                # the whole host is already ours
        h = have.get(w.resource)
        if h is None or _STRENGTH[h.mode] < _STRENGTH[w.mode]:
            return False
        if h.mode == SHARED and w.mode == SHARED and h.units < w.units:
            return False
    return True
