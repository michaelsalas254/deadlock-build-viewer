"""Pick, for each hero, the best saved in-game build: proven to win, and close to what top players buy.

The meta build pages show a real saved build exactly as the game shows it, so Copy Build gives
players that same build in-game (the game can only load builds that are saved in it). This picks
that build from two kinds of candidate:
  - the builds players actually use, with their real results: how much more the players using
    each one win than the hero's average (all ranks, plus Phantom+ where there are enough games),
    shrunk toward "average" when a build has few games;
  - popular and recently updated builds, which may not have a record yet.
Each is scored on that measured edge and on how closely it matches top players' build: the share
of their core items it has (weighted by how many of them buy each), in their buy order, with few
items they don't buy. A build must have most of the core to be picked, so the How to Play summary
(which comes from top players' data) always fits the build shown.

Run after topbuilds.py; it adds a "saved" entry to each hero in data/top_builds.json. Each hero's
pick is reconsidered once a day, or sooner when top players' core build changes.

Usage (normally run by serve.py and the deploy workflow):
    python tools/savedbuilds.py
"""
import json
import math
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from topbuilds import fetch_json, latest_patch, shop_items  # noqa: E402

# Builds that may not have a record yet: the most-favorited updated in the last month, and the newest.
FRESH_CANDIDATES = (("favorites", 100, 30 * 86400), ("updated_at", 60, None))
# Builds with a record: those used in at least PLAYED_MIN_GAMES games, best edge and most played first.
STATS_DAYS = 14
PLAYED_MIN_GAMES = 150
PLAYED_BEST = 12
PLAYED_MOST = 8
WIN_SHRINK = 1000          # games' worth of an average build mixed into each build's record (with many
                           # builds, some look lucky; this keeps a few hundred games from carrying a pick)
HIGH_SHRINK = 200          # the same for Phantom+ games
EDGE_WEIGHT = 15           # a proven 2-point win-rate edge outweighs small differences in closeness
CLOSENESS_WEIGHT = 0.25     # closeness to top players mostly separates near-equal builds
HIGH_GAMES_FULL = 1000      # Phantom+ results count fully (30%) from this many games, less below
REFRESH_HOURS = 24
MIN_RECALL = 0.7           # a build must have most of the core (by buy rate) to be the pick
REQUEST_GAP_SECONDS = 0.35
# The pick's name becomes the title of the site's meta build, so crude joke names are passed over,
# and so are mass-generated builds (one template filled in for every hero).
RUDE_NAME = re.compile(r"\b(gay|bbc|daddy|milf|gyatt|boner|breasts?|boob\w*|sex\w*|porn\w*|cum|nsfw|hentai|horny|thicc|twink|nigg\w*|fag\w*|retard\w*|penis|dick|cock|pussy|ass|anal|nut)\b", re.I)
GENERATED_NAME = re.compile(r"tracklock|\[\d+% WR\]", re.I)   # the template's "[61% WR] [tracklock...]" tag


def latin(text):
    """Mostly written in the Latin alphabet (the site is in English; a build's own text shows as-is)."""
    letters = [c for c in text if c.isalpha()]
    return not letters or sum(c.isascii() for c in letters) >= 0.8 * len(letters)


def usable(build, hero_id):
    """English, finished builds for this hero with a presentable name."""
    name = build.get("name") or ""
    sections = " ".join(c.get("name") or "" for c in (build.get("details") or {}).get("mod_categories") or [])
    return (build.get("hero_id") == hero_id and not build.get("development_build") and build.get("language", 0) == 0
            and latin(name) and latin(sections) and not RUDE_NAME.search(name) and not GENERATED_NAME.search(name))


def closeness(build, tb, items, patch_time):
    """How well a saved build matches top players' build, and the parts of that judgement."""
    core = [(s["id"], s["rate"]) for p in tb["phases"] for s in p["items"]]
    common = {i for i, _ in core} | {s["id"] for s in tb.get("situational", [])}
    page = common | {s["id"] for m in tb.get("matchups", []) for s in m["items"]}
    cats = (build.get("details") or {}).get("mod_categories") or []
    in_cat = [[m["ability_id"] for m in c.get("mods") or [] if m.get("ability_id") in items] for c in cats]
    everything = [i for ids in in_cat for i in ids]
    if not everything or not core:
        return None
    main_cats = [ids for c, ids in zip(cats, in_cat) if not c.get("optional")] or in_cat
    main = [i for ids in main_cats for i in ids]
    total_rate = sum(r for _, r in core)
    present, in_main = set(everything), set(main)
    recall = sum(r for i, r in core if i in present) / total_rate
    main_recall = sum(r for i, r in core if i in in_main) / total_rate
    precision = sum(i in common for i in main) / max(1, len(main))
    first = {}
    for n, i in enumerate(everything):
        first.setdefault(i, n)
    placed = [i for i, _ in core if i in first]
    pairs = [(a, b) for k, a in enumerate(placed) for b in placed[k + 1:]]
    order = sum(first[a] < first[b] for a, b in pairs) / len(pairs) if pairs else 0
    extra = len(present - page)
    walls = sum(len(c.get("name") or "") > 40 for c in cats)   # sections that are just text (shout-outs etc.)
    losers = [i for i in in_main if (tb.get("impacts") or {}).get(str(i), 0) <= -0.02]
    fresh = build.get("last_updated_timestamp", 0) >= patch_time
    score = (0.6 * recall + 0.25 * main_recall + 0.3 * precision + 0.2 * order
             - min(0.3, 0.005 * max(0, extra - 10)) - 0.01 * max(0, len(cats) - 8) - 0.1 * walls - 0.05 * len(losers)
             + (0.03 if fresh else 0))
    return {"score": score, "recall": round(recall, 3), "covered": sum(i in present for i, _ in core), "total": len(core),
            "order": round(order, 3), "extra": extra, "sections": len(cats)}


def build_stats(hero_id, since):
    """The hero's builds' records (all ranks and Phantom+): rank -> (hero's average win rate, rows by build)."""
    out = {}
    for rank, extra in (("all", ""), ("high", "&min_average_badge=90")):
        try:
            rows = fetch_json(f"/analytics/hero-build-stats/{hero_id}?min_unix_timestamp={since}{extra}", tries=3) or []
        except Exception:
            rows = []
        games, wins = sum(r["matches"] for r in rows), sum(r["wins"] for r in rows)
        out[rank] = (wins / games if games else 0.5, {r["hero_build_id"]: r for r in rows})
        time.sleep(REQUEST_GAP_SECONDS)
    return out


def edge(build_id, stats):
    """How much more players using a build win than the hero's average, shrunk for small samples."""
    base, rows = stats["all"]
    r = rows.get(build_id)
    if not r:
        return 0.0, None
    value = (r["wins"] + WIN_SHRINK * base) / (r["matches"] + WIN_SHRINK) - base
    high_base, high_rows = stats["high"]
    h = high_rows.get(build_id)
    if h and h["matches"] >= 50:
        weight = 0.3 * min(1, h["matches"] / HIGH_GAMES_FULL)
        value = (1 - weight) * value + weight * ((h["wins"] + HIGH_SHRINK * high_base) / (h["matches"] + HIGH_SHRINK) - high_base)
    record = {"games": r["matches"], "wins": r["wins"], "players": r.get("players"), "heroWinRate": round(base, 4),
              "highGames": h["matches"] if h else 0, "highWins": h["wins"] if h else 0, "highHeroWinRate": round(high_base, 4)}
    return value, record


def candidates(hero_id, now, stats):
    """Saved builds worth considering: build id -> (build, favorites)."""
    found = {}
    for sort, limit, window in FRESH_CANDIDATES:
        since = f"&min_unix_timestamp={now - window}" if window else ""
        try:
            rows = fetch_json(f"/builds?hero_id={hero_id}&only_latest=true&build_language=English&sort_by={sort}"
                              f"&sort_direction=desc&limit={limit}{since}", tries=3)
        except Exception:
            rows = []
        for e in rows or []:
            b = e.get("hero_build") or {}
            if usable(b, hero_id):
                found.setdefault(b["hero_build_id"], (b, e.get("num_favorites") or 0))
        time.sleep(REQUEST_GAP_SECONDS)
    base, rows = stats["all"]
    played = [r for r in rows.values() if r["matches"] >= PLAYED_MIN_GAMES]
    shrunk = lambda r: (r["wins"] + WIN_SHRINK * base) / (r["matches"] + WIN_SHRINK)  # noqa: E731
    wanted = [r["hero_build_id"] for r in sorted(played, key=shrunk, reverse=True)[:PLAYED_BEST]]
    wanted += [r["hero_build_id"] for r in sorted(played, key=lambda r: -r["matches"])[:PLAYED_MOST]]
    for build_id in dict.fromkeys(wanted):
        if build_id in found:
            continue
        try:
            got = fetch_json(f"/builds?build_id={build_id}&only_latest=true", tries=3)
        except Exception:
            got = []
        if got and usable(got[0].get("hero_build") or {}, hero_id):
            found[build_id] = (got[0]["hero_build"], got[0].get("num_favorites") or 0)
        time.sleep(REQUEST_GAP_SECONDS)
    return found.values()


def pick_for(hero_id, tb, items, now, patch_time):
    # Builds' records since the latest patch once it is a few days old, otherwise over two weeks.
    since = patch_time if now - patch_time >= 4 * 86400 else now - STATS_DAYS * 86400
    stats = build_stats(hero_id, since)
    ranked = []
    for build, favorites in candidates(hero_id, now, stats):
        c = closeness(build, tb, items, patch_time)
        if not c or c["recall"] < MIN_RECALL:
            continue
        lead, record = edge(build["hero_build_id"], stats)
        score = CLOSENESS_WEIGHT * c["score"] + EDGE_WEIGHT * lead + 0.02 * math.log10(1 + favorites)
        ranked.append((score, c, build, favorites, record, lead))
    # Proven first: when builds with a real record beat the hero's average, the pick is one of them;
    # a build nobody has played yet only gets the spot when none does.
    proven = [r for r in ranked if r[4] and r[4]["games"] >= PLAYED_MIN_GAMES and r[5] > 0]
    pool = proven or ranked
    best = max(pool, key=lambda r: r[0]) if pool else None
    if os.environ.get("SHOW_PICKS"):
        for score, c, build, _, record, _lead in sorted(pool, key=lambda x: -x[0])[:3]:
            rec = f"{record['games']}g {100 * record['wins'] / record['games']:.1f}% vs {100 * record['heroWinRate']:.1f}%" if record else "no record"
            print(f"    {score:.3f} {build['hero_build_id']} {(build.get('name') or '')[:40]:40} recall {c['recall']} order {c['order']} extra {c['extra']} | {rec}")
    if not best:
        return None
    _, c, build, favorites, record, _ = best
    return {"id": build["hero_build_id"], "version": build["version"], "name": build.get("name"), "favorites": favorites,
            **{k: v for k, v in c.items() if k != "score"}, "record": record, "recordSince": since, "build": build}


def refresh(root, log=print):
    path = os.path.join(root, "data", "top_builds.json")
    cache_path = os.path.join(root, "data", "saved_builds.json")
    with open(path, encoding="utf-8") as f:
        tops = json.load(f)
    try:
        with open(cache_path, encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        cache = {}
    items = set(shop_items())
    now = int(time.time())
    patch_time, _ = latest_patch(now)
    picked = refreshed = proven = 0
    for hero_id, tb in tops["heroes"].items():
        core_key = ",".join(str(s["id"]) for p in tb["phases"] for s in p["items"])
        old = cache.get(hero_id)
        if (not old or old.get("core") != core_key or old.get("rule") != 4
                or now - old.get("checked", 0) > REFRESH_HOURS * 3600 or old.get("checked", 0) < patch_time):
            old = cache[hero_id] = {"checked": now, "core": core_key, "rule": 4, "pick": pick_for(int(hero_id), tb, items, now, patch_time)}
            refreshed += 1
        if old.get("pick"):
            tb["saved"] = old["pick"]
            picked += 1
            proven += bool(old["pick"].get("record"))
        else:
            tb.pop("saved", None)
    with open(cache_path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(cache, f, separators=(",", ":"))
    os.replace(cache_path + ".tmp", cache_path)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(tops, f, separators=(",", ":"))
    os.replace(path + ".tmp", path)
    log(f"Saved builds: {picked} of {len(tops['heroes'])} heroes have a saved build to show and copy, "
        f"{proven} with a record of real games ({refreshed} re-picked).")


if __name__ == "__main__":
    refresh(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
