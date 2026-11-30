"""The resource MCP tools, on the memory servers every session already has.

A tool call cannot block for the hours a GPU may stay busy, so waiting is
the CLI's job: ``resource-acquire`` with ``queue: true`` books the claim
and answers with the exact background command (``claude-hooks-res wait
--claim <id>``) whose exit is the session's notification. Everything else
— status, release, check, definitions, history — is here.
"""
from __future__ import annotations

import logging
import time
from typing import Optional

from claude_hooks.resources import model
from claude_hooks.resources.model import Claim, SpecError


def _end_of(c: Claim):
    """A granted claim's end (``ResourceStore.end_of``, imported late)."""
    from claude_hooks.resources.store import ResourceStore
    return ResourceStore.end_of(c)

log = logging.getLogger("claude_hooks.resources.tools")

TOOL_NAMES = ("resource-status", "resource-acquire", "resource-release",
              "resource-extend", "resource-check", "resource-define",
              "resource-events")

_SPECS = {"type": "array", "items": {"type": "string"},
          "description": "RES[:MODE[:UNITS]] each, e.g. solidpc/gpu0, "
                         "solidpc:quiet, ollama-cloud:shared:2. MODE is "
                         "shared, exclusive (default) or quiet. All of them "
                         "form one claim, granted together or not at all."}


def tool_catalog() -> list[dict]:
    return [
        {"name": "resource-status",
         "description": (
             "Who holds which host / GPU / pod / cloud resource and who is "
             "queued for what, across every session and host. Check it "
             "before using a shared machine instead of asking by mail."),
         "inputSchema": {"type": "object", "properties": {}}},
        {"name": "resource-acquire",
         "description": (
             "Claim resources before using them (a GPU for a run, a host "
             "kept quiet for a performance measurement, units of the cloud "
             "account). Granted now, or BUSY naming the holder. With "
             "queue=true a busy claim stays booked and the answer gives the "
             "command to run in the background: it exits the moment the "
             "claim is granted. A claim lasts until resource-release, its "
             "ttl, or the end of this session."),
         "inputSchema": {"type": "object", "properties": {
             "resources": _SPECS,
             "reason": {"type": "string",
                        "description": "what it is for; shown to others"},
             "ttl": {"type": "string",
                     "description": "end it after this long, e.g. 3h"},
             "perf": {"type": "boolean",
                      "description": (
                          "does timing matter? true: a measurement — others "
                          "keep load off; false: a rebuild or long job — "
                          "others may copy files or do light work beside "
                          "it. Quiet claims are always true. Say it: "
                          "unstated, others must guess.")},
             "queue": {"type": "boolean",
                       "description": "keep the booking when busy"},
             "jump": {"type": "boolean",
                      "description": (
                          "go ahead of the queue — only when the operator "
                          "authorized it. Needs ttl. Granted as soon as "
                          "nothing held conflicts; queued claims are "
                          "postponed and their waiters told.")}},
             "required": ["resources", "reason"]}},
        {"name": "resource-release",
         "description": (
             "Release this session's claims: by claim id, by resource name, "
             "or all. Release as soon as the work is done — waiters are "
             "woken at once."),
         "inputSchema": {"type": "object", "properties": {
             "claims": {"type": "array", "items": {"type": "string"}},
             "resources": {"type": "array", "items": {"type": "string"}},
             "all": {"type": "boolean"}}}},
        {"name": "resource-extend",
         "description": (
             "Give this session's claims more time in place: the claim keeps "
             "its id and its place, which a release + acquire would hand to "
             "the next waiter. ttl = end that long from now, by = that much "
             "after its current end; never shortens. Waiters behind it are "
             "told the new end."),
         "inputSchema": {"type": "object", "properties": {
             "claims": {"type": "array", "items": {"type": "string"}},
             "resources": {"type": "array", "items": {"type": "string"}},
             "all": {"type": "boolean"},
             "ttl": {"type": "string", "description": "e.g. 2h"},
             "by": {"type": "string", "description": "e.g. 1h"},
             "jump": {"type": "boolean",
                      "description": (
                          "extend past a queued claim's expected start, "
                          "postponing it (operator-authorized only); "
                          "without it a claim that went ahead of the queue "
                          "is capped there")}}}},
        {"name": "resource-check",
         "description": "Would these resources be granted now? Books "
                        "nothing.",
         "inputSchema": {"type": "object", "properties": {
             "resources": _SPECS}, "required": ["resources"]}},
        {"name": "resource-define",
         "description": (
             "Give a resource a capacity (shared units, e.g. ollama-cloud "
             "= 3 connections) and/or a description. capacity 0 removes the "
             "definition."),
         "inputSchema": {"type": "object", "properties": {
             "name": {"type": "string"},
             "capacity": {"type": "integer"},
             "description": {"type": "string"}},
             "required": ["name"]}},
        {"name": "resource-events",
         "description": "Recent grants, releases, expiries and holder "
                        "exits.",
         "inputSchema": {"type": "object", "properties": {
             "limit": {"type": "integer"}}}},
    ]


def _names(a: dict, key: str, singular: str) -> list[str]:
    """``a[key]`` as a list, also from a bare string or the singular key:
    ``{"resource": "solidpc/gpu0"}`` was refused four times as "a claim
    needs at least one resource" (xollama session, 2026-10-23)."""
    out: list[str] = []
    for k in (key, singular):
        v = a.get(k)
        if isinstance(v, str):
            out += [x for x in v.replace(",", " ").split() if x]
        elif isinstance(v, (list, tuple)):
            out += [str(x) for x in v if str(x).strip()]
    return out


def _proc_of(owner) -> dict:
    """The process an owner follows, for the store's ownership test."""
    return {"pid": owner.pid, "pid_started": owner.pid_started}


def _line(c: Claim) -> str:
    since = (c.granted_at or c.created_at)[:19].replace("T", " ")
    ttl = (f", until {c.expires_at[:19].replace('T', ' ')}" if c.expires_at
           else f", for {c.ttl_s // 60} min once granted" if c.ttl_s else "")
    why = f" — {c.reason}" if c.reason else ""
    return (f"{c.label()} [{c.owner}, since {since} UTC{ttl}, id {c.id}, "
            f"{model.perf_tag(c)}]{why}")


def _perf_arg(a: dict):
    """``perf`` as True / False / None; strings from loose callers too."""
    v = a.get("perf")
    if isinstance(v, bool) or v is None:
        return v
    text = str(v).strip().lower()
    if text in ("true", "yes", "1", "on"):
        return True
    if text in ("false", "no", "0", "off"):
        return False
    raise SpecError(f"perf must be true or false, not {v!r}")


def _bool(v) -> bool:
    if isinstance(v, bool) or v is None:
        return bool(v)
    return str(v).strip().lower() in ("true", "yes", "1", "on")


class ResourceTools:
    """The tools bound to the session this server runs for."""

    def __init__(self, store_fn=None, owner_fn=None):
        from claude_hooks.resources import api
        self._store_fn = store_fn or api.store
        self._owner_fn = owner_fn or api.owner_here

    def call(self, name: str, args: Optional[dict]) -> str:
        args = args or {}
        try:
            return self._call(name, args)
        except SpecError as e:
            return f"Not done: {e}"
        except Exception as e:      # an outage must read as one
            log.warning("resource tool %s failed", name, exc_info=True)
            return (f"The resource store is unreachable ({type(e).__name__}: "
                    f"{e}). Nothing was claimed or released.")

    def _call(self, name: str, a: dict) -> str:
        st = self._store_fn()
        if name == "resource-status":
            outs, _, _ = st.status()
            if not outs:
                return "Nothing held, nobody waiting."
            lines = []
            for o in outs:
                if o.granted:
                    lines.append("HELD   " + _line(o.claim))
                else:
                    lines.append(f"WAIT#{o.position} " + _line(o.claim))
                    if o.block:
                        lines.append(f"       waiting: {o.block.describe()}")
                    if o.starts_at is not None:
                        from claude_hooks.resources.store import when
                        lines.append(f"       expected start: "
                                     f"{when(o.starts_at)}")
            return "\n".join(lines)
        if name == "resource-acquire":
            from claude_hooks.resources.cli import parse_duration
            items = [model.parse_item(s)
                     for s in _names(a, "resources", "resource")]
            owner = self._owner_fn()
            out = st.request(items, owner, reason=str(a.get("reason") or ""),
                             ttl_s=parse_duration(a.get("ttl")),
                             perf=_perf_arg(a), jump=_bool(a.get("jump")))
            if out.granted:
                verb = "ALREADY HELD" if out.reused else "GRANTED"
                hint = ("" if model.perf_of(out.claim) is not None else
                        " Timing not stated: pass perf=true for a "
                        "measurement or perf=false so others know they may "
                        "work beside it.")
                from claude_hooks.resources.store import when
                moved = "".join(
                    f"\nPOSTPONED {w.id}: {w.label()} of {w.owner} — "
                    f"expected start {when(t)} (was {when(was)}); its "
                    f"waiter is told." for w, was, t in out.postponed)
                return (f"{verb} {out.claim.id}: {out.claim.label()} "
                        f"[{model.perf_tag(out.claim)}]. Release with "
                        f"resource-release when done.{hint}{moved}")
            why = out.block.describe() if out.block else "busy"
            if a.get("queue"):
                note = ("\nNOTE: blocked by a claim of this same session — "
                        "release that one first." if out.self_blocked else "")
                return (f"QUEUED {out.claim.id} at position {out.position}: "
                        f"{why}.{note}\nRun this as a background command; it "
                        f"exits as soon as the claim is granted (or, booking "
                        f"kept, with code 4 when the claim ahead is "
                        f"extended or the booking is postponed):\n"
                        f"  claude-hooks-res wait --claim {out.claim.id}")
            st.release([out.claim.id], session_id=owner.session_id,
                       event="cancelled")
            return (f"BUSY: {why}.\nTo book it and be woken when it is free, "
                    f"call again with queue=true.")
        if name == "resource-release":
            owner = self._owner_fn()
            ids = _names(a, "claims", "claim")
            names = [model.parse_item(s).resource
                     for s in _names(a, "resources", "resource")]
            if not ids and not names and not a.get("all"):
                return "Name claims, resources, or all=true."
            if ids:
                done, refused = st.release(ids, session_id=owner.session_id,
                                           **_proc_of(owner))
            else:
                done, refused = st.release(session_id=owner.session_id,
                                           resources=names,
                                           **_proc_of(owner))
            lines = [f"RELEASED {c.id}: {c.label()}" for c in done]
            lines += [f"REFUSED {c.id}: held by {c.owner}, not this session"
                      for c in refused]
            return "\n".join(lines) or "Nothing of this session to release."
        if name == "resource-extend":
            from claude_hooks.resources.cli import parse_duration
            ttl, by = parse_duration(a.get("ttl")), parse_duration(a.get("by"))
            owner = self._owner_fn()
            ids = _names(a, "claims", "claim")
            names = [model.parse_item(s).resource
                     for s in _names(a, "resources", "resource")]
            if not ids and not names and not a.get("all"):
                return "Name claims, resources, or all=true."
            done, refused = st.extend(ids, session_id=owner.session_id,
                                      resources=names, ttl_s=ttl, by_s=by,
                                      jump=_bool(a.get("jump")),
                                      **_proc_of(owner))
            lines = [(f"EXTENDED {c.id}: {c.label()} until "
                      f"{c.expires_at[:19].replace('T', ' ')} UTC (was "
                      f"{was[:19].replace('T', ' ') or 'no end'})"
                      + (f" — {c.extra['extend_capped']}"
                         if c.extra.get("extend_capped") else ""))
                     if c.state == "granted" else
                     f"EXTENDED {c.id}: {c.label()} for {c.ttl_s // 60} min "
                     f"once granted" for c, was in done]
            lines += [f"REFUSED {c.id}: {c.extra['extend_capped']}"
                      if c.extra.get("extend_capped") else
                      f"REFUSED {c.id}: held by {c.owner}, not this session"
                      for c in refused]
            return "\n".join(lines) or ("Nothing to extend: no claim of this "
                                        "session that would end later.")
        if name == "resource-check":
            items = tuple(model.parse_item(s)
                          for s in _names(a, "resources", "resource"))
            outs, capacity, _ = st.status()
            probe = Claim(id="?", seq=1 << 62, items=items)
            b = model.why_waiting(probe, [o.claim for o in outs if o.granted],
                                  [o.claim for o in outs if not o.granted],
                                  capacity, now=time.time(),
                                  end_of=_end_of)
            return (f"FREE: {probe.label()}" if b is None
                    else f"BUSY: {b.describe()}")
        if name == "resource-define":
            cap = a.get("capacity")
            if cap is not None and int(cap) == 0:
                ok = st.undefine(a["name"])
                return "Removed." if ok else "No such definition."
            st.define(a["name"], capacity=int(cap) if cap else None,
                      description=str(a.get("description") or ""))
            return f"Defined {model.normalize(a['name'])}."
        if name == "resource-events":
            rows = st.events(int(a.get("limit") or 30))
            return "\n".join(
                f"{e['at'][:19].replace('T', ' ')} {e['event']} {e['items']} "
                f"{e['alias']}@{e['host']} {e['detail']}"
                for e in reversed(rows)) or "No events."
        return f"Unknown tool {name}."


def resources_enabled(config: Optional[dict] = None) -> bool:
    """On unless ``hooks.resources.enabled`` is false."""
    if config is None:
        try:
            from claude_hooks.config import load_config
            config = load_config()
        except Exception:
            return True
    section = ((config or {}).get("hooks") or {}).get("resources") or {}
    return bool(section.get("enabled", True))
