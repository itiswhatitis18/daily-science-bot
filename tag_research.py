"""Researched 100+ Tag Bank & Limit-Safe Platform Tag Packer for Science & Finance niches."""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

import requests

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out"
TAG_BANK_PATH = OUT_DIR / "tag_bank.json"
MAX_TAGS_PER_NICHE = 250
YT_TAGS_MAX_CHARS = 490
MAX_YT_SEARCH_CALLS_PER_WEEK = 2

HEADERS = {"User-Agent": "DailyScienceBot/9.0 (https://github.com/itiswhatitis18/daily-science-bot)"}

BLOCKED_TAG_TERMS = (
    "best stock", "buy now", "sell now", "strong buy", "price target", "target price",
    "multibagger", "sure shot", "guaranteed return", "guaranteed profit", "risk free",
    "penny stock", "intraday tip", "stock tip", "trading signal", "crypto pump",
    "100x", "get rich quick", "call option", "put option", "hot stock",
)

# 130+ evergreen Science & Invention Education tags
SEED_SCIENCE_TAGS: dict[str, list[str]] = {
    "core": [
        "science facts", "science shorts", "everyday science", "science explained",
        "science history", "how things work", "physics facts", "chemistry facts",
        "biology facts", "scientific discovery", "stem education", "science trivia",
        "curious minds", "mind blowing science", "amazing science", "science story",
        "real science", "learn science", "science in 60 seconds", "science animation",
        "animated science", "vector science", "visual science", "quick science",
        "daily science", "modern science", "applied science", "weird science",
    ],
    "everyday_invention": [
        "accidental inventions", "invention history", "hidden design", "engineering marvels",
        "everyday objects", "secret history of objects", "who invented it", "failed inventions",
        "industrial design", "origin stories", "how it was made", "patent history",
        "household inventions", "product engineering", "clever engineering", "design secrets",
        "forgotten inventors", "factory history", "materials science", "smart inventions",
        "engineering facts", "mechanical engineering", "electrical engineering", "civil engineering",
        "microchips history", "battery science", "laser science", "plastic history",
    ],
    "physics_space": [
        "space facts", "astronomy shorts", "quantum physics", "relativity explained",
        "thermodynamics", "electromagnetism", "black holes", "solar system facts",
        "orbital mechanics", "rocket science", "nasa history", "speed of light",
        "gravity explained", "optics physics", "sound waves", "fluid dynamics",
        "nuclear physics", "energy transfer", "magnetic fields", "plasma physics",
        "deep space", "astrophysics", "cosmic mysteries", "time dilation",
        "satellite technology", "space exploration", "physics experiments",
    ],
    "human_body_bio": [
        "human body facts", "neuroscience shorts", "brain science", "evolution facts",
        "genetics explained", "dna discovery", "immune system", "sleep science",
        "perception illusion", "memory science", "microbiology", "biochemistry",
        "medical history", "vaccine history", "antibiotics discovery", "cell biology",
        "enzyme mechanics", "human senses", "circadian rhythm", "anatomy facts",
        "physiology facts", "nature engineering", "biomimicry", "animal adaptations",
    ],
    "earth_history": [
        "earth science", "geology facts", "weather science", "ocean mysteries",
        "volcano science", "climate history", "ice age facts", "atmosphere layers",
        "historical mysteries", "science myths debunked", "myth busting", "counterintuitive facts",
        "famous experiments", "nobel prize stories", "laboratory accidents", "science breakthroughs",
        "measurement history", "atomic clock", "calendar history", "map science",
        "navigation history", "radio history", "aviation history", "submarine science",
    ],
}

# 130+ evergreen Financial Literacy, Economics & Business History tags (ZERO stock tips)
SEED_FINANCE_TAGS: dict[str, list[str]] = {
    "core": [
        "financial literacy", "money mechanics", "economics explained", "finance shorts",
        "personal finance education", "how money works", "money psychology", "animated finance",
        "business history", "economic history", "finance basics", "macroeconomics",
        "microeconomics", "wealth education", "smart money habits", "money myths",
        "finance animation", "visual economics", "daily finance", "everyday economics",
        "financial concepts", "money lessons", "money math", "economic principles",
        "market history", "currency history", "banking basics", "central banking",
    ],
    "compounding_math": [
        "compound interest", "rule of 72", "time value of money", "exponential growth",
        "inflation explained", "purchasing power", "real vs nominal", "interest rates",
        "simple vs compound", "saving math", "expense ratio math", "fee drag",
        "opportunity cost", "sunk cost fallacy", "expected value", "probability in money",
        "percentage math", "annualized return", "break even math", "debt snowball concept",
        "minimum payment trap", "amortization explained", "apr vs apy", "present value",
    ],
    "pricing_psychology": [
        "pricing psychology", "decoy effect", "price anchoring", "shrinkflation",
        "loss aversion", "behavioral economics", "mental accounting", "choice architecture",
        "subscription model", "freemium economics", "razor and blades model", "surge pricing",
        "scarcity marketing", "dynamic pricing", "bundle pricing", "hidden fees explained",
        "loyalty program economics", "consumer psychology", "brand moats", "switching costs",
        "network effects", "unit economics", "gross margin explained", "pricing power",
    ],
    "macro_banking": [
        "monetary policy", "fiscal policy", "fractional reserve banking", "central banks",
        "inflation causes", "deflation spiral", "hyperinflation history", "bretton woods",
        "gold standard history", "fiat currency", "supply and demand", "gdp explained",
        "business cycles", "recession mechanics", "bond yield basics", "currency exchange",
        "balance of payments", "trade deficit basics", "tariffs economics", "national debt basics",
        "liquidity crunch", "bank run history", "credit creation", "money supply",
        "purchasing power parity", "wage inflation", "stagflation history",
    ],
    "business_history": [
        "corporate history", "famous business stories", "tulip mania history", "dot com history",
        "industrial revolution", "supply chain history", "container shipping history", "barcodes history",
        "credit card history", "stock exchange history", "insurance origins", "accounting origins",
        "double entry bookkeeping", "startup economics", "economies of scale", "monopoly history",
        "antitrust history", "patent economics", "index fund history", "diversification concept",
        "asset allocation concept", "risk vs reward basics", "emergency fund basics", "tax bracket basics",
    ],
}


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _week_key() -> str:
    now = datetime.datetime.now(datetime.timezone.utc)
    iso = now.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _clean_tag(raw: str) -> str:
    t = re.sub(r"\s+", " ", str(raw or "").lower().lstrip("#")).strip()
    t = re.sub(r"[^a-z0-9\s\-&]", "", t).strip()
    t = re.sub(r"\s+", " ", t)
    if len(t) < 3 or len(t) > 40:
        return ""
    for bad in BLOCKED_TAG_TERMS:
        if bad in t:
            return ""
    return t


def _make_entry(tag: str, cluster: str, source: str = "seed", score: float = 50.0, status: str = "active") -> dict:
    return {
        "tag": tag,
        "cluster": cluster,
        "source": source,
        "score": round(float(score), 2),
        "uses": 0,
        "avg_views_7d": 0.0,
        "avg_retention_pct": 0.0,
        "last_used_at": "",
        "status": status,
    }


def _seed_pool(seed_map: dict[str, list[str]]) -> list[dict]:
    seen: set[str] = set()
    entries: list[dict] = []
    for cluster, tags in seed_map.items():
        for raw in tags:
            t = _clean_tag(raw)
            if t and t not in seen:
                seen.add(t)
                entries.append(_make_entry(t, cluster=cluster, source="seed", score=55.0 if cluster == "core" else 50.0, status="active"))
    return entries


def init_tag_bank() -> dict:
    return {
        "updated_at": _now_iso(),
        "yt_search_calls": {"week": _week_key(), "count": 0},
        "niches": {
            "science": _seed_pool(SEED_SCIENCE_TAGS),
            "finance": _seed_pool(SEED_FINANCE_TAGS),
        },
    }


def load_or_init_tag_bank(path: Path | None = None) -> dict:
    p = path or TAG_BANK_PATH
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("niches"), dict):
                # Ensure both niches exist and have at least seed entries
                for niche, seed_map in (("science", SEED_SCIENCE_TAGS), ("finance", SEED_FINANCE_TAGS)):
                    if not data["niches"].get(niche):
                        data["niches"][niche] = _seed_pool(seed_map)
                return data
        except Exception:
            pass
    bank = init_tag_bank()
    save_tag_bank(bank, p)
    return bank


def save_tag_bank(bank: dict, path: Path | None = None):
    p = path or TAG_BANK_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(bank, indent=2, ensure_ascii=False), encoding="utf-8")


def is_tag_bank_stale(bank: dict, max_age_days: float = 7.0) -> bool:
    raw = str(bank.get("updated_at") or "").strip()
    if not raw:
        return True
    try:
        dt = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        age = (datetime.datetime.now(datetime.timezone.utc) - dt).total_seconds() / 86400.0
        return age >= max_age_days
    except Exception:
        return True


def _fetch_yt_autocomplete(queries: list[str]) -> list[str]:
    out: list[str] = []
    for q in queries[:5]:
        try:
            r = requests.get(
                "https://suggestqueries.google.com/complete/search",
                params={"client": "firefox", "ds": "yt", "hl": "en", "q": q},
                headers=HEADERS,
                timeout=8,
            )
            if r.ok:
                arr = r.json()
                if isinstance(arr, list) and len(arr) > 1 and isinstance(arr[1], list):
                    out.extend(str(x) for x in arr[1][:8])
        except Exception:
            continue
    return out


def _fetch_pytrends_related(seed_term: str) -> list[str]:
    try:
        from pytrends.request import TrendReq
        pt = TrendReq(hl="en-US", tz=330, timeout=(8, 12))
        pt.build_payload([seed_term], timeframe="now 7-d")
        rel = pt.related_queries() or {}
        bucket = rel.get(seed_term) or {}
        out: list[str] = []
        for kind in ("rising", "top"):
            df = bucket.get(kind)
            if df is not None and hasattr(df, "empty") and not df.empty:
                out.extend(str(x) for x in df["query"].tolist()[:8])
        return out
    except Exception:
        return []


def _fetch_yt_search_titles(bank: dict, query: str) -> list[str]:
    api_key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    if not api_key:
        return []
    wk = _week_key()
    tracker = bank.setdefault("yt_search_calls", {"week": wk, "count": 0})
    if tracker.get("week") != wk:
        tracker["week"] = wk
        tracker["count"] = 0
    if int(tracker.get("count") or 0) >= MAX_YT_SEARCH_CALLS_PER_WEEK:
        return []
    try:
        r = requests.get(
            "https://www.googleapis.com/youtube/v3/search",
            params={
                "part": "snippet",
                "q": query,
                "type": "video",
                "videoDuration": "short",
                "order": "viewCount",
                "maxResults": 10,
                "key": api_key,
            },
            timeout=10,
        )
        tracker["count"] = int(tracker.get("count") or 0) + 1
        if not r.ok:
            return []
        phrases: list[str] = []
        for item in r.json().get("items") or []:
            title = str(((item.get("snippet") or {}).get("title")) or "")
            cleaned = re.sub(r"#\S+", "", title)
            cleaned = re.sub(r"[^a-zA-Z0-9\s]", " ", cleaned)
            words = [w.lower() for w in cleaned.split() if len(w) >= 3]
            for n in (2, 3):
                for i in range(0, min(6, max(0, len(words) - n + 1))):
                    phrases.append(" ".join(words[i:i + n]))
        return phrases
    except Exception:
        return []


def refresh_tag_bank(
    niche: str,
    topic_hints: list[str] | None = None,
    bank: dict | None = None,
    path: Path | None = None,
) -> dict:
    """Refresh a niche tag pool from free sources with timeouts and safe pruning."""
    nk = "finance" if (niche or "").lower().startswith("fin") else "science"
    tb = bank if bank is not None else load_or_init_tag_bank(path)
    pool: list[dict] = list((tb.get("niches") or {}).get(nk) or [])
    by_tag = {e["tag"]: e for e in pool if isinstance(e, dict) and e.get("tag")}

    seeds = list(topic_hints or []) + (
        ["science explained", "how things work shorts", "invention history"]
        if nk == "science"
        else ["financial literacy", "how money works", "economics explained"]
    )
    candidates: list[tuple[str, str]] = []

    for s in _fetch_yt_autocomplete(seeds):
        candidates.append((s, "yt_autocomplete"))
    for s in _fetch_pytrends_related(seeds[0]):
        candidates.append((s, "pytrends"))
    for s in _fetch_yt_search_titles(tb, f"{seeds[0]} shorts"):
        candidates.append((s, "yt_search"))
    for t in (topic_hints or []):
        candidates.append((t, "topic_history"))

    for raw, src in candidates:
        tag = _clean_tag(raw)
        if not tag or tag in by_tag:
            continue
        by_tag[tag] = _make_entry(tag, cluster="researched", source=src, score=45.0, status="testing")

    # Prune retired/stale low-score entries if over MAX_TAGS_PER_NICHE
    all_entries = list(by_tag.values())
    if len(all_entries) > MAX_TAGS_PER_NICHE:
        status_rank = {"active": 2, "testing": 1, "retired": 0}
        all_entries.sort(key=lambda e: (status_rank.get(str(e.get("status")), 1), float(e.get("score") or 0.0)), reverse=True)
        all_entries = all_entries[:MAX_TAGS_PER_NICHE]

    tb.setdefault("niches", {})[nk] = all_entries
    tb["updated_at"] = _now_iso()
    save_tag_bank(tb, path)
    return tb


def _yt_tag_wire_len(tags: list[str]) -> int:
    """Compute exact YouTube Data API v3 tags length including commas and quotes on multi-word tags."""
    if not tags:
        return 0
    total = 0
    for i, t in enumerate(tags):
        if i > 0:
            total += 1  # comma
        total += len(f'"{t}"') if " " in t else len(t)
    return total


def _to_hashtag(tag: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9]", "", str(tag or "").title())
    return f"#{clean}" if len(clean) >= 2 else ""


def pack_yt_tags(candidates: list[str], max_chars: int = YT_TAGS_MAX_CHARS) -> list[str]:
    """Pack deduplicated tags strictly within max_chars (counting commas + quotes for multi-word tags)."""
    packed: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        t = _clean_tag(raw)
        if not t or t in seen:
            continue
        trial = packed + [t]
        if _yt_tag_wire_len(trial) <= max_chars:
            packed.append(t)
            seen.add(t)
    return packed


def select_platform_tags(
    niche: str,
    topic: str,
    title: str,
    script_text: str = "",
    tag_bank: dict | None = None,
    winning_clusters: list[str] | None = None,
) -> dict[str, Any]:
    """Select ranked blend: 30% topic-exact + 50% high-score pool winners + 20% untested exploration."""
    nk = "finance" if (niche or "").lower().startswith("fin") else "science"
    tb = tag_bank if tag_bank is not None else load_or_init_tag_bank()
    pool = [e for e in ((tb.get("niches") or {}).get(nk) or []) if isinstance(e, dict) and e.get("status") != "retired"]
    win_set = {str(c).lower() for c in (winning_clusters or [])}

    # 30% topic-exact terms
    topic_terms: list[str] = []
    for raw in (topic, title):
        cleaned = _clean_tag(raw)
        if cleaned:
            topic_terms.append(cleaned)
    words = [w.lower() for w in re.findall(r"[a-zA-Z]{4,}", f"{topic} {title}")][:6]
    for i in range(len(words)):
        if i + 1 < len(words):
            topic_terms.append(f"{words[i]} {words[i + 1]}")
        topic_terms.append(words[i])

    # 50% proven high-score winners
    active_pool = sorted(
        [e for e in pool if e.get("status") == "active"],
        key=lambda e: (1 if str(e.get("cluster") or "").lower() in win_set else 0, float(e.get("score") or 0.0), -int(e.get("uses") or 0)),
        reverse=True,
    )
    winner_terms = [e["tag"] for e in active_pool[:16]]

    # 20% exploration (testing or lowest-use active tags)
    testing_pool = sorted(
        [e for e in pool if e.get("status") == "testing" or int(e.get("uses") or 0) == 0],
        key=lambda e: (int(e.get("uses") or 0), -float(e.get("score") or 0.0)),
    )
    explore_terms = [e["tag"] for e in testing_pool[:8]]

    # Interleave 30% topic / 50% winners / 20% explore before strict 490-char packing
    blended: list[str] = []
    blended.extend(topic_terms[:6])
    blended.extend(winner_terms[:10])
    blended.extend(explore_terms[:4])
    blended.extend(winner_terms[10:])
    blended.extend(topic_terms[6:])

    yt_tags = pack_yt_tags(blended, max_chars=YT_TAGS_MAX_CHARS)

    # Hashtags
    ig_max = max(1, min(5, int(os.environ.get("IG_MAX_HASHTAGS", "5") or "5")))
    raw_htags: list[str] = []
    for t in [topic] + yt_tags[:8]:
        h = _to_hashtag(t)
        if h and h.lower() not in {"#shorts", "#ytshorts", "#youtubeshorts"} and h.lower() not in {x.lower() for x in raw_htags}:
            raw_htags.append(h)
    ig_hashtags = raw_htags[:ig_max]
    fb_hashtags = raw_htags[:5]
    yt_hashtags = ["#Shorts"] + [h for h in raw_htags[:4] if h.lower() != "#shorts"]

    cluster_sig = "|".join(sorted(set(str(e.get("cluster") or "core") for e in active_pool[:4]))) or "core"
    cluster_id = f"{nk}_{hashlib.md5(cluster_sig.encode('utf-8')).hexdigest()[:8]}"

    return {
        "yt_tags": yt_tags,
        "yt_tags_wire_len": _yt_tag_wire_len(yt_tags),
        "yt_hashtags": yt_hashtags[:5],
        "ig_hashtags": ig_hashtags[:ig_max],
        "fb_hashtags": fb_hashtags[:5],
        "tag_cluster_id": cluster_id,
    }


def update_tag_bank_performance(
    niche: str,
    records: list[dict],
    bank: dict | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    """Update tag metrics from weekly analytics, promote winners, and retire chronic low performers."""
    nk = "finance" if (niche or "").lower().startswith("fin") else "science"
    tb = bank if bank is not None else load_or_init_tag_bank(path)
    pool = (tb.get("niches") or {}).get(nk) or []
    by_tag = {e["tag"]: e for e in pool if isinstance(e, dict) and e.get("tag")}

    tag_views: dict[str, list[float]] = {}
    tag_rets: dict[str, list[float]] = {}
    for rec in records:
        views = float(rec.get("views") or rec.get("total_views") or 0.0)
        ret = float(rec.get("avg_pct_viewed") or 0.0)
        for t in (rec.get("tags_used") or []):
            ct = _clean_tag(t)
            if ct and ct in by_tag:
                tag_views.setdefault(ct, []).append(views)
                tag_rets.setdefault(ct, []).append(ret)

    promoted: list[str] = []
    retired: list[str] = []
    all_avgs = sorted(sum(vs) / len(vs) for vs in tag_views.values() if vs)
    q1 = all_avgs[len(all_avgs) // 4] if len(all_avgs) >= 4 else 0.0
    q3 = all_avgs[(len(all_avgs) * 3) // 4] if len(all_avgs) >= 4 else 0.0

    for t, vs in tag_views.items():
        e = by_tag[t]
        avg_v = sum(vs) / len(vs)
        rs = tag_rets.get(t) or [0.0]
        avg_r = sum(rs) / len(rs)
        e["uses"] = int(e.get("uses") or 0) + len(vs)
        e["avg_views_7d"] = round(avg_v, 1)
        e["avg_retention_pct"] = round(avg_r, 1)
        e["score"] = round(min(100.0, max(5.0, 40.0 + avg_v * 0.03 + avg_r * 0.4)), 2)
        e["last_used_at"] = _now_iso()

        if e.get("status") == "testing" and avg_v >= q3 and avg_v > 0:
            e["status"] = "active"
            promoted.append(t)
        elif e["uses"] >= 4 and (avg_v == 0.0 or (q1 > 0 and avg_v <= q1)):
            e["status"] = "retired"
            retired.append(t)

    tb["updated_at"] = _now_iso()
    save_tag_bank(tb, path)
    return {"promoted": promoted, "retired": retired, "updated": len(tag_views)}
