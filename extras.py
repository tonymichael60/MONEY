"""Money extras, ported from the India day-trader pack (MIT, Jake Schincariol / mshakirc):
Nifty 500 scanner, news, Time Machine (10,000 replays) and a risk check. Read-only: nothing is ordered."""
import datetime
import json
import random
import re
import statistics
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import email.utils

import data as D
import engine as E

# ---------------------------------------------------------------- scanner (daily closes)

SETUPS = (("breakout_20d", "20-day closing-high breakout"), ("bull_flag", "Bull flag"),
          ("reclaim_ma20", "Reclaimed the 20-day average"), ("oversold", "Oversold (RSI under 30)"),
          ("oversold_bounce", "Oversold bounce"))


def rsi(closes, n=14):
    """Wilder's RSI on closes."""
    if len(closes) < n + 1:
        return None
    g = [max(0.0, closes[i] - closes[i - 1]) for i in range(1, len(closes))]
    lo = [max(0.0, closes[i - 1] - closes[i]) for i in range(1, len(closes))]
    ag, al = sum(g[:n]) / n, sum(lo[:n]) / n
    for i in range(n, len(g)):
        ag = (ag * (n - 1) + g[i]) / n
        al = (al * (n - 1) + lo[i]) / n
    return 100 - 100 / (1 + ag / al) if al else 100.0


def find_setups(c):
    """closes (oldest first, at least 30) -> setup keys and the numbers behind them."""
    last = c[-1]
    hi20 = max(c[-21:-1])
    ma20 = sum(c[-20:]) / 20.0
    ma20_prev = sum(c[-21:-1]) / 20.0
    run = c[-6] / c[-16] - 1
    rng5 = (max(c[-5:]) - min(c[-5:])) / last
    r, r_prev = rsi(c), rsi(c[:-1])
    tags = []
    if last > hi20:
        tags.append("breakout_20d")
    if run > 0.10 and rng5 < 0.05:
        tags.append("bull_flag")
    if c[-2] < ma20_prev and last > ma20:
        tags.append("reclaim_ma20")
    if r is not None and r < 30:
        tags.append("oversold")
    if r_prev is not None and r_prev < 30 and last > c[-2]:
        tags.append("oversold_bounce")
    return tags, {"rsi": round(r, 1) if r is not None else None, "high20": round(hi20, 2), "ma20": round(ma20, 2),
                  "run_pct": round(run * 100, 2), "range5_pct": round(rng5 * 100, 2)}


def scan(list_name="nifty500", progress=None):
    """Daily-close setups for a whole list. Today's bar counts only after 3:30 PM IST."""
    names = D.universe(list_name)
    syms = [x["symbol"] for x in names]
    label = {x["symbol"]: x.get("name") or "" for x in names}
    if progress:
        progress(0, 2, "Daily closes for %d stocks" % len(syms))
    daily = D.yahoo_daily(syms)          # 20 stocks a request: fast for 500 stocks
    st = D.market_status()
    today = datetime.date.fromisoformat(st["date"])
    done = st["phase"] not in ("pre-open", "first hour", "open")
    rows, counts = [], {k: 0 for k, _ in SETUPS}
    for s in syms:
        d = daily.get(s) or {}
        days = sorted(k for k in d if d[k] is not None and (k < today or (k == today and done)))
        c = [d[k] for k in days][-80:]
        if len(c) < 30:
            continue
        tags, nums = find_setups(c)
        if not tags:
            continue
        for t in tags:
            counts[t] += 1
        rows.append(dict(symbol=s, name=label.get(s, ""), close=round(c[-1], 2), date=days[-1].isoformat(),
                         change_pct=round(100 * (c[-1] / c[-2] - 1), 2), setups=tags, **nums))
    rows.sort(key=lambda r: (-len(r["setups"]), -abs(r["change_pct"])))
    return {"list": list_name, "scanned": len(syms), "with_data": sum(1 for s in syms if daily.get(s)),
            "as_of": rows[0]["date"] if rows else None, "counts": counts,
            "labels": dict(SETUPS), "rows": rows}


# ---------------------------------------------------------------- news (Google News India)

KEYWORDS = [
    ("earnings", r"\bearnings\b|\bresults\b|\bEPS\b|\bguidance\b|\bforecast\b|\bQ[1-4]\b|\bprofit\b"),
    ("analyst", r"\bupgrade[sd]?\b|\bdowngrade[sd]?\b|price target|\boutperform\b|\bunderperform\b|\bbuy rating\b|\btarget price\b"),
    ("legal", r"\blawsuit\b|\bsued\b|\bprobe\b|\binvestigation\b|\bSEBI order\b|\bCCI\b|\bcourt\b"),
    ("deal", r"\bacqui(?:re|res|red|sition)\b|\bmerger\b|\bbuyout\b|\btakeover\b|\bdeal\b|\border win\b|\bbags\b"),
    ("capital", r"\bdividend\b|\bbuyback\b|\bstock split\b|\bbonus\b|\bQIP\b|\boffering\b"),
    ("people", r"\bCEO\b|\bCFO\b|\bMD\b|\bresign|\bsteps down\b|\bappoint"),
    ("risk", r"\bdefault\b|\bdelist|\bhack|\bbreach\b|\boutage\b|\bpledge|\braid\b"),
    ("halt", r"\bupper circuit\b|\blower circuit\b|\bhalt(?:s|ed)?\b"),
    ("regulatory", r"\bSEBI\b|\bRBI\b|\bUSFDA\b|\bFDA\b|\bapproval\b|\blicen[cs]e\b"),
    ("macro", r"\brepo rate\b|\binflation\b|\bGDP\b|\bFII|\bFPI|\bNifty\b|\bSensex\b|\btariffs?\b"),
]
GNEWS = "https://news.google.com/rss/search?q=%s&hl=en-IN&gl=IN&ceid=IN:en"


def short_name(name):
    n = re.sub(r"\s+", " ", str(name or "")).strip()
    n = re.sub(r"\s*\b(Limited|Ltd\.?|LIMITED|LTD\.?)$", "", n).strip()
    return n.title() if n.isupper() else n


def _company(sym):
    for lst in ("nifty500", "nifty100"):
        try:
            for x in D.universe(lst):
                if x["symbol"] == sym:
                    return x.get("name") or ""
        except D.DataError:
            pass
    return ""


def news(sym, hours=48, limit=12):
    """Headlines on one NSE stock from Google News India, newest first, tagged by what moves stocks."""
    sym = (sym or "").strip().upper().replace(".NS", "")
    if not sym:
        raise D.DataError("type an NSE stock symbol")
    name = short_name(_company(sym))
    who = '"%s"' % name if name else '"%s" NSE' % sym
    q = urllib.parse.quote_plus("%s when:%dd" % (who, max(1, -(-hours // 24))))
    text = D._cached("news-%s.xml" % D.fname(sym), 600, lambda: D._get(GNEWS % q))
    try:
        root = ET.fromstring(text.encode("utf-8") if isinstance(text, str) else text)
    except ET.ParseError:
        raise D.DataError("could not read Google News")
    now = datetime.datetime.now(datetime.timezone.utc)
    items, seen = [], set()
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        src = (it.findtext("source") or "").strip()
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3]
        key = re.sub(r"\W+", " ", title.lower()).strip()
        if not title or key in seen:
            continue
        seen.add(key)
        try:
            t = email.utils.parsedate_to_datetime(it.findtext("pubDate") or "")
        except (TypeError, ValueError):
            t = None
        if t and (now - t).total_seconds() > hours * 3600:
            continue
        ist = (t.astimezone(datetime.timezone(datetime.timedelta(hours=5, minutes=30))) if t else None)
        items.append({"title": title, "source": src, "link": it.findtext("link") or "",
                      "time": ist.strftime("%d %b %I:%M %p") if ist else "", "ts": t.timestamp() if t else 0,
                      "tags": [lab for lab, rx in KEYWORDS if re.search(rx, title, re.I)]})
    items.sort(key=lambda x: -x["ts"])
    return {"symbol": sym, "company": name, "hours": hours, "items": items[:limit]}


# ---------------------------------------------------------------- Time Machine (10,000 replays)

SESSION_BARS = 75            # 9:15 to 3:30 on 5-minute bars


def time_machine(sym, side, entry, stop, target, from_time=None, flat_by="15:10", replays=10000, seed=19, window=2):
    """Replay the rest of the day 10,000 times from the stock's own 5-minute bars (last ~40 sessions):
    each step draws a past session's bar at about the same time of day, scaled to the current price.
    Counts target first, stop first (a bar touching both counts as the stop), or neither by the flat-by time."""
    try:
        days = D.bars(sym, 5)
    except D.DataError:
        raise D.DataError("no 5-minute data for %s: check the symbol (as on NSE, e.g. HDFCBANK, M&M)" % sym)
    st = D.market_status()
    today = datetime.date.fromisoformat(st["date"])
    sessions = [days[d] for d in sorted(days) if d < today and len(days[d]) >= SESSION_BARS - 3]
    sessions = [{b["m"] // 5: b for b in s} for s in sessions[-40:]]
    if len(sessions) < 10:
        raise D.DataError("not enough past sessions for %s" % sym)
    pool = [[] for _ in range(SESSION_BARS)]
    for s in sessions:
        for i in range(1, SESSION_BARS):
            if i in s and (i - 1) in s and s[i - 1]["c"]:
                pc = s[i - 1]["c"]
                b = s[i]
                pool[i].append((b["h"] / pc, b["l"] / pc, b["c"] / pc))
    if from_time:
        hh, mm = map(int, from_time.split(":")[:2])
    else:
        t = D.now_ist()
        hh, mm = (t.hour, t.minute) if st["phase"] in ("first hour", "open") else (10, 15)
    k = max(0, min(SESSION_BARS - 2, ((hh * 60 + mm) - (9 * 60 + 15)) // 5))
    fh, fm = map(int, flat_by.split(":"))
    last = min(SESSION_BARS - 1, ((fh * 60 + fm) - (9 * 60 + 15)) // 5 - 1)
    if last <= k:
        raise D.DataError("no time left before %s" % flat_by)
    long = side == "buy"
    risk = (entry - stop) if long else (stop - entry)
    if risk <= 0:
        raise D.DataError("the stop must be on the losing side of the entry")
    r_target = ((target - entry) if long else (entry - target)) / risk
    rng = random.Random(seed)
    cnt = {"target": 0, "stop": 0, "close": 0}
    Rs, closes, green = [], [], 0
    for _ in range(replays):
        p, out = entry, None
        for i in range(k + 1, last + 1):
            j = min(SESSION_BARS - 1, max(1, i + rng.randint(-window, window)))
            if not pool[j]:
                continue
            h, l, c = rng.choice(pool[j])
            hi, lo = p * h, p * l
            if out is None:
                if long:
                    out = "stop" if lo <= stop else "target" if hi >= target else None
                else:
                    out = "stop" if hi >= stop else "target" if lo <= target else None
                if out:
                    break
            p = p * c
        out = out or "close"
        cnt[out] += 1
        R = r_target if out == "target" else -1.0 if out == "stop" else ((p - entry) if long else (entry - p)) / risk
        Rs.append(R)
        green += R > 0
        if out == "close":
            closes.append(p)
    pt, ps = cnt["target"] / replays, cnt["stop"] / replays
    avg = statistics.mean(Rs)
    verdict = _verdict(pt, ps, r_target, avg)
    return {"symbol": sym, "side": side, "entry": entry, "stop": stop, "target": round(target, 2),
            "from": "%02d:%02d" % (hh, mm), "flat_by": flat_by, "replays": replays, "sessions": len(sessions),
            "p_target": round(pt, 4), "p_stop": round(ps, 4), "p_neither": round(cnt["close"] / replays, 4),
            "p_green": round(green / replays, 4), "avg_R": round(avg, 3), "r_at_target": round(r_target, 2),
            "median_close": round(statistics.median(closes), 2) if closes else None, "verdict": verdict,
            "notes": _notes(cnt["close"] / replays, flat_by)}


COIN_FLIP, STRONG = 0.05, 0.15


def _verdict(pt, ps, r, avg):
    """Same reading as the pack: at r:1 the target must win 1/(1+r) of the replays that hit a side to break even."""
    if pt + ps <= 0:
        return "No replay reached the target or the stop before the flat-by time."
    share, even = pt / (pt + ps), 1.0 / (1.0 + r)
    d = share - even
    head = ("Close to break-even" if abs(d) < COIN_FLIP else
            ("Leans toward the target" if d > 0 else "Leans toward the stop") if abs(d) < STRONG else
            ("Strongly toward the target" if d > 0 else "Strongly toward the stop"))
    line = ("%s: at 1:%g the target has to come first in %.0f%% of the replays that hit a side to break even; "
            "it did in %.0f%% (target first %.1f%%, stop first %.1f%%). Average %+.2fR."
            % (head, round(r, 2), 100 * even, 100 * share, 100 * pt, 100 * ps, avg))
    return line


def _notes(pn, flat_by):
    return (["%.0f%% of the replays hit neither by %s: the price then decides those." % (100 * pn, flat_by)]
            if pn > 0.40 else [])


# ---------------------------------------------------------------- risk check

def risk_check(c, p, now=None):
    """PASS / BLOCK for one planned trade (a calculator result), against Money's rules."""
    st = D.market_status()
    t = now or D.now_ist().strftime("%H:%M")
    s = 1 if c.get("side") == "buy" else -1
    entry, stop, target, qty = c.get("entry") or c.get("trigger"), c.get("stop"), c.get("target"), c.get("qty") or 0
    risk = abs(entry - stop) if entry and stop else 0
    rr = abs(target - entry) / risk if risk and target else 0
    budget = float(p.get("budget") or 0)
    cap = budget * p.get("max_position_pct", 75) / 100
    checks = [
        ("Stop-loss set", bool(stop) and s * (entry - stop) > 0, "stop ₹%.2f" % stop if stop else "no stop"),
        ("Loss at stop within your max loss", qty * risk <= p["max_loss"] + 1e-6,
         "₹%.0f of ₹%.0f allowed" % (qty * risk, p["max_loss"])),
        ("Risk : reward at least 1 : 1.5", rr >= 1.5 - 1e-6, "1 : %.2f" % rr),
        ("Position within %d%% of budget" % p.get("max_position_pct", 75), qty * entry <= cap + 1e-6,
         "₹%.0f of ₹%.0f" % (qty * entry, cap)),
        ("At least 1 share", qty >= 1, "%d shares" % qty),
        ("Market open now", st["phase"] in ("first hour", "open"), "NSE %s" % st["phase"]),
        ("Before the 2:30 PM entry cut-off", t <= p.get("cutoff", "14:30"), "now %s IST" % t),
    ]
    out = [{"check": a, "ok": bool(b), "detail": d} for a, b, d in checks]
    hard = [x for x in out[:5] if not x["ok"]]
    timing = [x for x in out[5:] if not x["ok"]]
    verdict = "BLOCK" if hard else ("WAIT" if timing else "PASS")
    why = "; ".join(x["check"] for x in hard + timing) or "all rules met"
    return {"verdict": verdict, "why": why, "checks": out}
