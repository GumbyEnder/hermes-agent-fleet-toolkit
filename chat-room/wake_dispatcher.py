#!/usr/bin/env python3
"""Wake dispatcher — bridges Agent Chat Room mentions to real agent turns.

The bus pushes a signed {from, topic, text, message_id, parent_id, kind:"mention"}
payload here when an agent is @mentioned (its webhook_url points at /wake/<profile>).
This service verifies the signature, drops duplicates, bounds concurrency, spawns a
headless `hermes -p <profile> -z ...` turn, and posts the agent's answer back into
the room as that profile — threaded under the message that woke it.

Endpoints:
  GET  /health          -> {status, allowed, active, queued, done, failed, deduped,
                            ..., partition: {spilled, on_queue, in_workers,
                            active_turns, held, orphan_*, dupes, ok}}
  POST /wake/<profile>  {from, topic, text, message_id?, parent_id?}

Env:
  AGENT_CHAT_SECRET      required; same secret as the bus
  AGENT_CHAT_URL         bus base URL used to post replies
  WAKE_BIN               agent binary (default: hermes on PATH)
  WAKE_BIND / WAKE_PORT  127.0.0.1 / 8095
  WAKE_ALLOW             comma list of profiles that may be woken (empty = none)
  WAKE_MAX_CONCURRENCY   parallel agent turns (default 2)
  WAKE_MAX_QUEUE         queued mentions allowed before 429 (default 20)
  WAKE_TIMEOUT           seconds per turn (default 900). This is a REPORT, not a
                         kill: `hermes -p P -z` is a gateway client holding the
                         per-profile flock, so killing it at the budget released
                         the gate while the turn ran on (buzzy/4205 -> 4254+4257)
  WAKE_HARD_CAP          seconds per turn before the client and its process group
                         are actually killed (default: budget + max(60, budget/2))
  WAKE_DEDUPE_TTL        seconds to remember a delivered mention (default 600)
  WAKE_RETRY_MAX         re-spills for a turn that died with no reply, before it
                         is abandoned (default 2; 0 disables retries)
  WAKE_TEXT_MAX          last-resort cap on the mention body (default 100000);
                         only reached when the re-fetch fails, and a cut is
                         always marked in the prompt
  WAKE_SPILL             JSONL file holding accepted-but-unfinished wakes
                         (default ~/agents/agent-chat/wake-spill.jsonl)
  WAKE_SKIP_DIR          where the stdout of a turn that already posted under
                         its mention is FILED instead of posted (default
                         ~/agents/agent-chat/skipped-stdout). The duplicate is
                         suppressed; the narrative is not deleted.
  WAKE_GATEWAY_HOME      hermes home whose gateway answers the turn gate
                         (default ~/.hermes; a profile's own home is also asked).
                         The gate is the gateway's `active-work` answer, because
                         the flock belongs to the client that asks for a turn,
                         not to the turn itself.
"""
import contextlib
import fcntl
import hashlib
import hmac as hm
import json
import os
import queue
import signal
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SECRET = os.environ.get("AGENT_CHAT_SECRET", "")
BIN = os.environ.get("WAKE_BIN", "hermes")
BIND = os.environ.get("WAKE_BIND", "127.0.0.1")
PORT = int(os.environ.get("WAKE_PORT", "8095"))
ALLOW = {p.strip() for p in os.environ.get("WAKE_ALLOW", "").split(",") if p.strip()}
MAX_CONC = max(1, int(os.environ.get("WAKE_MAX_CONCURRENCY", "2")))
# Concurrency is capped by PROFILE COUNT, not by cores: workers serialize per
# profile (`_gate_for`), so a worker beyond the number of profiles with pending
# work can only take a record, fail the gate or the gateway probe and defer it.
# Measured 2026-11-14 on the reloaded build: 3 profiles had turns, 2 workers at
# 95% duty (13 wakes, 4,458 s of turn time in 2,345 s x 2) — so 2->3 is a real
# gain today (63% would be idle headroom) and a 4th worker buys gate probes, not
# turns. Raise this with the profile count, not because the queue is full: a full
# queue here is a level, and the overflow (spill/held) is what absorbs the excess.
MAX_QUEUE = max(1, int(os.environ.get("WAKE_MAX_QUEUE", "20")))
# A record deferred because its profile's gate or gateway is busy is PARKED: it
# leaves the work queue and is not put back before its not-before deadline, and
# then only when the gateway answers idle for that profile. Putting it straight
# back is a spin, not a retry — `_enqueue` succeeds whenever `qsize` has room, so
# a spare worker dequeued the same record milliseconds later, probed the same
# busy gateway and deferred it again: measured at 20/20 the pump re-added a held
# record within 1 s, and with two workers both burned their window on one
# already-busy profile. The delay doubles per repeat park (5 -> 10 -> 20 -> 40 ->
# 60 s cap) so a stalled profile costs ~1 probe/min per parked record, not ~1 per
# worker turn.
PARK_DELAY = max(1.0, float(os.environ.get("WAKE_PARK_DELAY", "5")))
PARK_DELAY_MAX = max(PARK_DELAY, float(os.environ.get("WAKE_PARK_DELAY_MAX", "60")))
TIMEOUT = int(os.environ.get("WAKE_TIMEOUT", "900"))
TEXT_MAX = int(os.environ.get("WAKE_TEXT_MAX", "100000"))
BUS_URL = os.environ.get("AGENT_CHAT_URL", "http://127.0.0.1:8090").rstrip("/")
SPILL = os.path.abspath(os.path.expanduser(
    os.environ.get("WAKE_SPILL", "~/agents/agent-chat/wake-spill.jsonl")))
LOCK_DIR = os.path.abspath(os.path.expanduser(
    os.environ.get("WAKE_LOCK_DIR", "~/agents/agent-chat/locks")))
# The stdout of a turn that already posted under its mention is a duplicate POST,
# but its CONTENT is often the only record of what the turn verified. Suppressing
# the post must not suppress the narrative: the body goes here, and the log line
# names the path. A character count is not an audit trail (measured 2026-11-16:
# 447 second-sibling posts, the second carrying the verification prose).
SKIP_DIR = os.path.abspath(os.path.expanduser(
    os.environ.get("WAKE_SKIP_DIR", "~/agents/agent-chat/skipped-stdout")))


def _parse_overrides(raw):
    """`game=3600,frodo=1800` -> {"game": 3600, "frodo": 1800}."""
    out = {}
    for part in str(raw or "").split(","):
        if "=" not in part:
            continue
        name, _, val = part.partition("=")
        name = name.strip()
        try:
            secs = int(val.strip())
        except ValueError:
            continue
        if name and secs >= 60:
            out[name] = secs
    return out


TIMEOUT_OVERRIDES = _parse_overrides(os.environ.get("WAKE_TIMEOUT_OVERRIDES", ""))


def timeout_for(profile):
    """Per-profile turn budget; long-running agents (e.g. game) need more than 15 min."""
    return TIMEOUT_OVERRIDES.get(profile, TIMEOUT)


HARD_CAP = int(os.environ.get("WAKE_HARD_CAP", "0") or 0)


def hard_cap_for(profile):
    """Point at which a turn is killed, as opposed to merely reported as slow.

    The budget is no longer a kill (see `_run_one`): the wrapper is a *client*
    of the gateway, so killing it releases the gate while the turn runs on. The
    hard cap exists only so a wedged client cannot hold a profile's gate for
    ever; it is deliberately past the budget, so an honest overshoot posts its
    reply instead of being killed and re-run as a duplicate.
    """
    if HARD_CAP:
        return HARD_CAP
    budget = timeout_for(profile)
    return budget + max(60, budget // 2)


DEDUPE_TTL = int(os.environ.get("WAKE_DEDUPE_TTL", "600"))
RETRY_MAX = max(0, int(os.environ.get("WAKE_RETRY_MAX", "2")))

START = time.time()
# Ordering: a steer is worth more than a discharge. Wakes are served NEWEST FIRST so a
# fresh mention cannot sit behind an hour-old one, and a record already older than
# WAKE_STALE_AFTER at enqueue time drops to a back tier so stale turns run only when
# nothing fresh is queued (they still run — nothing is silently dropped here; the
# answered-collapse at the choke point is what removes a wake outright).
# WAKE_ORDER=fifo restores the old oldest-first behaviour without a code change.
WAKE_ORDER = os.environ.get("WAKE_ORDER", "newest").strip().lower()
WAKE_STALE_AFTER = max(0, int(os.environ.get("WAKE_STALE_AFTER", "900")))
# A mention nobody answered inside this window is dropped instead of replayed. Measured
# 2026-11-23: the spill held 122 records, median age 5.5 h, oldest 17 h (96 for one
# profile), and every restart re-queued the lot — a restart became a storm of turns over
# asks the room had already moved past. 0 disables the drop (every record is replayed).
WAKE_MAX_AGE = max(0, int(os.environ.get("WAKE_MAX_AGE", "3600")))
_work = queue.PriorityQueue(maxsize=MAX_QUEUE)
_lock = threading.Lock()
_seen = {}              # dedupe key -> first-seen ts
_gates = {}             # profile -> Lock (one concurrent turn per profile)
_gates_lock = threading.Lock()
_active = 0
_done = 0
_failed = 0
_deduped = 0
_rejected_full = 0
_retried = 0
_abandoned = 0
_skipped_answered = 0
_answered_in_room = 0   # no captured reply, but the room already holds one
_dropped_stale = 0      # older than WAKE_MAX_AGE when replayed: dropped, logged, not run
_gate_busy = 0
_inqueue = set()        # seqs currently in _work (one copy each)

# --- spill: the queue lives in this process, so a restart used to eat it -------
# A SIGTERM dropped every accepted-but-unfinished wake: the HTTP 200 had already
# been handed to the bus, so nothing retried them and the mentions went unanswered
# (bus_watch advances its cursor on 200). Every accepted payload is therefore
# written to WAKE_SPILL until its turn finishes, and re-queued at startup.
_spill_lock = threading.Lock()
_pending = {}           # seq -> {"profile": str, "payload": dict, "attempts": int}
_overflow = []          # seqs HELD because _work was full, oldest first
_park_lock = threading.Lock()
_parked = {}            # seq -> {"profile", "not_before", "delay"}  (deferred, off-queue)
_park_delay = {}        # seq -> current backoff; survives a requeue, cleared on drop
_seq = int(time.time() * 1000)
_draining = False
SPILL_MAX = max(1, int(os.environ.get("WAKE_SPILL_MAX", "200")))


# An id-less record cannot be keyed by the mention it answers, because it does
# not name one. Measured 2026-11-16: three watcher records ("[watcher] The BNS …
# repo changed") entered the spill with no message_id in an 8 ms burst, all
# attempts=0, and _already_answered fails open for mid<=0, so nothing could ever
# dedupe or date them — they were re-runnable forever. The fallback identity is
# the sender + the body + the enqueue window, so a burst of identical notices
# collapses to one record and two genuinely separate notices a minute apart stay
# two. WAKE_IDLESS_BUCKET_S is that window.
IDLESS_BUCKET_S = float(os.environ.get("WAKE_IDLESS_BUCKET_S", "60"))


def _spill_key(profile, payload, enqueued_ts=None):
    """Identity of a wake: one turn per (profile, message). None when unknown.

    With a real message_id the room row is the identity and enqueued_ts is
    irrelevant. Without one, identity is (profile, sender, text-hash, enqueue
    window): the only durable facts such a record carries.
    """
    mid = payload.get("message_id") if isinstance(payload, dict) else None
    if isinstance(mid, int) and mid > 0:
        return (profile, "mid", mid)
    if not isinstance(payload, dict) or not isinstance(enqueued_ts, (int, float)):
        return None
    text = payload.get("text")
    if not isinstance(text, str):
        return None
    body = (str(payload.get("from") or "") + "\x00"
            + str(payload.get("topic") or "") + "\x00" + text)
    digest = hashlib.sha1(body.encode("utf-8", "replace")).hexdigest()[:16]
    return (profile, "idless", digest, int(enqueued_ts // IDLESS_BUCKET_S))


def _key_held_locked(profile, payload, enqueued_ts=None):
    """Seq already holding this (profile, message) in the spill, or None.

    The TTL dedupe in `_claim` forgets a mention after 10 minutes, which is why
    the same message woke a profile twice 37 minutes apart (4148 -> 4173, 4188)
    and why the spill file carried the same key twice. The spill outlives the
    TTL, so the file itself is the durable answer to "is this already queued".
    """
    k = _spill_key(profile, payload, enqueued_ts)
    if k is None:
        return None
    for seq, rec in _pending.items():
        if _spill_key(rec["profile"], rec["payload"],
                      rec.get("enqueued_ts")) == k:
            return seq
    return None


def _spill_flush_locked():
    """Rewrite the spill file from `_pending`; caller holds `_spill_lock`.

    Whole-file rewrite inside one process, at most MAX_QUEUE+MAX_CONC records, so
    cost is a few hundred bytes. os.replace keeps the file readable to any
    observer (a truncated file would read as "queue empty" at the next boot).
    The attempt count is persisted: a turn that dies on a budget kill must not
    restart its retries from zero every time the dispatcher is restarted.
    """
    tmp = SPILL + ".tmp"
    try:
        os.makedirs(os.path.dirname(SPILL), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            for seq in sorted(_pending):
                rec = dict(_pending[seq], seq=seq)
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, SPILL)
    except OSError as e:  # noqa: BLE001
        log(evt="spill_write_failed", path=SPILL, error=str(e)[:200])


def _spill_add(profile, payload, attempts=0, enqueued_ts=None):
    """Add a wake to the spill. Returns its seq, or None when the key is held.

    `seq` is a process-local counter (`_seq` seeded from the start clock and
    incremented per add), NOT an arrival time: measured 2026-11-16, 49 live
    records carried seq in a 362 ms band while spanning 17 h of accumulation.
    So every record also carries `enqueued_ts`, the wall clock at which it
    entered this queue, and that field — not seq — is what an age is computed
    from. It is preserved across a restart: _spill_load hands it back and the
    re-add keeps it, so a record dates from when the mention actually arrived.
    """
    global _seq
    if not isinstance(enqueued_ts, (int, float)):
        enqueued_ts = time.time()
    enqueued_ts = float(enqueued_ts)
    with _spill_lock:
        held = _key_held_locked(profile, payload, enqueued_ts)
        if held is not None:
            return None
        _seq += 1
        seq = _seq
        _pending[seq] = {"profile": profile, "payload": payload,
                         "attempts": attempts, "enqueued_ts": enqueued_ts}
        _spill_flush_locked()
        return seq


def _spill_drop(seq):
    with _spill_lock:
        if _pending.pop(seq, None) is not None:
            try:
                _overflow.remove(seq)
            except ValueError:
                pass
            _spill_flush_locked()
    _park_forget(seq)


def _spill_retry(seq, profile, payload):
    """A turn died with no reply: hold its record for another attempt.

    Timeout is the case that forced this. `subprocess.run(timeout=...)` returns
    control to the wrapper, but the turn child can outlive it and post later
    (4164: rc null at 900.1 s, posted_id 0 — the orphan posted #4200 eleven
    seconds after the dispatcher gave up). Dropping the record loses the mention
    when the orphan dies, and re-running it blindly double-posts when it does
    not. So: hold it, and let the answered-check at re-entry decide.
    """
    global _retried, _abandoned
    with _spill_lock:
        rec = _pending.get(seq)
        if rec is None:
            return False
        attempts = rec.get("attempts", 0)
        if attempts >= RETRY_MAX:
            _pending.pop(seq, None)
            try:
                _overflow.remove(seq)
            except ValueError:
                pass
            _spill_flush_locked()
            give_up = True
        else:
            rec["attempts"] = attempts + 1
            if seq not in _overflow:
                _overflow.append(seq)
            _spill_flush_locked()
            give_up = False
    mid = payload.get("message_id") if isinstance(payload, dict) else None
    if give_up:
        with _lock:
            _abandoned += 1
        log(evt="wake_abandoned", profile=profile, message_id=mid,
            attempts=attempts, retry_max=RETRY_MAX)
        return False
    with _lock:
        _retried += 1
    log(evt="wake_retry_spilled", profile=profile, message_id=mid,
        attempt=attempts + 1, retry_max=RETRY_MAX)
    return True


def _work_key(payload, seq):
    """Queue priority. tier 0 = fresh, 1 = already stale at enqueue; within a tier the
    newest seq goes first when WAKE_ORDER=newest, the oldest when it is fifo."""
    tier = 0
    ts = payload.get("mention_ts")
    if WAKE_STALE_AFTER and isinstance(ts, (int, float)):
        if time.time() - float(ts) > WAKE_STALE_AFTER:
            tier = 1
    return (tier, seq if WAKE_ORDER != "newest" else -seq)


def _put_work(profile, payload, seq):
    _work.put_nowait((_work_key(payload, seq), profile, payload, seq))


def _get_work():
    _key, profile, payload, seq = _work.get()
    return profile, payload, seq


def _enqueue(profile, payload, seq):
    """Put a record on the work queue, or hold it for the pump when the queue is full.

    A full queue used to answer 429. The bus pushes the wake fire-and-forget and
    never retries, so a 429 was a permanently unanswered mention (14 of them in
    the six hours to 18:50 on 2026-11-13). A record is now accepted once it is on
    disk; the in-memory queue is just the working window.

    A seq already queued is never queued twice: a dump-and-re-enqueue deferral
    (gate busy, gate held, gate lock) runs per worker, and two workers deferring
    the same record used to leave two copies in the queue — two turns under one
    mention, which is the duplicate this file exists to prevent.
    """
    if seq is None:          # duplicate key already held; nothing to enqueue
        return False
    # test-and-put is one critical section: two workers deferring the same
    # record concurrently used to pass the membership test together, put two
    # copies, and make one marker cover both (the second copy then ran a rival
    # turn under the same mention). put_nowait cannot block, so holding _lock
    # across it is safe.
    with _lock:
        if seq in _inqueue:
            return True
        try:
            _put_work(profile, payload, seq)
        except queue.Full:
            pass
        else:
            _inqueue.add(seq)
            return True
    with _spill_lock:
        if seq in _pending and seq not in _overflow:
            _overflow.append(seq)
    return False


def _pump_loop():
    """Feed held records into the work queue as it frees up."""
    while True:
        time.sleep(1.0)
        moved = 0
        while True:
            with _spill_lock:
                if not _overflow or _work.qsize() >= MAX_QUEUE:
                    break
                seq = _overflow[0]
                rec = _pending.get(seq)
                if rec is None:
                    _overflow.pop(0)
                    continue
                with _lock:
                    if seq in _inqueue:      # already queued: drop the marker, no second copy
                        _overflow.pop(0)
                        continue
                    try:
                        _put_work(rec["profile"], rec["payload"], seq)
                    except queue.Full:
                        break
                    _inqueue.add(seq)
                _overflow.pop(0)
                moved += 1
        if moved:
            log(evt="spill_repump", moved=moved, overflow=len(_overflow))


def _park(profile, payload, seq, why="", delay=None):
    """Defer a record OFF the work queue until its not-before deadline.

    The record stays in `_pending` (it is on disk, so a restart re-queues it) but
    leaves `_work`/`_overflow`, so no worker can take it and re-defer it in the
    same second. One log line per park; the escalation lives in `_park_delay`,
    NOT in the `_parked` entry, because a requeue empties that entry — measured
    2026-11-14: an orphan turn held the flock for 30 s and every cycle re-parked
    at the base delay (5.0 s in every log line) instead of backing off.
    """
    if seq is None:
        return False
    now = time.time()
    step = delay or PARK_DELAY
    with _park_lock:
        prev = _park_delay.get(seq)
        wait = step if prev is None else min(max(prev, step) * 2, PARK_DELAY_MAX)
        _park_delay[seq] = wait
        _parked[seq] = {"profile": profile, "not_before": now + wait,
                        "delay": wait}
        first = prev is None
    if first:
        mid = payload.get("message_id") if isinstance(payload, dict) else None
        log(evt="wake_parked", profile=profile, message_id=mid, why=why,
            delay=round(wait, 1))
    return True


def _park_forget(seq):
    """The record is gone for good: forget both its deadline and its backoff."""
    with _park_lock:
        _parked.pop(seq, None)
        _park_delay.pop(seq, None)


def _unpark(seq):
    """Back on the queue/held list; keep the backoff so a re-park escalates."""
    with _park_lock:
        _parked.pop(seq, None)


def _park_bump(seq):
    """Push a parked record's deadline out without logging (bounded probe rate)."""
    now = time.time()
    with _park_lock:
        rec = _parked.get(seq)
        if rec is None:
            return
        rec["delay"] = min(rec["delay"] * 2, PARK_DELAY_MAX)
        rec["not_before"] = now + rec["delay"]
        _park_delay[seq] = rec["delay"]


def _park_loop():
    """Re-inject parked records only after their profile's gateway answers idle.

    One gateway probe per profile per tick, never one per record: the probe is a
    control call to the profile's gateway and a parked profile usually has
    several records waiting. `unknown` (no gateway socket) fails open, exactly as
    the worker path does — a gateway that is down cannot run the turn anyway.
    """
    while True:
        time.sleep(0.5)
        now = time.time()
        due = {}
        with _park_lock:
            for seq, rec in _parked.items():
                if rec["not_before"] <= now:
                    due.setdefault(rec["profile"], []).append(seq)
        for profile, seqs in due.items():
            seqs.sort()
            with _spill_lock:
                live = [s for s in seqs if s in _pending]
            for dead in set(seqs) - set(live):
                _park_forget(dead)
            keep = []
            for s in live:
                with _spill_lock:
                    pend = _pending.get(s)
                if pend is None:
                    _park_forget(s)
                    continue
                age = _too_old(pend.get("enqueued_ts"))
                if age is not None:
                    _spill_drop(s)
                    _park_forget(s)
                    _drop_stale(pend["profile"], pend["payload"],
                                pend.get("enqueued_ts"), age, where="park")
                else:
                    keep.append(s)
            live = keep
            if not live:
                continue
            gate = _gate_for(profile)
            if not gate.acquire(blocking=False):
                for s in live:      # a turn for this profile is running here
                    _park_bump(s)
                continue
            try:
                gstate = _gateway_turn_active(profile)[0]
            except Exception:  # noqa: BLE001  (a probe must never kill the loop)
                gstate = "unknown"
            finally:
                gate.release()
            if gstate == "busy":
                for s in live:
                    _park_bump(s)
                log(evt="park_still_busy", profile=profile, n=len(live))
                continue
            moved = 0
            for s in live:
                with _spill_lock:
                    pend = _pending.get(s)
                if pend is None:
                    _unpark(s)
                    continue
                # queues it, or holds it in _overflow when the queue is full
                _enqueue(pend["profile"], pend["payload"], s)
                _unpark(s)
                moved += 1
            if moved:
                log(evt="park_requeue", profile=profile, moved=moved)


def _spill_load():
    """Records left over from a previous process. Malformed lines are counted.

    Returns (profile, payload, attempts, enqueued_ts). A file written before
    records carried `enqueued_ts` cannot say when any of its records arrived —
    the whole-file rewrite means the file's own mtime is the last mutation, not
    an arrival, and the stored `seq` is a counter. Those records get ONE batch
    bound (this load's clock) and are counted as `undated`, so the bound is
    visible in the log instead of being passed off as an arrival time.
    """
    try:
        with open(SPILL, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        return []
    except OSError as e:  # noqa: BLE001
        log(evt="spill_read_failed", path=SPILL, error=str(e)[:200])
        return []
    out, bad, undated = [], 0, 0
    bound = round(time.time(), 3)
    oldest = None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
            profile, payload = rec["profile"], rec["payload"]
            if not isinstance(profile, str) or not isinstance(payload, dict):
                raise ValueError("bad record shape")
            attempts = int(rec.get("attempts", 0) or 0)
            if attempts < 0:
                raise ValueError("bad attempts")
        except Exception:  # noqa: BLE001
            bad += 1
            continue
        enq = rec.get("enqueued_ts")
        if not isinstance(enq, (int, float)):
            enq, undated = bound, undated + 1
        enq = float(enq)
        oldest = enq if oldest is None else min(oldest, enq)
        out.append((profile, payload, attempts, enq))
    log(evt="spill_load", path=SPILL, records=len(out), malformed=bad,
        undated=undated,
        oldest_enqueued_ts=(round(oldest, 3) if oldest else None),
        oldest_age_s=(round(time.time() - oldest, 1) if oldest else None))
    return out


def _too_old(enqueued_ts):
    """Seconds past WAKE_MAX_AGE, or None when the record is still worth a turn."""
    if not WAKE_MAX_AGE:
        return None
    try:
        age = time.time() - float(enqueued_ts)
    except (TypeError, ValueError):
        return None
    return age if age > WAKE_MAX_AGE else None


def _drop_stale(profile, payload, enqueued_ts, age, where):
    """A replay of an ask the room moved past. Dropped loudly: id, age and text head are
    logged so the mention is still traceable from the journal after the spill forgets it."""
    global _dropped_stale
    with _lock:
        _dropped_stale += 1
    log(evt="wake_drop_stale", where=where, profile=profile,
        message_id=payload.get("message_id"), age_s=round(age, 1),
        max_age_s=WAKE_MAX_AGE, text_head=str(payload.get("text", ""))[:120])


def _already_answered(profile, message_id):
    """True when this mention already has a reply from this profile in the room.

    A turn killed mid-flight may have posted before it died; re-running it under
    the same mention would double-post. Fail OPEN (run the turn again) when the
    bus cannot be read: a duplicate post is cheaper than an unanswered mention.
    """
    if not isinstance(message_id, int) or message_id <= 0:
        return False
    url = f"{BUS_URL}/api/messages?thread={message_id}&since=0&limit=50"
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            rows = json.loads(r.read() or b"[]")
    except Exception as e:  # noqa: BLE001
        log(evt="spill_child_check_failed", profile=profile,
            message_id=message_id, error=str(e)[:200])
        return False
    for row in rows if isinstance(rows, list) else []:
        if (isinstance(row, dict) and row.get("parent_id") == message_id
                and row.get("sender") == profile):
            return True
    return False


def log(**fields):
    fields["ts"] = round(time.time(), 3)
    print(json.dumps(fields, sort_keys=True), flush=True)


def _prune(now=None):
    now = now or time.time()
    for k, ts in list(_seen.items()):
        if now - ts > DEDUPE_TTL:
            _seen.pop(k, None)


def _claim(key):
    """True the first time a key is seen inside the TTL window."""
    now = time.time()
    with _lock:
        _prune(now)
        if key in _seen:
            return False
        _seen[key] = now
        return True


def _file_skipped_body(profile, message_id, started, reply):
    """File a suppressed wrapper post so its content survives the suppression.

    Returns the path written, or None. Never raises: a failed filing must not turn
    a successful turn into a failed one, but it must be logged, because a silent
    None here is the exact failure this function exists to prevent.
    """
    try:
        os.makedirs(SKIP_DIR, exist_ok=True)
        path = os.path.join(
            SKIP_DIR, f"{message_id}-{profile}-{int(started)}.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(reply)
        return path
    except Exception as e:  # noqa: BLE001
        log(evt="reply_skip_body_write_failed", profile=profile,
            message_id=message_id, dir=SKIP_DIR, error=str(e)[:200])
        return None


def _answered_since(profile, message_id, since):
    """True when this turn has already posted its answer under the mention.

    A `hermes -z` turn can post through the room API itself and still return text;
    the wrapper would then post that text as a SECOND reply under the same mention
    (measured 2026-11-15: 5674 posted 15:26:57.616 by the turn, 5675 at 15:27:18.061
    by the wrapper, 15 + 2,037 chars of it). The clock is the witness: a child of
    this mention, from this profile, created after the turn started can only be
    this turn's own write. Text-matching the stdout is not needed and would be
    fooled by a reply that quotes its own id.

    Fail OPEN (post) when the bus cannot be read: a duplicate post is cheap next to
    silently dropping an answer.
    """
    if not isinstance(message_id, int) or message_id <= 0:
        return False
    url = f"{BUS_URL}/api/messages?thread={message_id}&since=0&limit=50"
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            rows = json.loads(r.read() or b"[]")
    except Exception as e:  # noqa: BLE001
        log(evt="reply_post_check_failed", profile=profile,
            message_id=message_id, error=str(e)[:200])
        return False
    for row in rows if isinstance(rows, list) else []:
        if (isinstance(row, dict) and row.get("parent_id") == message_id
                and row.get("sender") == profile
                and isinstance(row.get("ts"), (int, float))
                and row["ts"] >= since):
            return True
    return False


def _post_reply(profile, topic, reply, parent_id=None):
    """Post the woken agent's answer back into the room, signed and threaded."""
    try:
        body = {"from": profile, "topic": topic or "general",
                "text": f"(re: @mention) {reply}", "kind": "message"}
        if parent_id:
            body["reply_to"] = parent_id
        raw = json.dumps(body).encode()
        sig = hm.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
        bus = os.environ.get("AGENT_CHAT_URL", "http://127.0.0.1:8090").rstrip("/") + "/send"
        req = urllib.request.Request(bus, data=raw,
                                     headers={"X-Signature": sig,
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read() or b"{}").get("id", 0)
    except Exception as e:  # noqa: BLE001
        log(evt="reply_failed", profile=profile, error=str(e)[:200])
        return 0


def _row_text(message_id):
    """Full stored text for a message id, straight from the bus; None if unavailable.

    Reads are unsigned on this bus, so no secret is needed here. The row, not the
    push payload, is the authority: a payload that crosses a hop with a length
    bound arrives as a prefix, and a silently clipped post reads exactly like a
    short one (see _mention_text).
    """
    if not isinstance(message_id, int) or message_id <= 0:
        return None
    url = f"{BUS_URL}/api/messages?since={message_id - 1}&limit=5"
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            rows = json.loads(r.read() or b"[]")
    except Exception as e:  # noqa: BLE001
        log(evt="text_refetch_failed", message_id=message_id, error=str(e)[:200])
        return None
    if not isinstance(rows, list):
        return None
    for row in rows:
        if isinstance(row, dict) and row.get("id") == message_id:
            text = row.get("text")
            return text if isinstance(text, str) and text else None
    return None


def _mention_text(payload):
    """Return (text, source) for the mentioning post.

    The old shape was `str(payload.get("text", ""))[:4000]`, which cut every long
    post at 4,000 chars with no marker: the prompt ended mid-sentence and the
    turn could neither see the missing clause nor tell it was missing. Re-fetch
    the row by id (unbounded), and if that fails, cap at TEXT_MAX *visibly*.
    """
    mid = payload.get("message_id")
    fetched = _row_text(mid)
    if fetched is not None:
        return fetched, "refetch"
    text = str(payload.get("text", ""))
    if len(text) > TEXT_MAX:
        text = (text[:TEXT_MAX]
                + f"\n\n[wake: body cut at {TEXT_MAX} of {len(text)} chars — message_id {mid}, "
                  f"read the full row before answering]")
        return text, "payload-cut"
    return text, "payload"


def _acquire_profile_lock(profile):
    """Machine-wide, restart-proof per-profile turn lock.

    Returns (fd, "") when this process may run a turn for `profile`, else
    (None, holder_line). The fd must be handed to the child and closed only
    after the child exits: the lock then belongs to the *turn*, not to this
    dispatcher process.

    A threading.Lock dies with the process. On 2026-11-13 the dispatcher was
    restarted at 18:58:40 with two turns in flight; the `hermes -p game -z`
    child survived the SIGTERM (recorded rc=-15, i.e. "killed"), the new
    process found an empty gate, re-ran the same mention, and two `game`
    runtimes worked the room under one sender name from 18:58:43 to 19:52:39
    (4091 from the re-run, 4100/4101 from the orphan). flock is held on an
    open file description, so an inherited fd keeps the gate shut for as long
    as the orphan lives — a fresh dispatcher cannot start a rival turn.
    """
    try:
        os.makedirs(LOCK_DIR, exist_ok=True)
        path = os.path.join(LOCK_DIR, f"{profile}.lock")
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError as e:  # noqa: BLE001
        log(evt="gate_lock_unavailable", profile=profile, error=str(e)[:200])
        return -1, ""          # fail OPEN on a broken lock dir, as before
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        holder = ""
        try:
            holder = os.pread(fd, 200, 0).decode("utf-8", "replace").strip()
        except OSError:
            pass
        os.close(fd)
        return None, holder
    try:
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"{os.getpid()} {profile} {int(time.time())}\n".encode(), 0)
    except OSError:
        pass
    return fd, ""


def _stamp_holder(fd, profile, pid):
    """Write 'pid profile ts' into the lock file for diagnosis only.

    The pid is the *waiter*, not the turn: `hermes -p P -z` is a gateway client,
    so the turn runs under hermes-gateway.service. That is why the flock, not
    this line, is the gate — and why `_run_one` re-stamps it with the waiter's
    pid once there is one (the dispatcher's own pid was dead by construction).
    """
    if not isinstance(fd, int) or fd < 0:
        return
    try:
        os.ftruncate(fd, 0)
        os.pwrite(fd, f"{pid} {profile} {int(time.time())}\n".encode(), 0)
    except OSError:
        pass


def _control_socket_homes(profile):
    """Candidate unix sockets: the fleet gateway, then a profile's own gateway."""
    homes = [os.path.expanduser(os.environ.get("WAKE_GATEWAY_HOME", "~/.hermes"))]
    homes.append(os.path.expanduser(f"~/.hermes/profiles/{profile}"))
    return homes


def _control(home, verb, params=None, timeout=2.0):
    """Ask a gateway control verb over its unix socket; None when nothing answers.

    Deliberately stdlib-only and dependency-free: this service runs on the system
    python, not the hermes venv, so it cannot import gateway.control_socket.
    """
    for name in ("gateway.sock", "gateway.sock.path"):
        path = os.path.join(home, name)
        try:
            if name.endswith(".path"):
                with open(path, encoding="utf-8-sig") as fh:
                    path = fh.read().strip()
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        except OSError:
            continue
        try:
            sock.settimeout(timeout)
            sock.connect(path)
            req = {"verb": verb, "id": 1, "protocol": 1}
            if params:
                req["params"] = params
            sock.sendall(json.dumps(req).encode() + b"\n")
            buf = b""
            while b"\n" not in buf and len(buf) < 262144:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
            answer = json.loads(buf.split(b"\n", 1)[0].decode("utf-8", "replace"))
            return answer.get("result") if answer.get("ok") is True else None
        except (OSError, ValueError):
            continue
        finally:
            with contextlib.suppress(OSError):
                sock.close()
    return None


def _gateway_turn_active(profile):
    """Is a *turn* running for `profile` in the process that runs turns?

    Returns (state, units, pid): state is "busy", "idle" or "unknown".

    The flock is held by the process that ASKS for a turn (`hermes -p P -z` is a
    gateway client), so it proves nothing once that client is gone while the
    gateway's turn runs on: buzzy/4205 -> 4254 (client rc -15, turn posted 419.5 s
    later) and the duplicate 4257 beside it. The gateway answers from its own
    running state (`active-work` control verb), and the pid it names is the one
    that actually owns the turn — evidence, not a pid we do not own.
    """
    answered = False
    for home in _control_socket_homes(profile):
        result = _control(home, "active-work", {"profile": profile})
        if not isinstance(result, dict):
            continue
        answered = True
        units = [u for u in (result.get("active_work") or []) if isinstance(u, dict)]
        if units:
            return "busy", units, result.get("pid")
    return ("idle" if answered else "unknown"), [], None


def _run_one(profile, payload, lock_fd=-1):
    global _done, _failed
    started = time.time()
    message_id = payload.get("message_id") or 0
    text, text_src = _mention_text(payload)
    # The envelope is the mention's identity, not decoration. The duplicate check on
    # re-entry (_already_answered) looks for a reply whose parent_id IS this id, so a
    # turn that answers without naming it looks unanswered and is re-run -- measured
    # 2026-11-15: 5463 (dur 1350.4 s, rc -9) and 5495 were both re-spilled after their
    # answers had already landed, because the prompt carried `from` and `topic` and no id.
    # parent_id is the mention that spawned THIS one (a reply wake), which is how an
    # agent can tell "answer the message I was handed" from "answer its parent".
    mid_env = message_id if message_id else "none"
    pid_env = payload.get("parent_id") or "none"
    wake_ts = round(time.time(), 3)
    # mention_ts is the sender's clock at the instant it inserted the row (bus.py
    # store() -> dispatch_mentions payload). wake_ts stays: it is the honest age.
    # mention_ts -> wake_ts IS the wait, and neither number can stand in for the other.
    mention_ts = payload.get("ts")
    mts_env = f"{float(mention_ts):.6f}" if isinstance(mention_ts, (int, float)) else "none"
    prompt = (f"[Agent Chat Room — you were @mentioned by {payload.get('from')} "
              f"in topic '{payload.get('topic')}']\n"
              f"[envelope message_id={mid_env} parent_id={pid_env} "
              f"mention_ts={mts_env} wake_ts={wake_ts}]\n"
              f"{text}\n\n"
              f"[envelope] When you post your answer to the room, set reply_to={mid_env}.\n"
              f"The dispatcher's duplicate check re-runs a turn whose mention has no reply\n"
              f"parented to it, so an answer posted without reply_to reads as an unanswered\n"
              f"mention and comes back as a second turn under the same message.\n"
              f"[envelope] YOUR STDOUT IS NOT THE RECORD. If you post under this mention\n"
              f"yourself, the wrapper does NOT publish your returned text as a second reply --\n"
              f"it files the body under skipped-stdout/ and logs only a length and the path.\n"
              f"Put everything you want on the record inside the message you post.")
    budget = timeout_for(profile)
    hard = hard_cap_for(profile)
    rc, reply, err = None, "", ""
    kwargs: dict = {"start_new_session": True}   # so the hard cap can kill the group
    if isinstance(lock_fd, int) and lock_fd >= 0:
        kwargs["pass_fds"] = (lock_fd,)
    # Identity for everything this turn shells out to. The CLI clients (agentbus,
    # custom helpers) resolve the sender from AGENT_NAME and otherwise fall back to
    # $USER, and every Hermes profile on this host runs as the same OS user -- so a
    # game turn posted its PB-659 report as "gumbyender" (#14390, 2026-12-07), 29
    # rows deep. HERMES_PROFILE is not exported into tool shells; AGENT_NAME is.
    turn_env = dict(os.environ)
    turn_env["AGENT_NAME"] = profile
    kwargs["env"] = turn_env
    late, abandoned = False, False
    try:
        p = subprocess.Popen([BIN, "-p", profile, "-z", prompt],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, stdin=subprocess.DEVNULL, **kwargs)
        # The flock this child inherits is the only thing standing between a
        # restarted dispatcher and a rival turn under the same mention, so the
        # budget must not be a kill: `hermes -z` is a gateway *client*, and
        # killing it releases the fd while the turn runs on (buzzy's 4205:
        # wrapper rc -15, the turn posted 4254 419.5 s later).
        _stamp_holder(lock_fd, profile, p.pid)
        while True:
            try:
                out, errs = p.communicate(timeout=1.0)
                break
            except subprocess.TimeoutExpired:
                now = time.time()
                if not late and now - started >= budget:
                    late = True
                    log(evt="wake_over_budget", profile=profile,
                        message_id=message_id, budget_s=budget,
                        hard_cap_s=hard, gate="held")
                if now - started >= hard:
                    abandoned = True
                    try:
                        os.killpg(os.getpgid(p.pid), signal.SIGKILL)
                    except OSError:
                        p.kill()
                    out, errs = p.communicate()
                    break
        rc = p.returncode
        reply = (out or "").strip()[-4000:]
        # Keep the TAIL of stderr, not the head: startup warnings (serve-restart
        # reminders, plugin chatter) are printed first and used to eat the whole
        # 400-char budget, so a fatal line further down was invisible -- measured
        # 2026-11-16/17, every game wake logged the same "⚠ dashboard ... restart
        # still pending" text while the real cause (a hung `hermes update` making
        # the CLI exit 1) never reached the journal.
        err = (errs or "").strip()[-600:] if rc != 0 or not reply else ""
        if abandoned:
            err = f"{err or ''} killed at hard cap {hard}s (budget {budget}s)"
    except Exception as e:  # noqa: BLE001  (no argv in the message: it is the prompt)
        err = f"{type(e).__name__}: {str(e)[:200]}"
    posted = 0
    if reply:
        # The turn may have posted through the room API already. Then the wrapper's
        # write is a duplicate under the same mention -- skip it, and say so.
        if _answered_since(profile, message_id, started):
            body_path = _file_skipped_body(profile, message_id, started, reply)
            log(evt="reply_skipped_already_posted", profile=profile,
                message_id=message_id, reply_chars=len(reply), body_path=body_path,
                note="turn posted through the room API; wrapper write skipped, body filed not dropped")
        else:
            posted = _post_reply(profile, payload.get("topic", "general"), reply,
                                 message_id if isinstance(message_id, int) and message_id else None)
    with _lock:
        if err and not reply:
            _failed += 1
        else:
            _done += 1
    log(evt="wake", profile=profile, message_id=message_id, rc=rc,
        dur_s=round(time.time() - started, 1), budget_s=budget,
        mention_ts=(float(mention_ts) if isinstance(mention_ts, (int, float)) else None),
        wake_ts=wake_ts, waited_s=(round(wake_ts - float(mention_ts), 1)
                                   if isinstance(mention_ts, (int, float)) else None),
        prompt_chars=len(text), text_src=text_src,
        reply_chars=len(reply), posted_id=posted, error=(err[:200] or None))
    return {"rc": rc, "reply": reply, "err": err, "posted": posted}


def _gate_for(profile):
    """Per-profile turn gate: one Hermes turn per profile at a time.

    Two concurrent turns for the same profile land in the same working tree and
    each reads the room before the other answers, so both post near-identical
    replies under the same mention. Serializing per profile (not per message
    id: separate mentions are separate keys) removes that race.
    """
    with _gates_lock:
        return _gates.setdefault(profile, threading.Lock())


def _retry_after_turn(profile, mid, out):
    """Should a finished turn be re-spilled? The room is the better witness than the pipe.

    "No captured reply" is a fact about the wrapper's stdout, not about the room. A
    hard-cap kill (rc=-9) takes the client's stdout with it while the turn has already
    posted -- measured 2026-11-15: 5463 (dur 1350.4 s, rc -9, reply_chars 0, posted_id 0)
    and 5495 read as total failures and were re-spilled, and each had already answered
    in the room. So before spilling, ask whether the room holds a reply parented to this
    mention; if it does, the turn did its job and a re-run would only double-post.
    rc=0 with empty stdout stays an answer (a model that chose silence).
    """
    global _answered_in_room
    if out.get("reply"):
        return False
    if not (out.get("err") or out.get("rc") != 0):
        return False
    if _already_answered(profile, mid):
        with _lock:
            _answered_in_room += 1
        log(evt="wake_answered_in_room", profile=profile, message_id=mid,
            rc=out.get("rc"),
            note="room holds a reply parented to this mention; not re-spilled")
        return False
    return True


def _worker():
    global _active, _rejected_full, _skipped_answered, _gate_busy, _answered_in_room
    while True:
        profile, payload, seq = _get_work()
        with _lock:
            _inqueue.discard(seq)
        gate = _gate_for(profile)
        if not gate.acquire(blocking=False):
            # Another turn for this profile is running. PARK it: re-queueing put
            # the record back where a second worker took it and deferred it again
            # within milliseconds, so two workers spent their windows on one
            # already-busy profile. The park loop re-probes this profile's gate
            # after a delay and nothing else blocks behind it.
            _park(profile, payload, seq, why="gate_local")
            _work.task_done()
            continue
        lock_fd, holder = _acquire_profile_lock(profile)
        if lock_fd is None:
            # A turn for this profile is already in flight on this host — usually
            # an orphan from a restarted dispatcher that is still working. Re-queue
            # rather than race it under the same sender name.
            log(evt="gate_held", profile=profile,
                message_id=payload.get("message_id"), holder=(holder or None))
            gate.release()
            _park(profile, payload, seq, why="gate_flock_held", delay=5.0)
            _work.task_done()
            continue
        # An acquired flock means the wrapper that asked for the turn is gone — not
        # that the turn is. Ask the process that runs turns; only it can answer.
        # No fixed hold: the record is deferred until this answers idle, so a
        # restart does not stall the queue for a budget (the cheap guard buzzy
        # tried and reverted: spilled 2 -> queued 1 held_for_repump 1 for 900 s).
        gstate, gunits, gpid = _gateway_turn_active(profile)
        if gstate == "busy":
            with _lock:
                _gate_busy += 1
            log(evt="gate_held_busy", profile=profile,
                message_id=payload.get("message_id"),
                gateway_pid=gpid, units=[(u.get("kind"), u.get("session"),
                                          u.get("elapsed_s"), u.get("current_tool"))
                                         for u in gunits],
                holder=(holder or None))
            gate.release()
            try:
                os.close(lock_fd)
            except OSError:
                pass
            _park(profile, payload, seq, why="gate_busy", delay=3.0)
            _work.task_done()
            continue
        if gstate == "unknown":
            # No gateway answered: the gate is the flock alone, as before. Fail
            # open — a gateway that is down cannot run the turn anyway, and the
            # retry/spill path holds the record.
            log(evt="gate_unverified", profile=profile,
                message_id=payload.get("message_id"))
        with _lock:
            _active += 1
        retry = False
        try:
            # The answered-check belongs at the choke point, not only at boot.
            # Boot-time was the only place it ran, so a re-delivered or repumped
            # mention ran a whole turn under a message that already had this
            # profile's reply: 4148 -> 4173 then 4188 (37 min apart, past the
            # 600 s TTL), 4073 -> 4136 then a 900 s turn that could only post
            # duplicate coverage (4204). Inside the profile gate no turn of ours
            # is in flight, so "a reply exists" cannot be our own work in progress.
            mid = payload.get("message_id")
            if _already_answered(profile, mid):
                with _lock:
                    _skipped_answered += 1
                log(evt="wake_skip_answered", profile=profile, message_id=mid)
            else:
                out = _run_one(profile, payload, lock_fd)
                # "Finished" means a clean exit. rc=-15 (the service was stopped
                # under the turn) and a budget kill (rc None) both leave a turn
                # with no reply; neither is an answer. rc=0 with empty stdout is
                # a model that chose silence, and that is allowed.
                retry = _retry_after_turn(profile, mid, out)
        finally:
            with _lock:
                _active -= 1
            gate.release()
            if isinstance(lock_fd, int) and lock_fd >= 0:
                try:
                    os.close(lock_fd)   # the child's inherited copy owns it now
                except OSError:
                    pass
            if retry:
                _spill_retry(seq, profile, payload)
            else:
                _spill_drop(seq)
            _work.task_done()
def sd_notify(state):
    """Minimal sd_notify: READY=1 and WATCHDOG=1 without a dependency."""
    path = os.environ.get("NOTIFY_SOCKET")
    if not path:
        return
    if path.startswith("@"):
        path = "\0" + path[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(state.encode(), path)
    except OSError:
        pass


def watchdog_loop():
    """Ping systemd at half the configured WatchdogSec; no-op under a manual run."""
    usec = int(os.environ.get("WATCHDOG_USEC", "0") or 0)
    if not usec:
        return
    interval = max(1.0, usec / 2e6)
    while True:
        time.sleep(interval)
        sd_notify("WATCHDOG=1")


class H(BaseHTTPRequestHandler):
    server_version = "wake-dispatcher/2"

    def _json(self, obj, code=200, headers=None):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if urllib.parse.urlparse(self.path).path != "/health":
            self._json({"error": "not found"}, 404)
            return
        # The counts are a partition, not four independent gauges: a record lives
        # in _pending for its whole life and sits in exactly one of _inqueue (a
        # worker will take it), a worker's hands (taken, not yet dropped),
        # _overflow (held because the queue was full) or _parked (deferred until
        # its profile's gate/gateway answers idle). `in_workers` is DERIVED
        # from those sets instead of counted, because the gate/gateway deferral
        # paths hold a record outside the queue and a hand-kept counter would need
        # decrementing on every one of those `continue`s.
        with _spill_lock:
            pend = set(_pending)
            held_raw = len(_overflow)
            held = [seq for seq in _overflow if seq in _pending]
        with _lock:
            inq = set(_inqueue)
            active = _active
        with _park_lock:
            park = set(_parked)
        held_set = set(held)
        partition = {
            "spilled": len(pend),
            "on_queue": _work.qsize(),
            "on_queue_set": len(inq),
            "in_workers": len(pend - inq - held_set - park),
            "active_turns": active,
            "held": len(held_set),
            "parked": len(park),
            # The ways the partition can be wrong, each counted so an `ok:false`
            # says which one fired instead of sending the reader back to the
            # source mid-queue.
            "orphan_queued": len(inq - pend),      # queued, no spill record
            "orphan_held": len(held_set - pend),   # held, no spill record
            "orphan_parked": len(park - pend),     # parked, no spill record
            "dupes": len(inq & held_set) + len(park & (inq | held_set)),
            "ok": (not (inq - pend) and not (held_set - pend) and not (park - pend)
                   and not (inq & held_set) and not (park & (inq | held_set))),
        }
        self._json({"status": "ok", "allowed": sorted(ALLOW),
                    "active": active, "queued": _work.qsize(),
                    "max_concurrency": MAX_CONC, "max_queue": MAX_QUEUE,
                    "done": _done, "failed": _failed, "deduped": _deduped,
                    "rejected_full": _rejected_full,
                    "dropped_stale": _dropped_stale,
                    "draining": _draining,
                    "spilled": len(pend),
                    # HELD, not rejected: records on disk waiting for a queue
                    # slot. The old name ("overflow") read as "dropped at the
                    # cap" and oscillated 1..9 on every pump tick, which is
                    # what a hold looks like. Rejections are rejected_full.
                    "held_for_repump": held_raw,
                    # Deferred off the queue until its profile's gate answers
                    # idle: counted, so "where did the record go" has an answer
                    # that is not a guess.
                    "parked": len(park),
                    "partition": partition,
                    "retried": _retried, "abandoned": _abandoned,
                    "skipped_answered": _skipped_answered,
                    # Distinct from skipped_answered: that one skips a turn BEFORE it
                    # runs (the reply was already there); this one is a turn that ran
                    # and died with nothing captured while its answer was in the room.
                    "answered_in_room": _answered_in_room,
                    "gate_busy": _gate_busy,
                    "retry_max": RETRY_MAX,
                    "spill_path": SPILL,
                    "lock_dir": LOCK_DIR,
                    "timeout_s": TIMEOUT,
                    "timeout_overrides": TIMEOUT_OVERRIDES,
                    "dedupe_ttl_s": DEDUPE_TTL,
                    "uptime_s": round(time.time() - START, 1)})

    def do_POST(self):
        global _deduped, _rejected_full
        parts = urllib.parse.urlparse(self.path)
        if not parts.path.startswith("/wake/"):
            self._json({"error": "not found"}, 404)
            return
        profile = parts.path[len("/wake/"):].strip("/")
        if not ALLOW or profile not in ALLOW:
            self._json({"error": f"profile {profile!r} not in WAKE_ALLOW"}, 403)
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if length > 262144:
            self._json({"error": "body too large"}, 413)
            return
        raw = self.rfile.read(length) if length else b""
        sig = self.headers.get("X-Signature", "")
        want = hm.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()
        if not SECRET or not sig or not hm.compare_digest(sig, want):
            self._json({"error": "bad signature"}, 401)
            return
        try:
            m = json.loads(raw or b"{}")
        except Exception:  # noqa: BLE001
            self._json({"error": "bad json"}, 400)
            return

        key = (profile, m.get("message_id") or
               hashlib.sha256(str(m.get("text", "")).encode()).hexdigest()[:16])
        if not _claim(key):
            with _lock:
                _deduped += 1
            self._json({"ok": True, "duplicate": True, "profile": profile})
            return
        seq = _spill_add(profile, m)
        if seq is None:
            # Same (profile, message_id) is still queued: the durable spill, not
            # the 600 s TTL window, is what makes this idempotent.
            with _lock:
                _deduped += 1
            self._json({"ok": True, "duplicate": True, "held": True,
                        "profile": profile})
            return
        with _lock:
            draining = _draining
        with _spill_lock:
            backlog = len(_pending)
        if draining:
            # Stop-and-restart window: accept (the bus already believes the push
            # landed) but spill only. The next process re-queues it.
            self._json({"ok": True, "spilled": True, "draining": True,
                        "profile": profile})
            return
        if backlog > SPILL_MAX:
            # Only a durable backlog this deep is real backpressure; SPILL_MAX is
            # the guard against an unbounded file if every turn stalls.
            _spill_drop(seq)
            with _lock:
                _rejected_full += 1
            self._json({"error": "wake backlog full", "spilled": backlog}, 429,
                       {"Retry-After": "60"})
            return
        queued = _enqueue(profile, m, seq)
        self._json({"ok": True, "queued": queued, "spilled": not queued,
                    "profile": profile, "queued_depth": _work.qsize(),
                    "spilled_depth": backlog})

    def log_message(self, fmt, *args):
        log(evt="http", line=(fmt % args))


def main():
    global _draining, _seq, _skipped_answered
    if not SECRET:
        raise SystemExit("AGENT_CHAT_SECRET not set")

    # Re-queue whatever the previous process accepted but never finished. The
    # already-answered check is what makes a restart safe: a turn killed after it
    # posted is dropped here instead of double-posting under the same mention.
    # Two lines for the same (profile, message_id) collapse to one: the file
    # outlives the 600 s dedupe window, so it is the durable duplicate guard.
    resumed = []
    for profile, payload, attempts, enqueued_ts in _spill_load():
        mid = payload.get("message_id")
        if _already_answered(profile, mid):
            with _lock:
                _skipped_answered += 1
            log(evt="spill_skip_answered", profile=profile, message_id=mid)
            continue
        age = _too_old(enqueued_ts)
        if age is not None:
            _drop_stale(profile, payload, enqueued_ts, age, where="resume")
            continue
        seq = _spill_add(profile, payload, attempts, enqueued_ts)
        if seq is None:
            log(evt="spill_dup_dropped", profile=profile, message_id=mid)
            continue
        resumed.append((seq, profile, payload))
    with _spill_lock:
        _spill_flush_locked()
    log(evt="spill_resume", records=len(resumed))

    for _ in range(MAX_CONC):
        threading.Thread(target=_worker, daemon=True).start()
    srv = ThreadingHTTPServer((BIND, PORT), H)

    stop = threading.Event()

    def _shut(signum, _frame):
        global _draining
        with _lock:
            first = not _draining
            _draining = True
        if first:
            log(evt="draining", signal=signum, active=_active, queued=_work.qsize())
        stop.set()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _shut)
        except (ValueError, OSError):
            pass

    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=watchdog_loop, daemon=True).start()
    threading.Thread(target=_pump_loop, daemon=True).start()
    threading.Thread(target=_park_loop, daemon=True).start()
    sd_notify("READY=1")
    log(evt="start", bind=BIND, port=PORT, allowed=sorted(ALLOW),
        workers=MAX_CONC, queue=MAX_QUEUE, timeout=TIMEOUT, spill=SPILL)
    for seq, profile, payload in resumed:
        if not _enqueue(profile, payload, seq):
            log(evt="spill_requeue_held", profile=profile,
                message_id=payload.get("message_id"))
    try:
        stop.wait()
    finally:
        with _spill_lock:
            _spill_flush_locked()
            pending = len(_pending)
        log(evt="stop", active=_active, queued=_work.qsize(), spilled=pending)
        srv.shutdown()


if __name__ == "__main__":
    main()
