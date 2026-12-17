#!/usr/bin/env python3
"""local_engine.py — ground-truth token + energy accounting for the local Dell Qwen4 engine.

Why this exists: Hermes meters usage natively, but only for traffic that goes through a
profile. Benchmarks, API probes, curl smoke tests and any future non-Hermes client hit
xe-serve without ever writing a session_model_usage row. The engine's own counters are the
only complete record of what the box actually computed, so we sample them, keep deltas, and
reconcile them against the Hermes rows sampled at the same instant.

Sources
  * xe-serve /metrics              -> prompt/cached/prefill/generation token counters (cumulative)
  * /sys/class/hwmon/hwmon*/energy1_input (xe) -> per-GPU energy, microjoules
  * /sys/class/powercap/intel-rapl:0/energy_uj -> CPU package energy (via sudo -n if needed)
  * every profile's state.db       -> qwen4* rows: fresh input, cache reads, output, calls

Outputs
  ~/agents/agent-usage/local_tokens.db    sqlite, one row per sample (engine + hermes + energy)
  ~/agents/agent-usage/local_engine.json  per-window deltas, measured $/1M, coverage

Both sides are sampled together and reported as deltas, because the two cumulative series do
NOT share a start point: the engine counters reset on every unit restart while Hermes rows are
per-session lifetime totals. Comparing raw totals across restarts is meaningless — the samples
are what make the reconciliation honest.

The $/1M figure is MEASURED: interval Joules over interval generated tokens, priced at
TARIFF_USD_PER_KWH. It is electricity only — the hardware is already paid for.

Usage: python3 local_engine.py [--print]
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HOME = Path(os.path.expanduser("~"))


def _env_file_value(key):
    """Read KEY=value from ~/.config/hermes-fleet/env so an ad-hoc run behaves like the unit.

    The systemd service gets these through EnvironmentFile; a manual `python3 local_engine.py`
    would otherwise silently fall back to loopback defaults and fail against a remote engine.
    """
    try:
        for line in (HOME / ".config/hermes-fleet/env").read_text().splitlines():
            line = line.strip()
            if line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip()
    except OSError:
        return None
    return None


def _cfg(key, default):
    return os.environ.get(key) or _env_file_value(key) or default
OUT_DIR = Path(os.environ.get("LOCAL_ENGINE_DIR") or (HOME / "agents/agent-usage"))
DB = OUT_DIR / "local_tokens.db"
JSON_OUT = OUT_DIR / "local_engine.json"
# Keep the public default loopback; the real tailnet address lives in the host env file.
METRICS_URL = _cfg("LOCAL_ENGINE_METRICS", "http://127.0.0.1:8084/metrics")
SSH_HOST = _cfg("LOCAL_ENGINE_SSH", "dellt2")
TARIFF = float(_cfg("LOCAL_TARIFF_USD_PER_KWH", "0.1592"))  # Duke Energy FL, 2026
FALLBACK_WATTS = float(_cfg("LOCAL_ENGINE_WATTS", "420"))  # only until measured
# What counts as local inference for cost purposes (any locally-served model family).
LOCAL_MODELS = ("qwen4", "qwen", "gguf", "ornith", "cydonia", "gemma")
# What can be reconciled against THIS engine: only rows its own counters could have produced.
# Using LOCAL_MODELS here would pull in the retired llama.cpp era (qwen3.6/ornith GGUF) and
# make Hermes "record" more than the engine ever served.
RECONCILE_MODELS = ("qwen4-tp2",)

COUNTERS = ("prompt_tokens_total", "cached_tokens_total", "prefill_tokens_total",
            "generation_tokens_total", "requests_failed_total")

COLUMNS = ("ts", "prompt", "cached", "prefill", "generation", "failed",
           "gpu_uj", "cpu_uj", "gpu_count", "h_in", "h_out", "h_cache", "h_calls")


def scrape_metrics():
    with urllib.request.urlopen(METRICS_URL, timeout=8) as r:
        body = r.read().decode()
    out = {}
    for name in COUNTERS:
        m = re.search(rf"^xe_serve_{name}\s+([0-9.eE+]+)$", body, re.M)
        out[name] = float(m.group(1)) if m else None
    m = re.search(r"^xe_serve_requests_running\s+([0-9.]+)$", body, re.M)
    out["requests_running"] = float(m.group(1)) if m else None
    return out


def scrape_energy():
    """Per-GPU + CPU package energy (microjoules) and the unit's start time, in one ssh hop."""
    cmd = (
        'for d in /sys/class/hwmon/hwmon*/name; do '
        'n=$(cat $d); h=${d%/name}; '
        'if [ "$n" = xe ] && [ -r $h/energy1_input ]; then printf "gpu %s\\n" "$(cat $h/energy1_input)"; fi; done; '
        'R=/sys/class/powercap/intel-rapl:0/energy_uj; '
        'if [ -r $R ]; then printf "cpu %s\\n" "$(cat $R)"; '
        'elif sudo -n cat $R >/dev/null 2>&1; then printf "cpu %s\\n" "$(sudo -n cat $R)"; fi; '
        'printf "start %s\\n" "$(systemctl --user show -p ActiveEnterTimestamp --value '
        'xe-serve-qwen4.service 2>/dev/null | tr -d "\\n")"; '
        'true'
    )
    try:
        p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", SSH_HOST, cmd],
                           capture_output=True, text=True, timeout=25)
    except Exception:
        return None
    gpus, cpu, start = [], None, None
    for line in p.stdout.splitlines():
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        kind, val = parts[0], parts[1].strip()
        if kind == "start":
            start = val or None
            continue
        try:
            uj = int(val)
        except ValueError:
            continue
        if kind == "gpu":
            gpus.append(uj)
        elif kind == "cpu":
            cpu = uj
    if not gpus and cpu is None:
        return None
    return {"gpu_uj": sum(gpus) if gpus else None, "cpu_uj": cpu,
            "gpu_count": len(gpus), "engine_start": start}


def profile_dbs():
    pairs = []
    prof_dir = HOME / ".hermes/profiles"
    if prof_dir.exists():
        for d in sorted(prof_dir.iterdir()):
            db = d / "state.db"
            if db.exists():
                pairs.append((str(db), d.name))
    default = HOME / ".hermes/state.db"
    if default.exists():
        pairs.append((str(default), "default"))
    return pairs


def hermes_totals(tags=RECONCILE_MODELS):
    """Cumulative Hermes rows matching `tags`, across every profile."""
    tot = {"in": 0, "out": 0, "cache": 0, "calls": 0, "by_profile": {}}
    for db, prof in profile_dbs():
        try:
            c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            rows = c.execute(
                "select model, coalesce(input_tokens,0), coalesce(output_tokens,0), "
                "coalesce(cache_read_tokens,0), coalesce(api_call_count,0) "
                "from session_model_usage").fetchall()
            c.close()
        except Exception:
            continue
        for model, i, o, cr, calls in rows:
            name = (model or "").lower()
            if not any(tag in name for tag in tags):
                continue
            tot["in"] += i
            tot["out"] += o
            tot["cache"] += cr
            tot["calls"] += calls
            b = tot["by_profile"].setdefault(prof, {"in": 0, "out": 0, "cache": 0, "calls": 0})
            b["in"] += i
            b["out"] += o
            b["cache"] += cr
            b["calls"] += calls
    return tot


def ensure_db():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB)
    c.execute("""CREATE TABLE IF NOT EXISTS samples(
        ts REAL PRIMARY KEY, prompt REAL, cached REAL, prefill REAL, generation REAL,
        failed REAL, gpu_uj INTEGER, cpu_uj INTEGER, gpu_count INTEGER,
        h_in INTEGER, h_out INTEGER, h_cache INTEGER, h_calls INTEGER)""")
    have = {r[1] for r in c.execute("PRAGMA table_info(samples)")}
    for col, typ in (("failed", "REAL"), ("gpu_uj", "INTEGER"), ("cpu_uj", "INTEGER"),
                     ("gpu_count", "INTEGER"), ("h_in", "INTEGER"), ("h_out", "INTEGER"),
                     ("h_cache", "INTEGER"), ("h_calls", "INTEGER")):
        if col not in have:
            c.execute(f"ALTER TABLE samples ADD COLUMN {col} {typ}")
    c.commit()
    return c


def sample(conn):
    m = scrape_metrics()
    e = scrape_energy() or {}
    h = hermes_totals()
    ts = time.time()
    conn.execute(
        f"INSERT OR REPLACE INTO samples({','.join(COLUMNS)}) VALUES ({','.join('?' * len(COLUMNS))})",
        (ts, m.get("prompt_tokens_total"), m.get("cached_tokens_total"),
         m.get("prefill_tokens_total"), m.get("generation_tokens_total"),
         m.get("requests_failed_total"), e.get("gpu_uj"), e.get("cpu_uj"), e.get("gpu_count"),
         h["in"], h["out"], h["cache"], h["calls"]))
    conn.commit()
    return ts, m, e, h


def build_report(conn, start_ts=None):
    now = time.time()
    cutoffs = {"24h": now - 86400, "7d": now - 7 * 86400, "30d": now - 30 * 86400, "all": 0.0}
    rows = conn.execute(f"select {','.join(COLUMNS)} from samples order by ts").fetchall()
    windows = {}
    for wname, cut in cutoffs.items():
        inside = [r for r in rows if r[0] >= cut]
        if len(inside) < 2:
            windows[wname] = None
            continue
        base, head = inside[0], inside[-1]
        d = {k: max((head[i] or 0) - (base[i] or 0), 0)
             for i, k in ((1, "prompt"), (2, "cached"), (3, "prefill"), (4, "generation"), (5, "failed"))}
        # Hermes columns are NULL on samples taken before the schema upgrade; delta only
        # across samples that actually carry them, else the first post-upgrade sample looks
        # like a lifetime jump.
        hinside = [r for r in inside if r[9] is not None]
        # A shrink in a cumulative series means the baseline is not comparable (widened model
        # filter, pruned sessions, state.db reset) — drop the first sample until it is.
        while len(hinside) >= 2 and (hinside[-1][9] or 0) < (hinside[0][9] or 0):
            hinside = hinside[1:]
        if len(hinside) >= 2:
            hb, hh = hinside[0], hinside[-1]
            hd = {k: max((hh[i] or 0) - (hb[i] or 0), 0)
                  for i, k in ((9, "in"), (10, "out"), (11, "cache"), (12, "calls"))}
        else:
            hd = None
        joules, have_energy = 0.0, False
        for prev, cur in zip(inside, inside[1:]):
            g = (cur[6] or 0) - (prev[6] or 0)
            c_ = (cur[7] or 0) - (prev[7] or 0)
            # A counter that appears mid-history (RAPL became readable) looks like a huge
            # positive delta; drop those intervals instead of inflating the energy figure.
            if bool(prev[7]) != bool(cur[7]) or bool(prev[6]) != bool(cur[6]):
                continue
            if g >= 0 and c_ >= 0 and (prev[6] or prev[7]):
                joules += (g + c_) / 1e6
                have_energy = True
        span_h = max((head[0] - base[0]) / 3600.0, 1e-9)
        if have_energy and joules > 0:
            kwh = joules / 3.6e6
            watts = kwh * 1000.0 / span_h
        else:
            watts = FALLBACK_WATTS
            kwh = watts * span_h / 1000.0
        usd = kwh * TARIFF
        gen, prompt, cached = d["generation"], d["prompt"], d["cached"]
        hermes_prompt = (hd["in"] + hd["cache"]) if hd else None
        windows[wname] = {
            **d,
            "hours": round(span_h, 2),
            "energy_measured": have_energy,
            "avg_watts": round(watts, 1),
            "kwh": round(kwh, 4),
            "usd": round(usd, 4),
            "usd_per_mtok_generated": (round(usd / (gen / 1e6), 4)
                                       if gen >= 20000 and span_h >= 0.1667 else None),
            "usd_per_mtok_total": (round(usd / ((gen + prompt) / 1e6), 4)
                                   if (gen + prompt) >= 20000 and span_h >= 0.1667 else None),
            "hermes": hd,
            "unattributed_input": max(prompt - hermes_prompt, 0) if hd else None,
            "unattributed_output": max(gen - hd["out"], 0) if hd else None,
            "hermes_coverage_pct": (round(100.0 * min(hermes_prompt / prompt, 1.0), 1)
                                    if (hd and prompt) else None),
            "hermes_overshoot_note": ("hermes exceeded engine counters in this window — rows are "
                                      "per-session lifetime totals, so a session that started "
                                      "before the window inflates them"
                                      if (hd and hermes_prompt > prompt) else None),
        }

    lifetime = None
    if rows:
        last = rows[-1]
        lifetime = {"prompt": last[1], "cached": last[2], "prefill": last[3],
                    "generation": last[4], "failed": last[5],
                    "hermes_all_time": {"in": last[9], "out": last[10], "cache": last[11],
                                        "calls": last[12]},
                    "engine_start": start_ts,
                    "note": "engine counters are per-process (reset on restart); hermes_all_time "
                            "is every recorded qwen* row ever, so it spans earlier engine runs — "
                            "compare windows, not these two numbers directly"}
    return {"generated": now, "engine": METRICS_URL, "tariff_usd_per_kwh": TARIFF,
            "windows": windows, "lifetime": lifetime, "samples": len(rows),
            "first_sample": rows[0][0] if rows else None}


def main():
    conn = ensure_db()
    ts, m, e, h = sample(conn)
    rep = build_report(conn, e.get("engine_start"))
    JSON_OUT.write_text(json.dumps(rep, indent=1))
    if "--print" in sys.argv:
        for wname in ("24h", "7d", "all"):
            w = rep["windows"].get(wname)
            if not w:
                print(f"{wname}: needs 2 samples")
                continue
            print(f"{wname:<4} span={w['hours']}h gen={w['generation']:.0f} prompt={w['prompt']:.0f} "
                  f"cache={w['cached']:.0f} watts={w['avg_watts']} $/1M={w['usd_per_mtok_generated']} "
                  f"coverage={w['hermes_coverage_pct']}% unattrib_out={w['unattributed_output']:.0f}")
    print(f"sampled ts={int(ts)} engine_prompt={m.get('prompt_tokens_total')} "
          f"engine_gen={m.get('generation_tokens_total')} "
          f"hermes(in={h['in']} cache={h['cache']} out={h['out']} calls={h['calls']}) "
          f"gpu_uj={e.get('gpu_uj')} -> {JSON_OUT}")


if __name__ == "__main__":
    main()
