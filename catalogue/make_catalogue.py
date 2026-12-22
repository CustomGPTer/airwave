#!/usr/bin/env python3
"""Rebuilds the podcast catalogue that ships inside Airwave (app/src/main/assets/catalogue.bin, a gzipped JSON file).

What goes in:
  * Apple's public podcast charts for every category and sub-category (up to 200 each) in six
    English-speaking countries: UK, US, Australia, Canada, Ireland and New Zealand.
  * The Conspiracy section, built from the searches listed in tools/conspiracy.txt.
  * The Independent Voices starter list in tools/voices.txt.
Only English-language podcasts are kept: each podcast's own feed says what language it is in.
No key or account is needed.

Run from the project folder:   python3 tools/make_catalogue.py
Takes one to two hours, most of it polite waiting between requests. It can be stopped and run again:
finished steps are remembered in the work folder (--work, default tools/.catalogue-work).
"""
import argparse
import concurrent.futures as cf
import gzip
import hashlib
import json
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "Airwave-catalogue/1.2"
COUNTRIES = ["gb", "us", "au", "ca", "ie", "nz"]
# Nearly every picture link starts and ends the same way, so only the middle is stored. The app puts the two ends back.
ART_START = "https://is1-ssl.mzstatic.com/image/thumb/"
ART_END = "/300x300bb.jpg"
HERE = os.path.dirname(os.path.abspath(__file__))


def say(*a):
    print(*a, file=sys.stderr, flush=True)


def compact(art):
    return art[len(ART_START):-len(ART_END)] if art.startswith(ART_START) and art.endswith(ART_END) else art


def get(url, tries=6, wait=4):
    for n in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8"))
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError, TimeoutError, OSError) as e:
            if n == tries - 1:
                raise
            say(f"   retry in {wait}s ({e})")
            time.sleep(wait)
            wait = min(wait * 2, 60)


class Work:
    """Remembers finished steps between runs, one small file each."""

    def __init__(self, folder):
        self.folder = folder
        os.makedirs(folder, exist_ok=True)

    def path(self, name):
        return os.path.join(self.folder, name + ".json")

    def load(self, name, default=None):
        try:
            with open(self.path(name), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return default

    def save(self, name, value):
        tmp = self.path(name) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, self.path(name))


def genre_tree():
    """[[id, name, parent id or '']] for every podcast category, main ones in A to Z order, each followed by its sub-categories."""
    root = get("https://itunes.apple.com/WebObjects/MZStoreServices.woa/ws/genres?id=26")["26"]
    out = []
    for gid, g in sorted(root["subgenres"].items(), key=lambda kv: kv[1]["name"]):
        out.append([gid, g["name"], ""])
        for sid, s in sorted(g.get("subgenres", {}).items(), key=lambda kv: kv[1]["name"]):
            out.append([sid, s["name"], gid])
    return out


def chart(country, genre):
    g = f"/genre={genre}" if genre else ""
    feed = get(f"https://itunes.apple.com/{country}/rss/toppodcasts/limit=200{g}/json").get("feed", {})
    entries = feed.get("entry", [])
    if isinstance(entries, dict):
        entries = [entries]
    out = []
    for e in entries:
        pid = e.get("id", {}).get("attributes", {}).get("im:id", "")
        if pid:
            out.append([pid, e.get("im:name", {}).get("label", ""), e.get("im:artist", {}).get("label", "")])
    return out


def all_charts(work, countries, tree):
    """{country: {genre id: [[id, title, author]]}}, one country at a time on its own thread."""
    charts = work.load("charts", {})
    lock = threading.Lock()

    def one(cc):
        mine = charts.setdefault(cc, {})
        for gid in [""] + [g[0] for g in tree]:
            if gid in mine:
                continue
            try:
                mine[gid] = chart(cc, gid)
            except Exception as e:      # a chart Apple will not give today is left out, not fatal
                say(f"   {cc} {gid}: gave up ({e})")
                mine[gid] = []
            time.sleep(0.8)
            if len(mine) % 20 == 0:
                with lock:
                    work.save("charts", charts)
        say(f"   charts for {cc}: {sum(len(v) for v in mine.values())} entries in {len(mine)} lists")

    with cf.ThreadPoolExecutor(3) as ex:
        list(ex.map(one, countries))
    work.save("charts", charts)
    return charts


def lookups(work, wanted):
    """wanted: {id: country}. Returns {id: [feed, picture, title, author]} for podcasts that have a public feed."""
    info = work.load("info", {})
    missed = set(work.load("info-missed", []))
    by_country = {}
    for pid, cc in wanted.items():
        if pid not in info and pid not in missed:
            by_country.setdefault(cc, []).append(pid)
    batches = [(cc, ids[i:i + 150]) for cc, ids in by_country.items() for i in range(0, len(ids), 150)]
    todo = sum(len(part) for _, part in batches)
    lock, done = threading.Lock(), [0, 0]

    def one(batch):
        cc, part = batch
        try:
            res = get(f"https://itunes.apple.com/lookup?entity=podcast&country={cc}&id=" + ",".join(part)).get("results", [])
        except Exception as e:
            say(f"   lookup failed, skipping {len(part)} ({e})")
            res = []
        with lock:
            got = set()
            for r in res:
                add_result(info, r)
                got.add(str(r.get("collectionId")))
            missed.update(p for p in part if p not in got or p not in info)
            done[0] += len(part)
            done[1] += 1
            if done[1] % 10 == 0:
                say(f"   feed links {done[0]}/{todo}")
                work.save("info", info)
                work.save("info-missed", sorted(missed))
        time.sleep(2.5)

    with cf.ThreadPoolExecutor(3) as ex:     # three at a time keeps under Apple's limit of about twenty requests a minute
        list(ex.map(one, batches))
    work.save("info", info)
    work.save("info-missed", sorted(missed))
    return info


def add_result(info, r):
    feed = (r.get("feedUrl") or "").strip()
    pid = str(r.get("collectionId") or "")
    if not pid or not feed.startswith("http"):
        return False
    art = (r.get("artworkUrl600") or r.get("artworkUrl100") or "").replace("600x600bb", "300x300bb")
    info[pid] = [feed, art, r.get("collectionName") or "", r.get("artistName") or ""]
    return True


def search(term, country, limit=200):
    q = urllib.parse.urlencode({"media": "podcast", "limit": limit, "country": country, "term": term})
    try:
        return get("https://itunes.apple.com/search?" + q, tries=9).get("results", [])
    except Exception as e:      # Apple turning one search away is not worth losing the whole run for
        say(f"   search for '{term}' in {country} gave up ({e})")
        return []
    finally:
        time.sleep(4)


def read_rows(name):
    """Lines of 'left | right' from a text file beside this script, skipping blank lines and # notes."""
    out = []
    with open(os.path.join(HERE, name), encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                left, _, right = line.partition("|")
                out.append((left.strip(), right.strip()))
    return out


def plain(s):
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def conspiracy(work, info):
    """[[row name, [ids]]]: each row is its searches, UK and US, merged a result at a time so no one search dominates."""
    saved = work.load("conspiracy")
    if saved is not None:
        for row in saved["found"]:
            info.setdefault(row[0], row[1])
        return saved["rows"]
    rows, found = [], []
    for name, words in read_rows("conspiracy.txt"):
        results = []
        for term in [w.strip() for w in words.split(",") if w.strip()]:
            for cc in ("gb", "us"):
                keys = [k for k in re.split(r"[^a-z0-9]+", term.lower()) if len(k) > 2]
                hits = []
                for r in search(term, cc):
                    pid = str(r.get("collectionId") or "")
                    if add_result(info, r):
                        found.append([pid, info[pid]])
                        title = (r.get("collectionName") or "").lower()
                        hits.append((0 if any(k in title for k in keys) else 1, pid))
                # shows with the word in their title first, each group in Apple's own order
                results.append([pid for _, pid in sorted(hits, key=lambda h: h[0])])
                say(f"   {name}: '{term}' in {cc}: {len(hits)}")
        merged, seen = [], set()
        for n in range(max((len(r) for r in results), default=0)):
            for r in results:
                if n < len(r) and r[n] not in seen:
                    seen.add(r[n])
                    merged.append(r[n])
        rows.append([name, merged[:400]])
    work.save("conspiracy", {"rows": rows, "found": found})
    return rows


def voices(work, info):
    """Ids for the shows named in voices.txt, in that order. A show Apple cannot find is left out and reported.
    Shows found on an earlier run are remembered by title, so only new lines in voices.txt are searched for."""
    saved = work.load("voices") or {}
    known = saved.get("map", {})
    for row in saved.get("found", []):
        info.setdefault(row[0], row[1])
    ids = []
    for title, hint in read_rows("voices.txt"):
        pick = known.get(title)
        want, hint_p = plain(title), plain(hint)
        if not pick:                        # a show already met in the charts needs no search
            pick = next((pid for pid, i in info.items() if plain(i[2]) == want and (not hint_p or hint_p in plain(i[2] + i[3]))), None)
            if pick:
                known[title] = pick
                say(f"   voices: {title}  ->  {info[pick][2]} ({info[pick][3]})")
        if not pick:
            for cc in ("us", "gb"):
                results = search(title, cc, 25)
                if not results:             # Apple answers a search it is tired of with an empty list; ask once more, slowly
                    time.sleep(20)
                    results = search(title, cc, 25)
                for r in results:
                    name, maker = plain(r.get("collectionName") or ""), plain(r.get("artistName") or "")
                    name_ok = name == want or name.startswith(want) or (len(name) > 5 and want.startswith(name))
                    hint_ok = not hint_p or hint_p in name or hint_p in maker
                    if name_ok and hint_ok and add_result(info, r):
                        pick = str(r["collectionId"])
                        break
                if pick:
                    break
            if pick:
                known[title] = pick
                saved.setdefault("found", []).append([pick, info[pick]])
                say(f"   voices: {title}  ->  {info[pick][2]} ({info[pick][3]})")
            else:
                say(f"   voices: NOT FOUND  {title}")
        if pick and pick not in ids:
            ids.append(pick)
    saved["map"] = known
    work.save("voices", saved)
    return ids


# ---- English only ----

OTHER_SCRIPT = re.compile("[Ͱ-ϿЀ-ԯ֐-ۿऀ-෿฀-໿ᄀ-ᇿ぀-ヿ㐀-鿿가-힯]")
OTHER_WORDS = set("le la les des du et pour avec dans sur une est el los las del y con para por un que en der die das und mit für von ist ein eine "
                  "het een van voor met op o os as do da em não com uma il di che per gli og på av med för och det som".split())
ENGLISH_WORDS = set("the and of with for to in on a an is your you my our from by at show podcast talk radio news stories story life world".split())
LANG_TAG = re.compile(r"<language[^>]*>\s*(?:<!\[CDATA\[)?\s*([A-Za-z]{2,3})(?:[-_][A-Za-z0-9-]+)?", re.I)


def looks_english(text):
    """A rough reading of a title for when the feed does not say: another alphabet, or mostly another language's small words, is a no."""
    if OTHER_SCRIPT.search(text):
        return False
    words = re.findall(r"[a-zà-ÿ']+", text.lower())
    other = sum(1 for w in words if w in OTHER_WORDS and w not in ENGLISH_WORDS)
    english = sum(1 for w in words if w in ENGLISH_WORDS)
    return other <= english and other < 3


def feed_language(feed):
    """The language code the feed states ('en', 'fr'…), '' if it states none, None if the feed could not be read."""
    for attempt in range(2):
        try:
            req = urllib.request.Request(feed, headers={"User-Agent": UA, "Range": "bytes=0-65535", "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read(65536)
                if r.headers.get("Content-Encoding", "").lower() == "gzip" or raw[:2] == b"\x1f\x8b":
                    try:
                        raw = gzip.GzipFile(fileobj=__import__("io").BytesIO(raw)).read(200000)
                    except (OSError, EOFError):
                        pass
            m = LANG_TAG.search(raw.decode("utf-8", "replace"))
            return m.group(1).lower() if m else ""
        except Exception:
            if attempt == 0:
                time.sleep(1.5)
    return None


def languages(work, info, threads=32):
    """{id: language code, '' or '?'} for every podcast in info, read from the feeds many at a time and saved as it goes."""
    langs = work.load("langs", {})
    todo = [pid for pid in info if pid not in langs]
    random.shuffle(todo)        # spreads the load across hosting companies
    say(f"   reading the language of {len(todo)} feeds")
    lock, n, started = threading.Lock(), [0], time.time()

    def one(pid):
        lang = feed_language(info[pid][0])
        with lock:
            langs[pid] = "?" if lang is None else lang
            n[0] += 1
            if n[0] % 2000 == 0:
                work.save("langs", langs)
                say(f"   languages {n[0]}/{len(todo)}  ({int(time.time() - started)}s)")

    with cf.ThreadPoolExecutor(threads) as ex:
        list(ex.map(one, todo))
    work.save("langs", langs)
    return langs


def is_english(pid, info, langs):
    title = info[pid][2] + " " + info[pid][3]
    lang = langs.get(pid, "?")
    if lang in ("", "?"):
        return looks_english(title)
    return lang == "en" and not OTHER_SCRIPT.search(info[pid][2])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--countries", default=",".join(COUNTRIES))
    ap.add_argument("--out", default=os.path.join(HERE, "..", "app", "src", "main", "assets", "catalogue.bin"))
    ap.add_argument("--info", default="", help="where to write the small note the app reads to see if a newer catalogue exists")
    ap.add_argument("--work", default=os.path.join(HERE, ".catalogue-work"))
    a = ap.parse_args()
    countries = [c.strip().lower() for c in a.countries.split(",") if c.strip()]
    work = Work(os.path.abspath(a.work))

    tree = work.load("tree") or genre_tree()
    work.save("tree", tree)
    say(f"{len(tree)} categories; reading charts for {', '.join(countries)}")
    charts = all_charts(work, countries, tree)

    wanted, names = {}, {}
    for cc in countries:
        for gid, entries in charts[cc].items():
            for pid, title, author in entries:
                wanted.setdefault(pid, cc)
                names.setdefault(pid, (title, author))
    say(f"{len(wanted)} different podcasts in the charts; fetching feed links")
    info = lookups(work, wanted)
    say("building the Conspiracy section")
    rows = conspiracy(work, info)
    say("finding the Independent Voices starter list")
    voice_ids = voices(work, info)
    langs = languages(work, info)

    keep = {pid for pid in info if is_english(pid, info, langs)}
    skipped = sorted((pid for pid in info if pid not in keep), key=int)
    say(f"{len(keep)} English-language podcasts kept, {len(skipped)} others left out")

    # most popular first: best place in any country's overall chart, then in any main category, then how many lists it is in
    mains = {""} | {g[0] for g in tree if not g[2]}
    best_top, best_main, count = {}, {}, {}
    for cc in countries:
        for gid, entries in charts[cc].items():
            for rank, (pid, _, _) in enumerate(entries):
                count[pid] = count.get(pid, 0) + 1
                if gid == "":
                    best_top[pid] = min(best_top.get(pid, 999), rank)
                if gid in mains:
                    best_main[pid] = min(best_main.get(pid, 999), rank)
    order = sorted(keep, key=lambda p: (best_top.get(p, 999), best_main.get(p, 999), -count.get(p, 0), int(p)))
    index = {pid: n for n, pid in enumerate(order)}
    pods = []
    for pid in order:
        feed, art, title, author = info[pid]
        t, au = names.get(pid, ("", ""))
        pods.append({"i": pid, "n": (title or t).strip(), "a": (author or au).strip(), "m": compact(art), "f": feed})

    genres = []
    for gid, name, parent in [["", "Top", ""]] + tree:
        by = {cc: [index[p] for p, _, _ in charts[cc].get(gid, []) if p in index] for cc in countries}
        by = {cc: v for cc, v in by.items() if v}
        if by:
            genres.append({"id": gid, "name": name, "parent": parent, "c": by})
    everything, seen = [], set()
    row_lists = [[index[p] for p in ids if p in index] for _, ids in rows]
    for n in range(max((len(r) for r in row_lists), default=0)):
        for r in row_lists:
            if n < len(r) and r[n] not in seen:
                seen.add(r[n])
                everything.append(r[n])
    if everything:
        genres.append({"id": "x-conspiracy", "name": "Conspiracy", "parent": "", "p": everything})
        for (name, _), lst in zip(rows, row_lists):
            if lst:
                genres.append({"id": "x-conspiracy-" + plain(name)[:12], "name": name, "parent": "x-conspiracy", "p": lst})
    v = [index[p] for p in voice_ids if p in index]
    if v:
        genres.append({"id": "x-voices", "name": "Independent Voices", "parent": "", "p": v})

    data = {"made": int(time.time() * 1000), "countries": countries, "genres": genres, "pods": pods, "skip": [int(p) for p in skipped]}
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    out = os.path.abspath(a.out)
    os.makedirs(os.path.dirname(out), exist_ok=True)
    with open(out, "wb") as f:
        with gzip.GzipFile(filename="", mode="wb", fileobj=f, compresslevel=9, mtime=0) as z:
            z.write(raw)
    packed = open(out, "rb").read()
    note = {"made": data["made"], "podcasts": len(pods), "lists": len(genres), "bytes": len(packed), "sha256": hashlib.sha256(packed).hexdigest()}
    info_path = os.path.abspath(a.info) if a.info else os.path.join(work.folder, "catalogue-info.json")
    with open(info_path, "w", encoding="utf-8") as f:
        json.dump(note, f)
    say(f"wrote {out}: {len(pods)} podcasts in {len(genres)} lists, {len(raw) // 1024} KB, {len(packed) // 1024} KB packed")
    print(json.dumps(note))


if __name__ == "__main__":
    main()
