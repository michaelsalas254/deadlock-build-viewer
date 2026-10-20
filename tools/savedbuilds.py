"""Pick, for each hero, the saved in-game build closest to what top players buy.

The meta build pages show a real saved build exactly as the game shows it, so Copy Build gives
players that same build in-game (the game can only load builds that are saved in it). This picks
that build: among popular and recently updated English builds for the hero, the one that covers
top players' core items (weighted by how many of them buy each), keeps them in roughly the order
they buy them, and adds the least else.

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

# Where candidates come from: the most-favorited builds updated in the last month, and the newest.
CANDIDATES = (("favorites", 100, 30 * 86400), ("updated_at", 60, None))
REFRESH_HOURS = 24
MIN_RECALL = 0.6           # a saved build must have most of the core (by buy rate) to be the pick
REQUEST_GAP_SECONDS = 0.5
# The pick's name becomes the title of the site's meta build, so crude joke names are passed over,
# and so are mass-generated builds (one template filled in for every hero).
RUDE_NAME = re.compile(r"\b(bbc|daddy|milf|gyatt|boner|breasts?|boob\w*|sex\w*|porn\w*|cum|nsfw|hentai|horny|thicc|twink|nigg\w*|fag\w*|retard\w*|penis|dick|cock|pussy|ass|anal|nut)\b", re.I)
GENERATED_NAME = re.compile(r"tracklock|\[\d+% WR\]", re.I)   # the template's "[61% WR] [tracklock...]" tag


def score_build(build, tb, items, patch_time):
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
    present = set(everything)
    recall = sum(r for i, r in core if i in present) / total_rate
    main_recall = sum(r for i, r in core if i in set(main)) / total_rate
    precision = sum(i in common for i in main) / max(1, len(main))
    first = {}
    for n, i in enumerate(everything):
        first.setdefault(i, n)
    placed = [i for i, _ in core if i in first]
    pairs = [(a, b) for k, a in enumerate(placed) for b in placed[k + 1:]]
    order = sum(first[a] < first[b] for a, b in pairs) / len(pairs) if pairs else 0
    extra = len(present - page)
    walls = sum(len(c.get("name") or "") > 40 for c in cats)   # sections that are just text (shout-outs etc.)
    losers = [i for i in set(main) if (tb.get("impacts") or {}).get(str(i), 0) <= -0.02]
    fresh = build.get("last_updated_timestamp", 0) >= patch_time
    score = (recall + 0.4 * main_recall + 0.5 * precision + 0.3 * order
             - 0.015 * max(0, extra - 4) - 0.03 * max(0, len(cats) - 7) - 0.15 * walls - 0.1 * len(losers)
             + (0.05 if fresh else 0))
    return {"score": score, "recall": round(recall, 3), "covered": sum(i in present for i, _ in core), "total": len(core),
            "order": round(order, 3), "extra": extra, "sections": len(cats)}


def candidates(hero_id, now):
    found = {}
    for sort, limit, window in CANDIDATES:
        since = f"&min_unix_timestamp={now - window}" if window else ""
        try:
            rows = fetch_json(f"/builds?hero_id={hero_id}&only_latest=true&build_language=English&sort_by={sort}"
                              f"&sort_direction=desc&limit={limit}{since}", tries=3)
        except Exception:
            rows = []
        for e in rows or []:
            b = e.get("hero_build") or {}
            if (b.get("hero_id") == hero_id and not b.get("development_build") and not RUDE_NAME.search(b.get("name") or "")
                    and not GENERATED_NAME.search(b.get("name") or "")):
                found.setdefault(b["hero_build_id"], (b, e.get("num_favorites") or 0))
        time.sleep(REQUEST_GAP_SECONDS)
    return found.values()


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
    picked = refreshed = 0
    for hero_id, tb in tops["heroes"].items():
        core_key = ",".join(str(s["id"]) for p in tb["phases"] for s in p["items"])
        old = cache.get(hero_id)
        if not old or old.get("core") != core_key or now - old.get("checked", 0) > REFRESH_HOURS * 3600 or old.get("checked", 0) < patch_time:
            best = None
            for build, favorites in candidates(int(hero_id), now):
                s = score_build(build, tb, items, patch_time)
                if s and (best is None or s["score"] + 0.02 * math.log10(1 + favorites) > best[0]):
                    best = (s["score"] + 0.02 * math.log10(1 + favorites), s, build, favorites)
            pick = None
            if best and best[1]["recall"] >= MIN_RECALL:
                _, s, build, favorites = best
                pick = {"id": build["hero_build_id"], "version": build["version"], "name": build.get("name"), "favorites": favorites,
                        **{k: v for k, v in s.items() if k != "score"}, "build": build}
            old = cache[hero_id] = {"checked": now, "core": core_key, "pick": pick}
            refreshed += 1
        if old.get("pick"):
            tb["saved"] = old["pick"]
            picked += 1
        else:
            tb.pop("saved", None)
    with open(cache_path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(cache, f, separators=(",", ":"))
    os.replace(cache_path + ".tmp", cache_path)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(tops, f, separators=(",", ":"))
    os.replace(path + ".tmp", path)
    log(f"Saved builds: {picked} of {len(tops['heroes'])} heroes have a saved build to show and copy ({refreshed} re-picked).")


if __name__ == "__main__":
    refresh(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
