#!/usr/bin/env python3
"""wf-cost.py — a local, read-only cost/usage readout parsed from Claude Code
transcripts (inspired by ccusage). Turns "cost is a quality axis" from a principle
into an instrument: it shows where tokens go (per model, split input / output /
cache-creation / cache-read so prompt-cache ROI is visible), buckets usage into
Anthropic's 5-hour rate-limit blocks, and projects a burn rate so the autonomy
boundary gets a "you'll run out before this finishes" early warning instead of
discovering the cap mid-task.

HONESTY / SAFETY:
  * READ-ONLY and LOCAL — it only reads ~/.claude/projects/**/*.jsonl (override
    with --dir); no network, nothing written. Nothing leaves the machine.
  * Tokens are the PRIMARY, always-honest readout. A dollar estimate is OPT-IN
    (--usd) and clearly APPROXIMATE — it uses an editable PRICES table that may be
    stale; never treat it as a bill.
  * FAILS OPEN: an unreadable file or a malformed/za schema-drifted line is SKIPPED,
    never a crash — a partial readout beats a hard error. If nothing parses it says
    "no usage found", not a fake zero-cost claim.

The work is done on plain records through a testable seam (`parse_root`,
`aggregate`, `session_blocks`, `burn_rate`), so --selftest injects synthetic
transcripts in a tempdir and never touches the real ~/.claude.

Usage:
    wf cost [--dir <root>] [--window-min N] [--usd] [--json]
    wf cost --selftest
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_ROOT = Path.home() / ".claude" / "projects"
BLOCK_HOURS = 5            # Anthropic's rolling rate-limit window
BURN_WINDOW_MIN = 60       # default look-back for the burn-rate

# Approximate per-Mtok USD prices, EDITABLE and possibly STALE. Keyed by a
# substring of the model id; first match wins, so versioned keys come BEFORE the
# bare family key. Used ONLY for the opt-in --usd estimate (input, output,
# cache-write, cache-read). Tokens are the source of truth; this is a
# convenience, never a bill. A model no key matches is NOT priced and is named
# in the readout, never silently dropped from a total. The cache-write column is
# the 5-minute rate (1.25x input); 1-hour cache writes, which transcripts log as
# usage.cache_creation.ephemeral_1h_input_tokens, are priced at 2x input
# (CACHE_1H_MULT). Base rates: Anthropic API list prices as of 2026-11.
PRICES: dict[str, tuple[float, float, float, float]] = {
    "fable-5-1": (10.0, 50.0, 12.50, 1.00),
    "mythos-5-1": (10.0, 50.0, 12.50, 1.00),
    "fable": (8.0, 40.0, 10.0, 0.20),       # Fable 5.2 (the current default)
    "mythos": (8.0, 40.0, 10.0, 0.20),
    "opus-5-5": (4.0, 20.0, 5.0, 0.20),
    "opus": (5.0, 25.0, 6.25, 0.50),
    "sonnet-5-5": (2.0, 10.0, 2.50, 0.10),
    "sonnet-5": (2.0, 10.0, 2.50, 0.20),
    "sonnet": (3.0, 15.0, 3.75, 0.30),
    "haiku-5-5": (0.10, 0.50, 0.125, 0.01),
    "haiku": (0.80, 4.0, 1.0, 0.08),
}

TOKEN_FIELDS = ("input", "output", "cache_create", "cache_read")
CACHE_1H_MULT = 2.0  # 1-hour cache writes cost 2x base input (5-minute: 1.25x)


def _die(msg: str, code: int = 2) -> "NoReturn":  # type: ignore[name-defined]
    sys.stderr.write(f"wf cost: {msg}\n")
    raise SystemExit(code)


def _parse_ts(val) -> datetime | None:
    if not isinstance(val, str) or not val.strip():
        return None
    s = val.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def extract_usage(obj: dict) -> dict | None:
    """Pull a usage record from one transcript line, robust to schema variation.
    Returns {ts, model, input, output, cache_create, cache_read} or None if the
    line carries no usage (fail-open: never raises on a weird shape)."""
    if not isinstance(obj, dict):
        return None
    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
    usage = obj.get("usage") or msg.get("usage")
    if not isinstance(usage, dict):
        return None

    def _int(*keys) -> int:
        for k in keys:
            v = usage.get(k)
            if isinstance(v, bool):
                continue
            if isinstance(v, int):
                return v
            if isinstance(v, float):
                return int(v)
        return 0

    rec = {
        "ts": _parse_ts(obj.get("timestamp") or msg.get("timestamp")),
        "model": str(obj.get("model") or msg.get("model") or "unknown"),
        "input": _int("input_tokens"),
        "output": _int("output_tokens"),
        "cache_create": _int("cache_creation_input_tokens", "cache_creation_tokens"),
        "cache_read": _int("cache_read_input_tokens", "cache_read_tokens"),
    }
    if all(rec[f] == 0 for f in TOKEN_FIELDS):
        return None  # a usage block with no tokens carries no signal
    # The 1-hour share of cache_create (a subset, NOT extra tokens): priced at
    # 2x input instead of the 1.25x 5-minute rate. Absent -> 0 (all 5-minute).
    cc = usage.get("cache_creation")
    one_h = cc.get("ephemeral_1h_input_tokens") if isinstance(cc, dict) else 0
    one_h = int(one_h) if isinstance(one_h, (int, float)) and not isinstance(one_h, bool) else 0
    rec["cache_create_1h"] = max(0, min(one_h, rec["cache_create"]))
    # Claude Code writes one transcript line per streamed content block and
    # repeats the SAME message usage on each, so summing every line over-counts
    # (~1.8x measured). Key each record by message id + request id (ccusage's
    # dedupe) so parse_root keeps one record per API response.
    mid = msg.get("id") or obj.get("messageId")
    rid = obj.get("requestId") or obj.get("request_id")
    rec["dedupe_key"] = f"{mid}:{rid}" if (mid or rid) else None
    return rec


def parse_root(root: Path) -> list[dict]:
    """Read every *.jsonl under `root`, extracting usage records. Fail-open per
    line and per file — a malformed line or unreadable file is skipped, never
    fatal."""
    records: list[dict] = []
    seen: dict[str, int] = {}  # dedupe_key -> index in records
    if not root.is_dir():
        return records
    for path in sorted(root.rglob("*.jsonl")):
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for raw in text.splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                continue  # schema drift / partial write — skip, don't crash
            rec = extract_usage(obj)
            if rec is None:
                continue
            key = rec.get("dedupe_key")
            if key is not None and key in seen:
                # same API response repeated on a later content block: keep the
                # later copy (its output count is final), don't add it twice.
                records[seen[key]] = rec
                continue
            if key is not None:
                seen[key] = len(records)
            records.append(rec)
    return records


def extract_compaction(obj: dict) -> dict | None:
    """A compaction leaves NO usage line in the transcript (Claude Code doesn't
    log the summarising call's tokens), only a `compact_boundary` system line
    with `compactMetadata.preTokens` / `postTokens`. Return {ts, uuid, pre, post}
    so the readout can say its totals miss these calls. None for other lines."""
    if not isinstance(obj, dict) or obj.get("subtype") != "compact_boundary":
        return None
    meta = obj.get("compactMetadata")
    meta = meta if isinstance(meta, dict) else {}

    def _n(k: str) -> int:
        v = meta.get(k)
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0

    return {"ts": _parse_ts(obj.get("timestamp")), "uuid": obj.get("uuid"),
            "pre": _n("preTokens"), "post": _n("postTokens")}


def parse_compactions(root: Path) -> list[dict]:
    """Every compaction boundary under `root`, once each (by uuid). Fail-open."""
    out: list[dict] = []
    seen: set = set()
    if not root.is_dir():
        return out
    for path in sorted(root.rglob("*.jsonl")):
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for raw in text.splitlines():
            if "compact_boundary" not in raw:
                continue
            try:
                c = extract_compaction(json.loads(raw))
            except (json.JSONDecodeError, ValueError):
                continue
            if c is None:
                continue
            if c["uuid"] is not None:
                if c["uuid"] in seen:
                    continue
                seen.add(c["uuid"])
            out.append(c)
    return out


def _total(rec: dict) -> int:
    return sum(rec[f] for f in TOKEN_FIELDS)


def aggregate(records: list[dict]) -> dict:
    """Per-model and grand totals, plus the cache-hit ratio (cache_read over all
    input-side tokens) — the number that makes prompt-cache ROI visible."""
    by_model: dict[str, dict] = {}
    for r in records:
        m = by_model.setdefault(r["model"], {f: 0 for f in TOKEN_FIELDS})
        for f in TOKEN_FIELDS:
            m[f] += r[f]
        # pricing-only subset of cache_create; not in TOKEN_FIELDS so it never
        # double-counts token totals.
        m["cache_create_1h"] = m.get("cache_create_1h", 0) + r.get("cache_create_1h", 0)
    grand = {f: sum(m[f] for m in by_model.values()) for f in TOKEN_FIELDS}

    def _cache_hit(d: dict) -> float:
        seen = d["cache_read"] + d["input"]  # all input-side tokens
        return (d["cache_read"] / seen) if seen else 0.0

    return {
        "by_model": by_model,
        "grand": grand,
        "cache_hit": _cache_hit(grand),
        "n_records": len(records),
    }


def session_blocks(records: list[dict]) -> list[dict]:
    """Group timed records into rolling 5-hour blocks (ccusage's session-block
    model): a block opens at its first activity and spans BLOCK_HOURS; activity at
    or after a block's end opens a new block. Records with no timestamp are
    excluded from block accounting (counted in totals)."""
    timed = sorted((r for r in records if r["ts"]), key=lambda r: r["ts"])
    blocks: list[dict] = []
    cur: dict | None = None
    for r in timed:
        if cur is None or r["ts"] >= cur["end"]:
            cur = {"start": r["ts"], "end": r["ts"] + timedelta(hours=BLOCK_HOURS),
                   "tokens": 0, "n": 0}
            blocks.append(cur)
        cur["tokens"] += _total(r)
        cur["n"] += 1
    return blocks


def burn_rate(records: list[dict], now: datetime,
              window_min: int = BURN_WINDOW_MIN) -> dict:
    """Tokens/min over the last `window_min` minutes — the live consumption rate
    that powers an early 'you'll run out before this finishes' warning."""
    cutoff = now - timedelta(minutes=window_min)
    recent = [r for r in records if r["ts"] and r["ts"] >= cutoff]
    toks = sum(_total(r) for r in recent)
    return {"window_min": window_min, "tokens": toks, "n": len(recent),
            "per_min": (toks / window_min) if window_min else 0.0}


def _usd(by_model: dict) -> float | None:
    """Approximate USD across models from the editable PRICES table. Returns None
    if no model matched a price (so the caller can stay honest about coverage)."""
    total = 0.0
    matched = False
    for model, d in by_model.items():
        low = model.lower()
        price = next((p for key, p in PRICES.items() if key in low), None)
        if price is None:
            continue
        matched = True
        pin, pout, pcw, pcr = price
        c1h = max(0, min(d.get("cache_create_1h", 0), d["cache_create"]))
        total += (d["input"] * pin + d["output"] * pout
                  + (d["cache_create"] - c1h) * pcw + c1h * pin * CACHE_1H_MULT
                  + d["cache_read"] * pcr) / 1_000_000
    return total if matched else None


def _unpriced(by_model: dict) -> list[str]:
    """Models with tokens that no PRICES key matches (left out of --usd)."""
    return sorted(m for m in by_model
                  if not any(key in m.lower() for key in PRICES))


def _fmt(n: int) -> str:
    return f"{n:,}"


def render(records: list[dict], *, now: datetime, window_min: int,
           show_usd: bool, compactions: list[dict] | None = None) -> str:
    agg = aggregate(records)
    blocks = session_blocks(records)
    burn = burn_rate(records, now, window_min)
    out: list[str] = []
    out.append("── wf cost — local usage readout (read-only) ──────────────────")
    if not records:
        out.append("no usage found (no parseable transcripts under the search root).")
        out.append("───────────────────────────────────────────────────────────────")
        return "\n".join(out)
    out.append(f"records: {agg['n_records']}   models: {len(agg['by_model'])}")
    out.append("")
    out.append("Per model (tokens):")
    out.append(f"  {'model':<28} {'input':>12} {'output':>12} {'cache-wr':>12} {'cache-rd':>12}")
    for model in sorted(agg["by_model"]):
        d = agg["by_model"][model]
        name = model if len(model) <= 28 else model[:25] + "..."
        out.append(f"  {name:<28} {_fmt(d['input']):>12} {_fmt(d['output']):>12} "
                   f"{_fmt(d['cache_create']):>12} {_fmt(d['cache_read']):>12}")
    g = agg["grand"]
    out.append(f"  {'TOTAL':<28} {_fmt(g['input']):>12} {_fmt(g['output']):>12} "
               f"{_fmt(g['cache_create']):>12} {_fmt(g['cache_read']):>12}")
    out.append("")
    out.append(f"cache hit ratio: {agg['cache_hit']*100:.1f}%  "
               f"(cache-read / all input-side tokens — higher = better prompt-cache ROI)")
    out.append("")
    # Current (most recent) 5-hour block.
    if blocks:
        b = blocks[-1]
        elapsed_min = max(1.0, (now - b["start"]).total_seconds() / 60.0)
        proj = b["tokens"] / elapsed_min * (BLOCK_HOURS * 60)
        out.append(f"current 5h block: {_fmt(b['tokens'])} tokens in {b['n']} call(s); "
                   f"started {b['start'].strftime('%Y-%m-%dT%H:%MZ')}")
        out.append(f"  projected to block end (at this pace): ~{_fmt(int(proj))} tokens")
    out.append(f"burn rate (last {burn['window_min']}m): {burn['per_min']:.0f} tokens/min "
               f"({_fmt(burn['tokens'])} tokens in {burn['n']} call(s))")
    if show_usd:
        usd = _usd(agg["by_model"])
        if usd is None:
            out.append("approx cost: (no model matched the PRICES table — tokens only)")
        else:
            out.append(f"approx cost: ~${usd:.2f} USD  "
                       f"[APPROXIMATE — editable PRICES table, may be stale; not a bill]")
            missing = _unpriced(agg["by_model"])
            if missing:
                out.append("  NOT included (no price in the PRICES table): "
                           + ", ".join(missing))
    if compactions:
        pre = sum(c["pre"] for c in compactions)
        post = sum(c["post"] for c in compactions)
        out.append("")
        out.append(f"compactions: {len(compactions)} — NOT in the totals above "
                   f"(Claude Code logs no usage for them). Each re-reads the whole "
                   f"context: ~{_fmt(pre)} tokens in, ~{_fmt(post)} out (estimated "
                   f"from the compaction markers). Treat totals, the block projection, "
                   f"burn rate and cost as LOWER bounds.")
    out.append("───────────────────────────────────────────────────────────────")
    return "\n".join(out)


# --- selftest -----------------------------------------------------------------
def selftest() -> int:
    import tempfile
    problems: list[str] = []
    NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    def line(ts, model, i, o, cw, cr, mid=None, rid=None) -> str:
        d = {"type": "assistant", "timestamp": ts,
             "message": {"model": model,
                                       "usage": {"input_tokens": i, "output_tokens": o,
                                                 "cache_creation_input_tokens": cw,
                                                 "cache_read_input_tokens": cr}}}
        if mid:
            d["message"]["id"] = mid
        if rid:
            d["requestId"] = rid
        return json.dumps(d)

    with tempfile.TemporaryDirectory() as dd:
        root = Path(dd)
        proj = root / "proj-a"
        proj.mkdir()
        f = proj / "session.jsonl"
        f.write_text("\n".join([
            line("2026-01-01T11:30:00Z", "claude-opus-4-8", 1000, 200, 500, 4000,
                 mid="msg_1", rid="req_1"),
            # the same API response repeated on a second streamed content block:
            # must be counted ONCE (A5 dedupe by message id + request id).
            line("2026-01-01T11:30:01Z", "claude-opus-4-8", 1000, 200, 500, 4000,
                 mid="msg_1", rid="req_1"),
            line("2026-01-01T11:45:00Z", "claude-opus-4-8", 100, 50, 0, 1500),
            line("2026-01-01T03:00:00Z", "claude-haiku-4-5", 800, 400, 0, 0),
            # a malformed line (fail-open: skipped) + a no-usage line (skipped)
            "{ this is not json",
            # a compaction: no usage line, only a boundary marker (counted
            # separately, never mixed into the token totals).
            json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "cb-1",
                        "timestamp": "2026-01-01T11:40:00Z",
                        "compactMetadata": {"preTokens": 384505, "postTokens": 17619}}),
            json.dumps({"type": "user", "message": {"content": "hi"}}),
        ]) + "\n")

        records = parse_root(root)
        # 3 usage records parse; 1 repeated content block deduped; 2 junk lines
        # skipped (fail-open).
        if len(records) != 3:
            problems.append(f"parse_root: expected 3 usage records, got {len(records)}")

        comps = parse_compactions(root)
        if len(comps) != 1 or comps[0]["pre"] != 384505 or comps[0]["post"] != 17619:
            problems.append(f"parse_compactions: expected one 384505->17619 boundary, got {comps}")
        crep = render(records, now=NOW, window_min=60, show_usd=False, compactions=comps)
        if "compactions: 1" not in crep or "LOWER bounds" not in crep:
            problems.append("render: a compaction must be reported and totals flagged as lower bounds")
        if "compactions:" in render(records, now=NOW, window_min=60, show_usd=False):
            problems.append("render: no compactions must print no compaction line")

        agg = aggregate(records)
        opus = agg["by_model"].get("claude-opus-4-8", {})
        if opus.get("input") != 1100 or opus.get("cache_read") != 5500:
            problems.append(f"aggregate: opus totals wrong: {opus}")
        if agg["grand"]["output"] != 650:
            problems.append(f"aggregate: grand output wrong: {agg['grand']}")
        # cache hit = cache_read / (cache_read + input) = 5500 / (5500+1900) = 0.743..
        if not (0.74 <= agg["cache_hit"] <= 0.75):
            problems.append(f"aggregate: cache-hit ratio wrong: {agg['cache_hit']}")

        # blocks: the 03:00 haiku record is >5h before the 11:30 ones -> 2 blocks.
        blocks = session_blocks(records)
        if len(blocks) != 2:
            problems.append(f"session_blocks: expected 2 blocks, got {len(blocks)}")
        if blocks and blocks[-1]["tokens"] != 1000 + 200 + 500 + 4000 + 100 + 50 + 1500:
            problems.append(f"session_blocks: latest block tokens wrong: {blocks[-1]}")

        # burn rate over the last 60m from NOW(12:00): only the 11:30 + 11:45
        # records are within the window (09:00 is excluded).
        burn = burn_rate(records, NOW, 60)
        if burn["n"] != 2:
            problems.append(f"burn_rate: expected 2 recent records, got {burn['n']}")
        expected_burn_tokens = 1000 + 200 + 500 + 4000 + 100 + 50 + 0 + 1500
        if burn["tokens"] != expected_burn_tokens:
            problems.append(f"burn_rate: token sum wrong: {burn['tokens']}")

        # USD layer: opus + haiku both priced -> a positive estimate.
        usd = _usd(agg["by_model"])
        if usd is None or usd <= 0:
            problems.append(f"_usd: expected a positive estimate, got {usd}")
        # an unknown model yields None (honest about coverage).
        if _usd({"some-unknown-model": {f: 1 for f in TOKEN_FIELDS}}) is not None:
            problems.append("_usd: unknown model should yield None, not a fabricated price")

        # Fable is priced (it used to be silently dropped from mixed totals),
        # and versioned keys beat the bare family key.
        one = {f: 0 for f in TOKEN_FIELDS}
        if _usd({"claude-fable-5-2": dict(one, output=1_000_000)}) != 40.0:
            problems.append("_usd: Fable 5.2 output should price at $40/Mtok")
        if _usd({"claude-opus-5-5": dict(one, output=1_000_000)}) != 20.0:
            problems.append("_usd: opus-5-5 should beat the bare 'opus' key")
        # 1-hour cache writes price at 2x input, 5-minute at the 1.25x column.
        # opus-5-5 input $4: 1M 5m writes = $5; 1M 1h writes = $8.
        if _usd({"claude-opus-5-5": dict(one, cache_create=1_000_000)}) != 5.0:
            problems.append("_usd: 5-minute cache writes should price at 1.25x input")
        if _usd({"claude-opus-5-5": dict(one, cache_create=1_000_000,
                                          cache_create_1h=1_000_000)}) != 8.0:
            problems.append("_usd: 1-hour cache writes should price at 2x input")
        # end to end: the 1h split is read from usage.cache_creation and summed.
        f1h = proj / "onehour.jsonl"
        f1h.write_text(json.dumps({"type": "assistant", "timestamp": "2026-01-01T11:50:00Z",
            "message": {"model": "claude-opus-5-5", "id": "m1h", "usage": {
                "input_tokens": 0, "output_tokens": 0,
                "cache_creation_input_tokens": 1_000_000, "cache_read_input_tokens": 0,
                "cache_creation": {"ephemeral_1h_input_tokens": 600_000,
                                   "ephemeral_5m_input_tokens": 400_000}}}}) + "\n")
        agg1h = aggregate(parse_root(root))["by_model"].get("claude-opus-5-5", {})
        if agg1h.get("cache_create_1h") != 600_000 or agg1h.get("cache_create") != 1_000_000:
            problems.append(f"parse: 1-hour cache split not read: {agg1h}")
        elif abs(_usd({"claude-opus-5-5": agg1h}) - (0.6 * 8 + 0.4 * 5)) > 1e-9:
            problems.append("_usd: mixed 1h/5m cache writes priced wrong")
        f1h.unlink()
        # a mixed total names the model it could not price.
        mixed = render([dict(records[0], model="claude-new-thing-9")] + records,
                       now=NOW, window_min=60, show_usd=True)
        if "NOT included" not in mixed or "claude-new-thing-9" not in mixed:
            problems.append("render: an unpriced model must be named, not silently dropped")

        # render is well-formed and fail-open on an empty root.
        rep = render(records, now=NOW, window_min=60, show_usd=True)
        if "cache hit ratio" not in rep or "burn rate" not in rep:
            problems.append("render: missing expected sections")
        empty = render([], now=NOW, window_min=60, show_usd=False)
        if "no usage found" not in empty:
            problems.append("render: empty input did not fail open with 'no usage found'")

    if problems:
        print("wf cost selftest: FAIL — " + "; ".join(problems))
        return 1
    print("wf cost selftest: PASS (parses transcripts fail-open over malformed/no-usage "
          "lines; per-model input/output/cache split + cache-hit ratio; 5h session "
          "blocks; burn-rate window; opt-in USD priced only for known models (unknown "
          "-> None, never fabricated); render fails open on empty)")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(
        prog="wf cost",
        description="Local, read-only cost/usage readout from Claude Code transcripts.")
    ap.add_argument("--dir", default=None,
                    help="transcripts root (default: ~/.claude/projects)")
    ap.add_argument("--window-min", type=int, default=BURN_WINDOW_MIN,
                    help=f"burn-rate look-back in minutes (default {BURN_WINDOW_MIN})")
    ap.add_argument("--usd", action="store_true",
                    help="also show an APPROXIMATE USD estimate (editable PRICES table)")
    ap.add_argument("--json", action="store_true", help="emit JSON instead of a report")
    ap.add_argument("--selftest", action="store_true", help="run the selftest")
    args = ap.parse_args(argv)

    if args.selftest:
        return selftest()
    if args.window_min < 1:
        _die("--window-min must be >= 1")

    root = Path(args.dir) if args.dir else DEFAULT_ROOT
    now = datetime.now(timezone.utc)
    records = parse_root(root)
    compactions = parse_compactions(root)
    if args.json:
        agg = aggregate(records)
        blocks = session_blocks(records)
        burn = burn_rate(records, now, args.window_min)
        payload = {
            "root": str(root), "n_records": agg["n_records"],
            "by_model": agg["by_model"], "grand": agg["grand"],
            "cache_hit": agg["cache_hit"],
            "blocks": [{"start": b["start"].isoformat(), "tokens": b["tokens"], "n": b["n"]}
                       for b in blocks],
            "burn": burn,
            "compactions": {"n": len(compactions),
                            "pre_tokens": sum(c["pre"] for c in compactions),
                            "post_tokens": sum(c["post"] for c in compactions),
                            "note": "not in by_model/grand: Claude Code logs no usage "
                                    "for compaction calls; totals are lower bounds"},
        }
        if args.usd:
            payload["approx_usd"] = _usd(agg["by_model"])
        print(json.dumps(payload, default=str, indent=2))
        return 0
    print(render(records, now=now, window_min=args.window_min, show_usd=args.usd,
                 compactions=compactions))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
