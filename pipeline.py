# -*- coding: utf-8 -*-
"""Main-character memory cache + post-death biography pipeline.

watch/continue process only saves written after startup; scan catches up the current campaign only.
Each player death yields exactly one final biography (`bio_generated`). Saves reach the material as
rakaly JSON melts under output/<house>/data/, merged into player_<player_id>.json by
cache_lib.extract_snapshot.

Usage:
  python pipeline.py watch [sec]        # monitor new saves only; creates a new numbered folder
  python pipeline.py continue [sec]     # reuse the newest folder, catch up, then monitor
  python pipeline.py scan               # one catch-up pass over current-campaign saves
  python pipeline.py status             # print per-player cache status
  python pipeline.py bio [player_id]    # generate a biography by hand (living or final)
  python pipeline.py demo-death         # simulate the player death path
  python pipeline.py rebuild-cache      # rebuild caches from campaign-folder melts
  python pipeline.py index-melts        # pre-build the memory archive sidecar of every melt
  python pipeline.py compact [--gz]     # archive cold melts and sidecars (default xz, ~1.4GB)
  python pipeline.py prune [--yes]      # list (or with --yes delete) unpinned cold melts
  python pipeline.py epilogue [家族]     # 封档总评: choose a campaign folder, then write its epilogue
                                        #   (--folder 洪氏2 --force; the choice is a ↑/↓ menu)
"""
import gzip
import atexit
import hashlib
import json
import lzma
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import llm
import cache_lib as cl
import biography as bio
import market_prices as mprices

HERE = os.path.dirname(os.path.abspath(__file__))


def _ingest_market_prices(cfg, folder, melt, source=""):
    """Mirror one melt's market prices and routes into the folder's SQLite store. A missing or
    unreadable store must not cost the cache merge, so failures are only logged."""
    try:
        data_dir = os.path.join(cfg.get("output_dir", ""), folder, "data")
        mprices.ingest_melt(melt, data_dir, cfg=cfg, source=source)
    except Exception as e:  # noqa: BLE001
        llm.log(f"  市场价格入库失败 (缓存不受影响): {e}")


# --- Save reading ---------------------------------------------------------------

def read_save_envelope(path):
    """Read the plaintext SAV envelope header: (magic, meta_date, meta_player_name)."""
    with open(path, "rb") as fp:
        head = fp.read(65536)
    magic = head[:8].decode("utf-8", "replace")
    def grab(patt):
        m = re.search(patt, head)
        return m.group(1).decode("utf-8", "replace") if m else None
    date = grab(rb"meta_date=([0-9.]+)")
    player = grab(rb'meta_player_name="([^"]*)"')
    return magic, date, player


_LOW_PRIORITY_SUBPROCESS = False


def _lower_background_priority():
    """Lower this process to Windows BELOW_NORMAL priority so foreground game and browser stay
    responsive during background watch/continue polling. Safe no-op on non-Windows platforms."""
    if os.name != "nt":
        return False
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k32.SetPriorityClass.restype = ctypes.c_int
        below_normal = 0x00004000
        return bool(k32.SetPriorityClass(k32.GetCurrentProcess(), below_normal))
    except Exception:
        return False


def melt_save(cfg, save_path, out_path):
    """Melt a save to out_path with `rakaly json` and return out_path. stdout streams into
    the file, so the ~244 MiB JSON is never held in memory; stderr is captured for errors."""
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    rakaly = cfg.get("rakaly_path") or ""
    if not rakaly or not os.path.isfile(rakaly):
        raise RuntimeError(f"rakaly 不存在: {rakaly} (请在 config.json 配置 rakaly_path)")
    cflags = (getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
              if (_LOW_PRIORITY_SUBPROCESS and os.name == "nt") else 0)
    with open(out_path, "wb") as fp:
        proc = subprocess.run([rakaly, "json", save_path], stdout=fp,
                              stderr=subprocess.PIPE, timeout=900,
                              creationflags=cflags)
    if proc.returncode != 0:
        raise RuntimeError(f"rakaly 失败: {proc.stderr.decode('utf-8', 'replace')[:200]}")
    return out_path


def scan_saves(save_dir):
    """List the saves in save_dir as [{path, date, player, magic, mtime}], sorted by date."""
    out = []
    if not os.path.isdir(save_dir):
        return out
    for fn in os.listdir(save_dir):
        if not fn.lower().endswith(".ck3"):
            continue
        p = os.path.join(save_dir, fn)
        try:
            magic, date, player = read_save_envelope(p)
            mt = os.path.getmtime(p)
        except Exception:
            continue
        if not date:
            continue
        out.append({"path": p, "date": date, "player": player,
                    "magic": magic, "mtime": mt})
    out.sort(key=lambda x: cl.date_key(x["date"]))
    return out


def campaign_data_dir(cfg, folder):
    """Campaign folder data dir: output/<house>/data/."""
    return os.path.join(cfg.get("output_dir", ""), folder, "data")


def melt_file_in(cfg, folder, date, player_id=None):
    """Melt path for this date in a campaign folder: an existing `_p` file of this player wins,
    else the date file; an archived `.json.gz`/`.json.xz` variant is returned when it exists."""
    d = campaign_data_dir(cfg, folder)
    key = cl.date_filekey(date)
    if player_id is not None:
        p = cl.melt_file_exists(os.path.join(d, f"melt_{key}_p{player_id}.json"))
        if p:
            return p
    p = cl.melt_file_exists(os.path.join(d, f"melt_{key}.json"))
    if p:
        return p
    return os.path.join(d, f"melt_{key}.json")


def melt_player_id(path):
    """Player id owning a melt file (read from its contents); None if parsing fails."""
    try:
        return cl.find_player(cl.load_melt(path))
    except Exception:
        return None


def temp_melt_path(cfg, date):
    """Intermediate melt before the player/campaign folder is known: root data dir, per process."""
    return os.path.join(cfg.get("data_dir", ""),
                        f".tmp_melt_{cl.date_filekey(date)}_{os.getpid()}.json")


def _melt_save_into(cfg, folder, date, player_id, save_path):
    """Melt a save into the campaign folder and return the lasting path; when the
    date file already belongs to another player the `_p` suffixed name is used."""
    d = campaign_data_dir(cfg, folder)
    os.makedirs(d, exist_ok=True)
    key = cl.date_filekey(date)
    target = os.path.join(d, f"melt_{key}.json")
    if os.path.isfile(target) and player_id is not None:
        other = melt_player_id(target)
        if other is not None and other != player_id:
            target = os.path.join(d, f"melt_{key}_p{player_id}.json")
    melt_save(cfg, save_path, target)
    return target


def _move_melt_into(cfg, folder, date, player_id, tmp_path):
    """Move a temp melt into the campaign folder and return its lasting path; the `_p` suffix is
    used when the date file belongs to another player, and an existing same-date melt is reused."""
    d = campaign_data_dir(cfg, folder)
    os.makedirs(d, exist_ok=True)
    key = cl.date_filekey(date)
    target = os.path.join(d, f"melt_{key}.json")
    if os.path.isfile(target):
        other = melt_player_id(target)
        if other is not None and other != player_id:
            target = os.path.join(d, f"melt_{key}_p{player_id}.json")
    if os.path.isfile(target):
        try:
            os.remove(tmp_path)
        except OSError:
            pass
    else:
        cl.melt_memo_move(tmp_path, target)  # keep the melt memo on the final path
        os.replace(tmp_path, target)
    return target


def melt_path_for_cache(cfg, cache, date):
    """Melt path inside the cache's campaign folder ('' when the cache has no folder). The caller
    checks existence; an archived `.json.gz`/`.json.xz` variant is returned when it exists."""
    folder = cache.get("output_folder")
    if folder:
        return melt_file_in(cfg, folder, date, cache.get("player_id"))
    return ""


def _load_melt_of_cache(cache, path, label=""):
    """Load a melt for this cache, discarding one that is unreadable or belongs to another campaign;
    None in both cases. A campaign check is required because player ids are reused across runs."""
    try:
        melt = cl.load_melt(path)
    except Exception as e:
        llm.log(f"  熔件读取失败 ({path}): {e}")
        return None
    cpt = cache.get("playthrough_id")
    mpt = melt.get("playthrough_id")
    if cpt and mpt and str(cpt) != str(mpt):
        llm.log(f"  [跳过] {label or os.path.basename(path)} 属其它战役 "
                f"({mpt}), 本缓存战役为 {cpt}")
        return None
    return melt


def decade_era_melt(cfg, cache, as_of):
    """Melt file of the day a past decade ends: the newest merged save at or before the cutoff.

    A decade biography generated while its decade ended read the melt then on disk, which was the
    newest save of that day. Regenerating it later has to read that same file, or the render
    carries the later world into the decade: a regnal name taken afterwards, a college of cardinals
    counted years later, offices and a dominion the subject had not acquired yet. Candidates are
    the campaign's own merged save dates (`cache["sources"]`) at or before the cutoff, newest
    first, then the cutoff's own melt file. Returns (path, date), or ("", "") when neither exists.
    """
    if not as_of:
        return "", ""
    dk = cl.date_key(str(as_of))
    srcs = [d for d in (cache.get("sources") or [])
            if d and cl.date_key(str(d)) <= dk]
    for d in sorted(srcs, key=cl.date_key, reverse=True):
        p = melt_path_for_cache(cfg, cache, d)
        if p and os.path.isfile(p):
            return p, str(d)
    p = melt_path_for_cache(cfg, cache, as_of)
    if p and os.path.isfile(p):
        return p, str(as_of)
    return "", ""


def load_latest_melt(cfg, cache):
    """Melt dict of the cache's last save, or None. When the last-date melt is gone, falls back to
    the newest surviving source melt so biographies can still be produced; a melt of another
    campaign is discarded."""
    last = cache.get("last_date")
    if not last:
        return None

    p = melt_path_for_cache(cfg, cache, last)
    if os.path.isfile(p):
        melt = _load_melt_of_cache(cache, p, last)
        if melt is not None:
            return melt
    for d in sorted(cache.get("sources") or [], key=cl.date_key, reverse=True):
        p2 = melt_path_for_cache(cfg, cache, d)
        if os.path.isfile(p2):
            melt = _load_melt_of_cache(cache, p2, d)
            if melt is None:
                continue
            llm.log(f"  [回退] {last} 熔件缺失, 用最近现存熔件 {d} 生成")
            return melt
    return None


# --- Cache management (caches live in output/<house>/data/) ---------------------

def _session_folder_seq(folder):
    """Session folder sequence: 'name' -> ('name', 0), 'name2' -> ('name', 2)."""
    m = re.match(r"^(.*?)(\d+)$", str(folder or ""))
    return (m.group(1), int(m.group(2))) if m else (str(folder or ""), 0)


def _cache_pick_key(path, cache):
    """Priority key among several session caches of one player (larger wins): this watch run's
    folder > higher session folder sequence > newer last_date > newer mtime. A restarted old save
    has an earlier last_date, so the folder sequence is the stable "newest session" test."""
    try:
        mt = os.path.getmtime(path)
    except OSError:
        mt = 0.0
    dkey = cl.date_key(cache.get("last_date") or "0.0.0")
    folder = cache.get("output_folder") or ""
    if (_WATCH_SESSION["active"] and _WATCH_SESSION["folder"]
            and folder == _WATCH_SESSION["folder"]):
        return (2, 0, dkey, mt)
    _base, seq = _session_folder_seq(folder)
    return (1, seq, dkey, mt)


def find_cache_path(cfg, player_id, playthrough_id=None):
    """Existing cache path of a player in the output tree; None when absent. playthrough_id
    filters by campaign because player ids are reused across campaigns; several sessions of one
    player and campaign resolve to the newest session."""
    base = cfg.get("output_dir", "")
    best = None
    if os.path.isdir(base):
        for dp, _dn, fns in os.walk(base):
            p = os.path.join(dp, f"player_{player_id}.json")
            if os.path.isfile(p):
                cache = cache_meta_of(p) or cl.load_cache(p, include_history=False)
                # An empty cache (a corrupt file renamed aside by load_cache) must not route
                # new saves into the old session folder.
                if not cache.get("player_id"):
                    continue
                if playthrough_id is not None \
                        and cache.get("playthrough_id") != playthrough_id:
                    continue  # a cache of the same id from another campaign is excluded
                if best is None or _cache_pick_key(p, cache) > _cache_pick_key(best[0], best[1]):
                    best = (p, cache)
    if best:
        return best[0]
    return None


_CACHE_INDEX_NAME = "_caches_index.json"
# Bumped whenever `cache_meta_fields` gains or renames a field: an index of another version is
# ignored and rebuilt, since a stale shape would silently miss the new fields.
_CACHE_INDEX_VERSION = 1
_CACHE_INDEX_LOCK = threading.Lock()


def cache_meta_fields(cache):
    """The small metadata record of one player cache (v117 丙-2).

    Deciding about a cache — which folder it is bound to, whether its subject's tenure ended, which
    campaign it belongs to — needs only these fields, so the merge loop can read them from the index
    instead of parsing the whole 267 MB file."""
    pid = cache.get("player_id")
    rec = (cache.get("characters") or {}).get(str(pid)) or {}
    srcs = cache.get("sources") or []
    return {
        "player_id": pid,
        "playthrough_id": cache.get("playthrough_id"),
        "output_folder": cache.get("output_folder"),
        "last_date": cache.get("last_date"),
        "player_name": cache.get("player_name"),
        "has_player_death": cache.get("player_death") is not None,
        "has_reign_end": cache.get("reign_end") is not None,
        "bio_generated": bool(cache.get("bio_generated")),
        "bio_decades": list(cache.get("bio_decades") or []),
        "bio_pname": _bio_pname(cache),
        "birth": rec.get("birth") or cache.get("birth"),
        # the two end-of-tenure records travel whole: the queue tests read their date and the
        # successor's name, and both are a few short fields
        "player_death": cache.get("player_death"),
        "reign_end": cache.get("reign_end"),
        "sources": list(srcs),
        "first_source": srcs[0] if srcs else None,
        "n_sources": len(srcs),
        "n_characters": len(cache.get("characters") or {}),
    }


def cache_index_path(dirpath):
    """Path of the metadata index of one campaign data directory."""
    return os.path.join(dirpath, _CACHE_INDEX_NAME)


def load_caches_index(dirpath):
    """{filename: {"size", "mtime", "meta"}} of one data directory.

    {} when the file is absent, unreadable or of another schema version, which makes the caller
    rebuild it from full parses."""
    try:
        with open(cache_index_path(dirpath), encoding="utf-8") as fp:
            d = json.load(fp)
    except Exception:
        return {}
    if not isinstance(d, dict) or d.get("version") != _CACHE_INDEX_VERSION:
        return {}
    files = d.get("files")
    return files if isinstance(files, dict) else {}


def save_caches_index(dirpath, index):
    """Persist the index atomically; a failure only costs a full parse on the next read."""
    path = cache_index_path(dirpath)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump({"version": _CACHE_INDEX_VERSION, "files": index},
                      fp, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except Exception as e:
        llm.log(f"  [索引] 写入失败 {os.path.basename(path)}: {e}", detail=True)


def _cache_file_stamp(path):
    """(size, mtime) validation stamp of a cache file, or None when it cannot be read."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return {"size": st.st_size, "mtime": int(st.st_mtime)}


def update_cache_index(path, cache):
    """Refresh one index entry after its cache was written, so the next read validates.

    Without this the rewritten file would look stale and be parsed in full again."""
    dirpath = os.path.dirname(path)
    stamp = _cache_file_stamp(path)
    if stamp is None:
        return
    entry = dict(stamp)
    entry["meta"] = cache_meta_fields(cache)
    with _CACHE_INDEX_LOCK:
        index = load_caches_index(dirpath)
        index[os.path.basename(path)] = entry
        save_caches_index(dirpath, index)


# Background cache writes (v117 丙-3a): writing a 267 MB cache costs ~20 s on the merge path
# (`save_cache`), while the next save's melt — rakaly unpack plus parse — is minutes away, so the
# write moves to a thread. Correctness rests on one rule: every read-modify-write of a cache file
# flushes the pending write of that path first, so no version can be lost. `cl.save_cache` already
# writes through a per-path mutex and a unique temp name, and a process killed inside the window
# only loses the newest cache version, which the next catch-up re-merges from the melt on disk.
_SAVE_THREADS = {}          # absolute path -> (thread, [exception])
_SAVE_PENDING_LOCK = threading.Lock()


def flush_saves(path=None):
    """Wait for pending background cache writes (all of them, or one path) and re-raise their errors."""
    want = os.path.abspath(path) if path else None
    while True:
        with _SAVE_PENDING_LOCK:
            items = [(p, v) for p, v in _SAVE_THREADS.items()
                     if want is None or p == want]
        if not items:
            return
        for p, (t, errs) in items:
            t.join()
            with _SAVE_PENDING_LOCK:
                _SAVE_THREADS.pop(p, None)
            if errs:
                raise errs[0]


def save_cache_async(path, cache):
    """Write a cache in a background thread; the next flush of this path reports its errors."""
    path = os.path.abspath(path)
    flush_saves(path)
    errs = []
    t = threading.Thread(target=_write_cache, args=(path, cache, errs),
                         daemon=True, name="cache-write")
    with _SAVE_PENDING_LOCK:
        _SAVE_THREADS[path] = (t, errs)
    t.start()
    return path


def _write_cache(path, cache, errs):
    """Body of a cache write: persist the file, then its index entry (size+mtime are read after)."""
    try:
        cl.save_cache(cache, path)
        update_cache_index(path, cache)
    except Exception as e:
        errs.append(e)


def save_cache_now(path, cache):
    """Write a cache on the calling thread, after any pending write of the same file."""
    path = os.path.abspath(path)
    flush_saves(path)
    cl.save_cache(cache, path)
    update_cache_index(path, cache)
    return path


def update_cache_now(path, mutate, *, history_needed=False):
    """Read-modify-write a cache on the calling thread, after any pending write of this file.

    `mutate(cache)` receives the newest on-disk cache and returns its result; None means it
    changed nothing, so the file and its index entry are left alone. Every internal caller only
    touches top-level flags or basic name fields (`bio_generated`, `bio_decades`, `player_death`,
    `reign_end`, `output_folder`), so `history_needed` defaults to False and skips `history.db`."""
    path = os.path.abspath(path)
    flush_saves(path)
    cache, result = cl.update_cache(path, mutate, history_needed=history_needed)
    if result is not None:
        update_cache_index(path, cache)
    return result


atexit.register(flush_saves)   # a clean exit never drops a cache write in flight


def all_caches(cfg, meta_only=False, playthrough_id=None):
    """All player caches as {(player_id, playthrough_id): (path, cache or metadata)}. The tuple key
    keeps caches of one id in different campaigns apart (ids are reused across campaigns), while
    several session folders of one campaign collapse to the newest session.

    Every data directory carries a metadata index (v117 丙-2). When a file's size+mtime still match
    its entry, the 267 MB cache is not parsed at all and `meta_only=True` returns that small record
    (see `cache_meta_fields`); `playthrough_id` then restricts the result to one campaign, so other
    campaigns are never loaded. A missing, stale or unreadable entry is rebuilt from one full parse,
    which also refreshes the index: it is derived data that heals itself and may be deleted freely."""
    out = {}
    for root in (cfg.get("output_dir", ""),):
        if not root or not os.path.isdir(root):
            continue
        for dp, _dn, fns in os.walk(root):
            index = load_caches_index(dp)
            dirty = False
            for fn in fns:
                m = re.match(r"player_(\d+)\.json$", fn)
                if not m:
                    continue
                pid = int(m.group(1))
                path = os.path.join(dp, fn)
                stamp = _cache_file_stamp(path)
                if stamp is None:
                    continue
                ent = index.get(fn)
                meta = None
                if isinstance(ent, dict) and ent.get("size") == stamp["size"] \
                        and ent.get("mtime") == stamp["mtime"]:
                    meta = ent.get("meta") or None
                cache = None
                if meta is None:
                    cache = cl.load_cache(path, include_history=not meta_only)
                    if not cache.get("player_id"):
                        continue  # a corrupt cache (renamed by load_cache) joins no campaign
                    meta = cache_meta_fields(cache)
                    index[fn] = dict(stamp, meta=meta)
                    dirty = True
                if playthrough_id is not None \
                        and str(meta.get("playthrough_id")) != str(playthrough_id):
                    continue
                key = (meta.get("player_id") or pid, meta.get("playthrough_id"))
                prev = out.get(key)
                if prev is None or _cache_pick_key(path, meta) > \
                        _cache_pick_key(prev[0], prev[1]):
                    out[key] = (path, meta if meta_only else
                                (cache if cache is not None else cl.load_cache(path)))
            if dirty:
                save_caches_index(dp, index)
    return out


def folder_display(name):
    """Folder display name: a single-character CJK name gets the clan suffix, other names stay as is."""
    if len(name) == 1 and "\u4e00" <= name <= "\u9fff":
        return name + "氏"
    return name


def session_folder_name(cache):
    """Name basis for a session folder: house name (clan convention), then dynasty name, then
    character name. It deliberately takes the first house-history entry (the name at save start)
    and ignores a later rename, which would open a second folder on the next watch round."""
    pid = cache.get("player_id")
    rec = (cache.get("characters") or {}).get(str(pid)) or {}
    hist = [h for h in (rec.get("house_history") or []) if h.get("from")]
    name = ""
    if hist:
        name = hist[0].get("dynasty_name") or hist[0].get("house_name") or ""
    name = name or cache.get("dynasty_name") or cache.get("house_name") or ""
    if not name:
        pn = cache.get("player_name") or f"玩家{cache.get('player_id')}"
        name = pn
    return sanitize_folder_name(folder_display(name))


def sanitize_folder_name(name):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", str(name)).strip().strip(".") or "未知家族"


def determine_folder(name, output_dir):
    """Suffix a counter to a clashing folder name: base, base2, base3... The counter is the highest
    existing number plus one, since a lower number would break the "higher number = newer session"
    rule that find_latest_session_folder and _cache_pick_key rely on. An unnumbered base counts as 1."""
    base = sanitize_folder_name(name)
    max_seq = 0
    if os.path.isdir(output_dir):
        if os.path.isdir(os.path.join(output_dir, base)):
            max_seq = 1  # an unnumbered base folder counts as 1
        for fn in os.listdir(output_dir):
            m = re.match(re.escape(base) + r"(\d+)$", fn)
            if m:
                max_seq = max(max_seq, int(m.group(1)))
    return f"{base}{max_seq + 1}" if max_seq else base


def find_latest_session_folder(name, output_dir):
    """Newest numbered session folder existing for this family (base -> base2), or None."""
    base = sanitize_folder_name(name)
    found = []
    i = 1
    while True:
        cand = base if i == 1 else f"{base}{i}"
        if os.path.isdir(os.path.join(output_dir, cand)):
            found.append(cand)
            i += 1
            continue
        if i > 1:
            break
        i += 1
    return found[-1] if found else None


# Watch-run session folder: one watch run is one new save period, so the first new save opens a
# freshly numbered folder, the same player keeps it, and a new player opens another one.
_WATCH_SESSION = {"active": False, "folder": None, "player_key": None}


def resolve_output_folder(cfg, cache, continue_mode=False):
    """Session folder this cache should use (pure function). continue reuses the bound folder, the
    same playthrough's folder or the newest one and creates a folder only when none exists; watch
    always creates a newly numbered folder, since a run or a new player is a new save period."""
    out = cfg.get("output_dir", "")
    if continue_mode:
        cur = cache.get("output_folder")
        if cur and os.path.isdir(os.path.join(out, cur)):
            return cur
        pt = cache.get("playthrough_id")
        if pt:
            for _key, (_path, other) in all_caches(cfg, meta_only=True).items():
                if other.get("playthrough_id") == pt and other.get("output_folder") \
                        and os.path.isdir(os.path.join(out, other["output_folder"])):
                    return other["output_folder"]
        name = session_folder_name(cache)
        latest = find_latest_session_folder(name, out)
        if latest:
            return latest
        return determine_folder(name, out)
    # watch mode: the same player keeps this run's folder. A player change (succession or a new
    # game) reuses the folder of an existing cache of the same playthrough_id, else creates one.
    name = session_folder_name(cache)
    key = cache.get("player_id")
    if _WATCH_SESSION["active"]:
        if _WATCH_SESSION["folder"] is not None and _WATCH_SESSION["player_key"] == key:
            return _WATCH_SESSION["folder"]
        if key != _WATCH_SESSION["player_key"] and _WATCH_SESSION["player_key"] is not None:
            pt = cache.get("playthrough_id")
            if pt:
                for _key, (_path, other) in all_caches(cfg, meta_only=True).items():
                    if other.get("playthrough_id") == pt and other.get("output_folder") \
                            and os.path.isdir(os.path.join(out, other["output_folder"])):
                        _WATCH_SESSION["folder"] = other["output_folder"]
                        _WATCH_SESSION["player_key"] = key
                        llm.log(f"  续用同战役文件夹: [{other['output_folder']}] (父死子继)")
                        return other["output_folder"]
        folder = determine_folder(name, out)
        _WATCH_SESSION["folder"] = folder
        _WATCH_SESSION["player_key"] = key
        llm.log(f"  新会话文件夹: [{folder}] (本次 watch 运行新建)")
        return folder
    # Outside a watch run (standalone bio/rebuild): reuse the binding or the folder
    # of the same campaign, else create one.
    cur = cache.get("output_folder")
    if cur and os.path.isdir(os.path.join(out, cur)):
        return cur
    pt = cache.get("playthrough_id")
    if pt:
        for _key, (_path, other) in all_caches(cfg, meta_only=True).items():
            if other.get("playthrough_id") == pt and other.get("output_folder") \
                    and os.path.isdir(os.path.join(out, other["output_folder"])):
                return other["output_folder"]
    return determine_folder(name, out)


def ensure_output_folder(cfg, cache, continue_mode=False):
    """Resolve the session folder, bind it into cache["output_folder"] and return the name."""
    folder = resolve_output_folder(cfg, cache, continue_mode)
    cache["output_folder"] = folder
    return folder


def session_data_path(cfg, cache, folder=None):
    """Cache file path: output/<house>/data/player_<id>.json."""
    folder = folder or resolve_output_folder(cfg, cache, True)
    return os.path.join(cfg.get("output_dir", ""), folder, "data",
                        f"player_{cache.get('player_id')}.json")


def cache_meta_of(path):
    """Metadata record of one cache file, read from the index when its size+mtime still match.

    None means the caller has to parse the file itself (a missing or stale entry)."""
    stamp = _cache_file_stamp(path)
    if stamp is None:
        return None
    ent = load_caches_index(os.path.dirname(path)).get(os.path.basename(path))
    if not isinstance(ent, dict) or ent.get("size") != stamp["size"] \
            or ent.get("mtime") != stamp["mtime"]:
        return None
    return ent.get("meta") or None


def save_session_cache(cfg, cache, continue_mode=False):
    """Write the cache into its session folder and persist the folder binding. bio_decades and
    bio_generated are merged from disk first, so flags set by the background biography thread
    between this read and write are not lost and a decade cannot run twice. Those flags come from the
    metadata index, which the biography thread refreshes when it writes them, so merging no longer
    re-parses the 267 MB file (v117 丙-3a).

    The write itself runs in the background (see `save_cache_async`): it costs ~20 s and nothing reads
    the file until the next save is merged."""
    folder = ensure_output_folder(cfg, cache, continue_mode)
    path = session_data_path(cfg, cache, folder)
    try:
        flush_saves(path)
    except Exception as e:
        llm.log(f"  [缓存] 上一次后台写盘失败: {e}")
    try:
        disk = cache_meta_of(path) or cl.load_cache(path)
        bd = set(disk.get("bio_decades") or []) | set(cache.get("bio_decades") or [])
        cache["bio_decades"] = sorted(bd)
        if disk.get("bio_generated"):
            cache["bio_generated"] = True
    except Exception:
        pass
    save_cache_async(path, cache)
    return path


def _cache_mtime(path):
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def _date_scalar(s):
    """Sort scalar of a 'y.m.d' date (year*372 + month*31 + day) for timeline gaps."""
    y, m, d = cl.date_key(s)
    return y * 372 + m * 31 + d


def active_cache(cfg):
    """(player_id, cache) of the campaign the newest save (by mtime) belongs to, matched by the
    envelope character name, then the save date among a cache's sources (closest timeline wins, since
    the largest last_date would drift to an old campaign), one melt for playthrough_id, then date.

    Selection reads only lightweight `_caches_index.json` metadata (`meta_only=True`) and loads the
    single winning cache from disk so historical campaigns are never hydrated into RAM."""
    caches = all_caches(cfg, meta_only=True)  # {(pid, playthrough_id): (path, meta)}
    if not caches:
        return None, None

    def best(keys):
        return max(keys, key=lambda k: cl.date_key(caches[k][1].get("last_date") or ""))

    def campaign_pick(keys, newest_date):
        """Pick the current campaign among candidate caches: entries without a last_date rank
        last, then last_date >= the newest save, then the smallest gap, then the newer mtime."""
        ad = _date_scalar(newest_date or "")
        def key(k):
            path, c = caches[k]
            mt = _cache_mtime(path)
            ld = c.get("last_date")
            if not ld:
                return (-2, 0, mt)  # empty or broken cache ranks last
            v = _date_scalar(ld)
            behind = 1 if v < ad else 0  # behind the newest save -> lower priority
            return (-behind, -abs(ad - v), mt)
        return max(keys, key=key)

    try:
        saves = scan_saves(cfg.get("save_dir", ""))
    except Exception:
        saves = []
    if saves:
        newest = max(saves, key=lambda s: s["mtime"])
        hit = []
        # a) envelope character name -> cache (same normalization as the _catchup prefilter)
        nm = player_char_name(newest["player"])
        if nm:
            hit = [k for k, (_pp, c) in caches.items()
                   if player_char_name(c.get("player_name")) == nm]
        if not hit:
            # b) the save's date is already among a cache's sources; ties by timeline closeness
            hit = [k for k, (_pp, c) in caches.items()
                   if newest["date"] in (c.get("sources") or [])]
        if not hit:
            # c) melt the newest save once and match caches by playthrough_id (new player)
            try:
                tmp = temp_melt_path(cfg, newest["date"])
                melt_save(cfg, newest["path"], tmp)
                pt = cl.load_melt(tmp, use_memo=False).get("playthrough_id")
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                if pt:
                    hit = [k for k, (_pp, c) in caches.items()
                           if c.get("playthrough_id") == pt]
            except Exception:
                hit = []
        if hit:
            key = campaign_pick(hit, newest["date"])
            pt = caches[key][1].get("playthrough_id")
            if pt:  # within the campaign take the newest cache (the new ruler after succession)
                key = best([k for k, (_pp, c) in caches.items()
                            if c.get("playthrough_id") == pt])
            win_path, _meta = caches[key]
            return key[0], cl.load_cache(win_path)
    # d) nothing matched: fall back to the cache with the newest last_date
    key = best(list(caches))
    win_path, _meta = caches[key]
    return key[0], cl.load_cache(win_path)


def same_campaign(cache, melt, player_id):
    """Whether a save belongs to the campaign recorded by the cache: by playthrough_id
    when both sides have one, otherwise by player id."""
    pt = melt.get("playthrough_id")
    cpt = cache.get("playthrough_id")
    if cpt and pt:
        return cpt == pt
    if not cpt and not pt:
        return cache.get("player_id") == player_id
    # Only one side carries a playthrough id: the campaign cannot be confirmed, so differ
    return False


def player_char_name(name):
    """Character name after the last comma of an envelope name (a title may precede it)."""
    if not name:
        return ""
    return str(name).rsplit("，", 1)[-1].rsplit(",", 1)[-1].strip()


def _pending_catchup_saves(cfg, cache):
    """Saves of the current campaign still to catch up on (envelope-prefiltered, not yet melted)."""
    pid = cache.get("player_id")
    my_name = player_char_name(cache.get("player_name"))
    save_dir = cfg.get("save_dir", "")
    cache_path = find_cache_path(cfg, pid, cache.get("playthrough_id"))
    cache_mtime = os.path.getmtime(cache_path) if cache_path else 0.0
    last_dk = cl.date_key(cache.get("last_date") or "0.0.0")
    sources = set(cache.get("sources") or [])
    out = []
    for s in scan_saves(save_dir):
        if s["date"] in sources:
            continue
        if cl.date_key(s["date"]) <= last_dk:
            continue
        if cache_mtime and s["mtime"] <= cache_mtime:
            continue
        if my_name and player_char_name(s["player"]) != my_name:
            llm.log(f"  [跳过] {s['date']} {s['player']} 非本战役人物, 不读")
            continue
        out.append(s)
    return out


def _catchup(cfg, cache, continue_mode=False):
    """Catch up on the current campaign's new saves and return how many were merged. Only saves whose
    envelope character name equals the cached player name are melted, and a new save must be dated
    after the cache's last_date and written after the cache file, so earlier runs are not rescanned.
    The total is counted up front and each save logs its index and a rough ETA."""
    pid = cache.get("player_id")
    pending = _pending_catchup_saves(cfg, cache)
    total = len(pending)
    if total:
        llm.log(f"补录开始: 待处理 {total} 档")
    processed = 0
    t0 = time.time()
    for i, s in enumerate(pending, 1):
        eta = ""
        if processed:
            elapsed = time.time() - t0
            remain = elapsed / processed * (total - i + 1)
            eta = f", 约剩 {remain / 60:.0f} 分钟" if remain >= 60 else f", 约剩 {remain:.0f} 秒"
        # melt into the campaign folder output/<house>/data/, shared by successive players
        folder = resolve_output_folder(cfg, cache, continue_mode)
        mp = melt_file_in(cfg, folder, s["date"], pid)
        if os.path.isfile(mp) and melt_player_id(mp) not in (None, pid):
            mp = None  # the date file belongs to another campaign, so melt again
        if not mp or not os.path.isfile(mp):
            llm.log(f"  补录 {i}/{total} 熔化 {os.path.basename(s['path'])} "
                    f"({s['magic']}){eta} ...")
            try:
                mp = _melt_save_into(cfg, folder, s["date"], pid, s["path"])
            except Exception as e:
                llm.log(f"  熔化失败: {e}")
                continue
        else:
            llm.log(f"  补录 {i}/{total} 读取 {s['date']}{eta} ...")
        try:
            melt = cl.load_melt(mp)
        except Exception as e:
            llm.log(f"  [跳过] {s['date']} 读取熔件失败: {e}")
            continue
        try:
            player_id = cl.find_player(melt)
            if player_id is None:
                continue
            if not same_campaign(cache, melt, player_id):
                llm.log(f"  [跳过] {s['date']} 属其它战役 (playthrough="
                        f"{melt.get('playthrough_id')}), 不记录")
                continue
            if player_id != pid:
                llm.log(f"  [继位] {s['date']}: 同战役玩家变为 {player_id}, 新建缓存")
                cache = cl.load_cache(
                    find_cache_path(cfg, player_id, melt.get("playthrough_id")) or "",
                    fresh=True)
                pid = player_id
            _record_session_melt(folder, mp)
            _prebuild_melt_index(mp, melt, cfg=cfg, folder=folder)   # later backfills read the sidecar directly
            new_deaths = []
            if cl.extract_snapshot(cache, melt, s["date"], _new_deaths=new_deaths):
                _ingest_market_prices(cfg, folder, melt, "catchup")
                _recover_dead_memories(cfg, cache, new_deaths)
                save_session_cache(cfg, cache, continue_mode)
                processed += 1
                llm.log(f"  补录 {i}/{total} 并入 {s['date']}: "
                        f"相关人物 {len(cache['characters'])}")
                _cross_check_lineage(cfg, melt, player_id)
                _freeze_ready_bios(cfg, folder, cache, live_melt=melt)
                if not cfg.get("keep_cold_melts", False):
                    _prune_cold_melts(cfg, folder, only_paths=_session_melts_of(folder))
        except Exception as e:
            llm.log(f"  [跳过] {s['date']} 处理失败: {e}")
            continue
    return processed


# --- Biography generation and output -------------------------------------------

def _bio_pname(cache):
    """Identifier of the subject in biography file names: display name plus birth year, e.g.
    "<name>(844)", the year separating same-name kin so decade file names cannot collide. It is pinned
    into cache["bio_pname"] on first use, because name_full changes with a house founding or rename
    and a following file name would no longer match the earlier decades and regenerate them."""
    pinned = cache.get("bio_pname")
    if pinned:
        return pinned
    pid = cache.get("player_id")
    rec = (cache.get("characters") or {}).get(str(pid)) or {}
    pname = rec.get("name_full") or rec.get("name_zh") or f"玩家{pid}"
    birth = rec.get("birth") or ""
    by = str(birth).split(".")[0] if birth else ""
    name = f"{pname}({by})" if by and by.isdigit() else pname
    cache["bio_pname"] = name
    return name


def _decade_file_pattern(cache, decade):
    """Regex of this subject's decade-th decade file, anchored on the birth year instead of the
    display name.

    A subject's name changes over his life (a pope takes a regnal name), and each decade file is
    named by the name of its own day, so a name-keyed pattern misses the file the regeneration
    path itself wrote and would write a second one. The birth year keeps same-name kin (and the
    two eras of one name) apart inside a family folder.
    """
    pid = cache.get("player_id")
    rec = (cache.get("characters") or {}).get(str(pid)) or {}
    by = str(rec.get("birth") or "").split(".")[0]
    if by.isdigit():
        return re.compile(rf".*\({by}\)_传记_第{decade}个十年_.*\.md$")
    # no birth year on file: fall back to the pinned display name
    return re.compile(re.escape(_bio_pname(cache)) + rf"_传记_第{decade}个十年_.*\.md$")


def _reign_end(cache):
    """The subject's end-of-reign record, in which abdication (reign_end) outranks death
    (player_death): the final biography's file name and cutoff date stay pinned to the abdication
    date, so a death found later neither renames the file nor writes a second biography."""
    re_ = cache.get("reign_end") or {}
    if re_.get("date"):
        return re_
    return {}


def output_paths(cfg, cache, continue_mode=False, decade=None, cutoff=None):
    """(folder, output file name) of a biography: the session folder plus the file name. A non-empty
    decade names the decade biography on its own, so it cannot clash with a living biography of the
    same date and be skipped; end of reign is reign_end (abdication) first, then player_death.

    `cutoff` is the decade's true data cutoff. A decade renders through `cl.era_view`, whose
    `last_date` is the era melt's own date (1131.1.1), so reading the cutoff from that view would
    cap it down and name the file after the melt instead of the decade end (1131.12.31)."""
    folder = resolve_output_folder(cfg, cache, continue_mode)
    pname = _bio_pname(cache)
    re_end = _reign_end(cache)
    death = cache.get("player_death")
    end_date = re_end.get("date") or (death or {}).get("date")
    if end_date:
        kind = "终传"                     # abdication keeps the same file kind
        dkey = cl.date_filekey(end_date)
    else:
        kind = "传记"
        dkey = cl.date_filekey(cache.get("last_date") or "")
    if decade:
        # A decade biography is dated by its data cutoff (the decade end), not by last_date.
        dkey = cl.date_filekey(cutoff or _decade_cutoff(cache, decade)
                               or cache.get("last_date") or "")
        fname = f"{pname}_传记_第{decade}个十年_{dkey}.md"
    else:
        fname = f"{pname}_{kind}_{dkey}.md"
    return folder, fname


def _decade_cutoff(cache, decade):
    """Data cutoff of the decade-th decade: start year + decade*10 - 1, December 31st, capped at
    last_date. The first decade covers the full ten years from the campaign start (1122.1.1 –
    1131.12.31); January 1st of the next year belongs to the next decade."""
    srcs = cache.get("sources") or []
    last = cache.get("last_date")
    if not srcs:
        return last
    try:
        sy = int(str(srcs[0]).split(".")[0])
        end = f"{sy + decade * 10 - 1}.12.31"
    except Exception:
        return last
    if last and cl.date_key(last) < cl.date_key(end):
        return last
    return end


def _bio_as_of(cache, decade=None):
    """Data cutoff of a biography: the decade end for a decade biography, otherwise the end of reign
    or the last save date. None means no truncation; reign_end outranks player_death."""
    if not decade:
        re_end = _reign_end(cache)
        death = cache.get("player_death") or {}
        return re_end.get("date") or death.get("date") or cache.get("last_date")
    return _decade_cutoff(cache, decade)


def tail_melt_candidate(cfg, cache, after=None):
    """Path of the earliest melt strictly after `after` (default: cache["last_date"]), or None.

    For a final biography the end of reign falls between two yearly autosaves, so the melt after
    last_date is the only one recording the end-of-reign state (death date, cause, place, flags).
    A decade read uses its cutoff as `after`: the cutoff melt itself is a yearly save, and state
    acquired between that save and the cutoff exists only in the next melt. _backfill_tail_deaths
    and tools/tests/snap.py share it, so snapshots and runs agree."""
    folder = cache.get("output_folder") or ""
    d = os.path.join(cfg.get("output_dir", ""), folder, "data")
    pat = re.compile(r"^melt_(\d+_\d{2}_\d{2})\.json(?:\.gz|\.xz)?$")
    cands = []
    if os.path.isdir(d):
        for fn in os.listdir(d):
            m = pat.match(fn)
            if m:
                date = ".".join(str(int(x)) for x in m.group(1).split("_"))
                cands.append((cl.date_key(date), os.path.join(d, fn)))
    last = cl.date_key(after or cache.get("last_date") or "0.0.0")
    cands = sorted((k, p) for k, p in cands if k > last)
    return cands[0][1] if cands else None


def tail_state_applies(cache):
    """Whether this biography needs the end state from the melt after the end date: an end date
    exists (abdication first, then death) and is later than cache["last_date"]."""
    if not cache:
        return False
    end = ((cache.get("reign_end") or {}).get("date")
           or (cache.get("player_death") or {}).get("date") or "")
    if not end:
        return False
    return cl.date_key(end) > cl.date_key(cache.get("last_date") or "0.0.0")


def _backfill_tail_deaths(cfg, cache, preloaded_melt=None):
    """Backfill the death records of characters who died in the final year, because they appear only in
    the save after their death once the subject dies after the last snapshot merge (January 1st). The
    earliest melt after cache["last_date"] supplies them for characters already on file with an empty
    death and a matching name; a victim of the subject who was never merged at all (`player_death.kills`)
    gets a record created for him (v118). Returns (number backfilled, that melt or None), the melt also
    serving _merge_tail_title_flags."""
    if isinstance(preloaded_melt, dict):
        melt = preloaded_melt
    else:
        p_tail = tail_melt_candidate(cfg, cache)
        if not p_tail:
            return 0, None
        try:
            melt = cl.load_melt(p_tail)
        except Exception as e:
            llm.log(f"  [终传回填失败] 载入死亡后档失败: {e}")
            return 0, None
    pid = cache.get("player_id")
    chars = cache.get("characters") or {}
    # Backfill threshold: characters who died after last_date.
    last = cl.date_key(cache.get("last_date") or "0.0.0")
    dead = list((melt.get("dead_unprunable") or {}).items())
    dead += list(((melt.get("characters") or {}).get("dead_prunable") or {}).items())
    n = 0
    for cid2, c2 in dead:
        if not isinstance(c2, dict):  # guard against a `none` entry
            continue
        cid2 = str(cid2)
        if pid is not None and cid2 == str(pid):
            continue
        rec = chars.get(cid2)
        if not rec or rec.get("death"):
            continue
        dd = c2.get("dead_data") or {}
        ddate = dd.get("date")
        if not ddate or cl.date_key(ddate) <= last:
            continue
        # identity check: the names must agree, so colliding ids cannot match
        cn = rec.get("name_zh") or rec.get("name_full") or ""
        dn = cl.name_zh(c2)
        if cn and dn and cl.zh(cn) != cl.zh(dn):
            continue
        rec["death"] = {
            "date": ddate,
            "reason": dd.get("reason"),
            "killer": dd.get("killer"),
            "liege": dd.get("liege"),
            "liege_title": dd.get("liege_title"),
            "named_title": dd.get("named_title"),
        }
        if (rec.get("last_location") or {}).get("province") is not None:
            rec["death"]["location_province"] = rec["last_location"]["province"]
        # A posthumous name exists only in the save after the death, so the terminal biography
        # would otherwise keep the last living nickname (v147: 项羽 终传仍作「吞食者」).
        _tail_nick = str(c2.get("nickname_text") or "").strip()
        if _tail_nick:
            _nh = rec.setdefault("nickname_history", [])
            if not any((p.get("nickname") or "") == _tail_nick for p in _nh):
                _nh.append({"from": str(melt.get("date") or ddate),
                            "nickname": _tail_nick})
        n += 1
    # (v118) A victim of the subject may never have been merged at all: the merge target set keeps
    # the subject's own kin and house (cache_lib), while a lowborn opponent killed in a duel has
    # neither, so his id travels only on `player_death.kills`. Without a record the name, the birth
    # and the death date of that victim all read empty, and 《刺客列传》 can only print a
    # placeholder for him (user 2026-10-09). The death-after save supplies those fields, so the
    # record is created here for the subject's own kills (the melt is already loaded).
    kill_ids = {int(x) for x in ((cache.get("player_death") or {}).get("kills") or [])
                if isinstance(x, int)}
    created = 0
    for cid2, c2 in dead:
        if not isinstance(c2, dict) or not kill_ids:
            continue
        try:
            cid_i = int(cid2)
        except (TypeError, ValueError):
            continue
        if cid_i not in kill_ids or str(cid2) in chars:
            continue
        dd = c2.get("dead_data") or {}
        ddate = dd.get("date")
        if not ddate or cl.date_key(ddate) <= last:
            continue
        cn = cl.name_zh(c2)
        if not cn:      # a nameless record states nothing and never reaches the prompt
            continue
        rec = cl.char_record(cache, cid_i)
        rec["first_name"] = c2.get("first_name")
        rec["name_zh"] = cn
        rec["name_full"] = cl.display_name(cache, cid_i, melt=melt, chars=chars) or cn
        rec["birth"] = c2.get("birth")
        rec["female"] = bool(c2.get("female"))
        rec["dynasty_house"] = c2.get("dynasty_house")
        # house/dynasty names and the first house-history point, exactly as a merge writes them, so
        # the created record is indistinguishable from a merged one (`char_record` leaves them empty
        # and the merge fills them only on a first sighting)
        if rec["dynasty_house"] is not None:
            rec["house_name"] = cl.house_name_zh(melt, rec["dynasty_house"])
            _did = cl.dynasty_id_of(melt, rec["dynasty_house"])
            if _did is not None:
                rec["dynasty_name"] = cl.dynasty_name_zh(melt, _did) or None
            rec["house_history"] = [{
                "from": ddate,
                "house_id": rec["dynasty_house"],
                "house_name": rec.get("house_name") or "",
                "dynasty_id": _did,
                "dynasty_name": rec.get("dynasty_name") or "",
            }]
        rec["culture"] = c2.get("culture")
        rec["faith"] = c2.get("faith")
        if rec["culture"] is not None:
            rec["culture_history"] = [{"from": ddate, "culture": rec["culture"]}]
        if rec["faith"] is not None:
            rec["faith_history"] = [{"from": ddate, "faith": rec["faith"]}]
        rec["death"] = {
            "date": ddate,
            "reason": dd.get("reason"),
            "killer": dd.get("killer"),
            "liege": dd.get("liege"),
            "liege_title": dd.get("liege_title"),
            "named_title": dd.get("named_title"),
        }
        _tail_nick = str(c2.get("nickname_text") or "").strip()
        if _tail_nick:
            _hist = rec.setdefault("nickname_history", [])
            _hist.append({"from": str(melt.get("date") or ddate),
                          "nickname": _tail_nick})
        created += 1
    if n or created:
        path = find_cache_path(cfg, cache.get("player_id"),
                               cache.get("playthrough_id"))
        if path:
            save_cache_now(path, cache)
        llm.log(f"  [终传回填] 尾年死者死亡记录 {n} 条写入 "
                f"{cache.get('output_folder') or cache.get('player_id')}"
                + (f"（另补建刀下死者档案 {created} 条）" if created else ""))
    return n, melt


def _landed_titles_of(melt):
    """Landed title dict from a melt or from cache_lib.load_melt_landed_titles, both of which nest
    titles two levels deep (`melt["landed_titles"]["landed_titles"][tid]`, as Facts._lt reads)."""
    if not isinstance(melt, dict):
        return {}
    seg = melt.get("landed_titles")
    if isinstance(seg, dict):
        inner = seg.get("landed_titles")
        return inner if isinstance(inner, dict) else seg
    return melt


def _merge_tail_title_flags(melt, tail):
    """Merge the title flags of the melt after the end date into the melt being rendered: a final
    biography's as_of is the end date while load_latest_melt returns the melt of cache["last_date"], and
    `shogun_flag` on `e_japan` appears only in the melt after the death. Only
    `landed_titles[*].variables` is merged (the sole source of flags, read by `Facts._title_flags`);
    holder and vassal state keep following the `last_date` melt."""
    if not isinstance(melt, dict) or not isinstance(tail, dict):
        return 0
    lt = _landed_titles_of(melt)
    tlt = _landed_titles_of(tail)
    n = 0
    for tid, t in tlt.items():
        if not isinstance(t, dict):
            continue
        cur = lt.get(tid)
        if not isinstance(cur, dict):
            continue
        v = t.get("variables")
        if v is None or cur.get("variables") == v:
            continue
        cur["variables"] = v
        n += 1
    if n:
        llm.log(f"  [终了状态] 头衔旗标 {n} 枚按死后那一档 ({tail.get('date')}) 并入")
    return n


def _import_title_state(melt, donor, until, inclusive, tag, src=""):
    """Import title state up to `until` from a later melt into the melt being rendered.

    A decade renders the yearly save at or before its cutoff (era_melt), and a final biography
    renders cache["last_date"]; titles created or taken between that save and `until` exist only
    in the next melt. Two boundaries, one implementation:

    - decade: inclusive=True, dates <= cutoff (the cutoff day's own events belong to the decade);
    - final: inclusive=False, dates < death/abdication (the same-day succession must keep the
      protagonist as holder, exactly like `holder_at(tid, as_of)`).

    Existing titles only gain history entries they lack; their top-level `holder` is untouched
    (`holder_at` reads history). A title absent from the rendered melt is added with its structure
    fields and only the history entries inside the boundary; future-only `heir`, `variables` and
    `treasury` stay behind. Its `dynamic_templates` entry is copied so `Facts` can rank it.

    `donor` may be a full melt or a landed_titles section (load_melt_section). Returns
    (new titles, history entries, templates).
    """
    if not isinstance(melt, dict) or not isinstance(donor, dict) or not until:
        return 0, 0, 0
    lt = _landed_titles_of(melt)
    dlt = _landed_titles_of(donor)
    if not isinstance(lt, dict) or not isinstance(dlt, dict):
        return 0, 0, 0
    uk = cl.date_key(until)

    def _in_range(d):
        try:
            k = cl.date_key(d)
        except Exception:
            return False
        return k <= uk if inclusive else k < uk

    def _holder_of(ev):
        for e in (ev if isinstance(ev, list) else [ev]):
            if isinstance(e, dict) and isinstance(e.get("holder"), int):
                return e["holder"]
        return None

    n_new = n_hist = 0
    new_keys = set()
    for tid, t in dlt.items():
        if not isinstance(t, dict):
            continue
        cur = lt.get(tid)
        th = t.get("history") if isinstance(t.get("history"), dict) else {}
        if isinstance(cur, dict):
            ch = cur.get("history")
            if not isinstance(ch, dict):
                continue
            for d, ev in th.items():
                if d in ch or not _in_range(d):
                    continue
                ch[d] = ev
                n_hist += 1
            continue
        keep = {d: ev for d, ev in th.items() if _in_range(d)}
        if not keep:
            # No dated history inside the boundary: a title whose own creation date qualifies is
            # still real (a static creation), but its future holder must not be copied.
            if not (t.get("date") and _in_range(t.get("date"))):
                continue
        nt = {k: t.get(k) for k in (
            "key", "date", "title_name_data", "capital", "de_jure_liege",
            "de_jure_vassals", "landless", "color", "coat_of_arms_id",
            "default_coa", "nomad_name_type", "clerical_region") if k in t}
        if keep:
            nt["history"] = keep
            holder = None
            for d in sorted(keep, key=cl.date_key):
                h = _holder_of(keep[d])
                if h is not None:
                    holder = h
            if holder is not None:
                nt["holder"] = holder
        lt[tid] = nt
        new_keys.add(nt.get("key") or "")
        n_new += 1
    # The template tier is the only tier a landed x_script title carries (see
    # Facts._script_title_rank); copy it for the titles just added.
    n_tpl = 0
    dtpl = donor.get("dynamic_templates")
    if not isinstance(dtpl, list) and isinstance(donor.get("landed_titles"), dict):
        dtpl = donor["landed_titles"].get("dynamic_templates")
    seg = melt.get("landed_titles")
    if new_keys and isinstance(dtpl, list) and isinstance(seg, dict) \
            and isinstance(seg.get("landed_titles"), dict):
        cur_tpl = seg.get("dynamic_templates")
        if not isinstance(cur_tpl, list):
            cur_tpl = []
            seg["dynamic_templates"] = cur_tpl
        have = {x.get("key") for x in cur_tpl if isinstance(x, dict)}
        for x in dtpl:
            if isinstance(x, dict) and x.get("key") in new_keys and x.get("key") not in have:
                cur_tpl.append(dict(x))
                have.add(x.get("key"))
                n_tpl += 1
    if n_new or n_hist:
        llm.log(f"  [{tag}] 新增头衔 {n_new}、并入历史 {n_hist} 条、模板 {n_tpl} 条"
                f"（{'截至' if inclusive else '早于'} {until}"
                f"{f'，取自 {src}' if src else ''}）")
    return n_new, n_hist, n_tpl


def pending_bios_dir(cfg, folder):
    """Directory storing frozen Plan-B biography packets for a campaign folder."""
    return os.path.join(campaign_data_dir(cfg, folder), "pending_bios")


def bio_packet_path(cfg, folder, player_id, kind, decade=None):
    """Canonical path of a frozen biography packet (`death_<pid>.json` or `decade_<pid>_d<k>.json`)."""
    d = pending_bios_dir(cfg, folder)
    if kind == "decade" and decade:
        return os.path.join(d, f"decade_{player_id}_d{int(decade)}.json")
    return os.path.join(d, f"death_{player_id}.json")


def has_pending_bio_packet(cfg, folder, player_id, kind, decade=None):
    """Whether a frozen biography packet already exists on disk for this task."""
    if not folder:
        return False
    return os.path.isfile(bio_packet_path(cfg, folder, player_id, kind, decade))


def list_pending_bio_packets(cfg, folder):
    """List `(kind, player_id, decade, path)` for every frozen packet in a campaign folder."""
    d = pending_bios_dir(cfg, folder)
    out = []
    if not os.path.isdir(d):
        return out
    for fn in sorted(os.listdir(d)):
        if not fn.endswith(".json"):
            continue
        p = os.path.join(d, fn)
        m = re.match(r"^death_(\d+)\.json$", fn)
        if m:
            out.append(("death", int(m.group(1)), None, p))
            continue
        m = re.match(r"^decade_(\d+)_d(\d+)\.json$", fn)
        if m:
            out.append(("decade", int(m.group(1)), int(m.group(2)), p))
    return out


def _era_name_diffs(base_cache, era_cache):
    """Minimal {cid: {regnal_name, name_full}} diff between base_cache and an era_view copy."""
    if base_cache is era_cache or not isinstance(base_cache, dict) or not isinstance(era_cache, dict):
        return {}
    c0 = base_cache.get("characters") or {}
    c1 = era_cache.get("characters") or {}
    diffs = {}
    for cid, rec1 in c1.items():
        rec0 = c0.get(cid)
        if rec0 is rec1 or not isinstance(rec1, dict) or not isinstance(rec0, dict):
            continue
        if (rec0.get("regnal_name") != rec1.get("regnal_name")
                or rec0.get("name_full") != rec1.get("name_full")):
            diffs[cid] = {
                "regnal_name": rec1.get("regnal_name"),
                "name_full": rec1.get("name_full"),
            }
    return diffs


def _prepare_bio_inputs(cfg, cache, decade=None, continue_mode=False, live_melt=None):
    """Resolve `(render_cache, melt, as_of, nickname_override, era_overrides, house, out_path,
    source_melts)` for a biography, reusing `live_melt` in memory whenever its date matches."""
    as_of = _bio_as_of(cache, decade)
    melt = None
    render_cache = cache
    source_melts = []
    live_date = str((live_melt or {}).get("date") or "")
    live_pt = (live_melt or {}).get("playthrough_id")
    cpt = cache.get("playthrough_id")
    live_ok = (isinstance(live_melt, dict) and live_date
               and (not cpt or not live_pt or str(cpt) == str(live_pt)))

    def _same_date(path_or_date, target_date):
        if not path_or_date or not target_date:
            return False
        try:
            return cl.date_key(str(path_or_date)) == cl.date_key(str(target_date))
        except Exception:
            return False

    def _date_from_melt_path(p):
        m = re.search(r"melt_(\d+_\d{2}_\d{2})", os.path.basename(p or ""))
        if not m:
            return ""
        return ".".join(str(int(x)) for x in m.group(1).split("_"))

    # Regenerating or freezing a decade: render with the melt of its own day and an era_view cache.
    if decade and as_of:
        last = cache.get("last_date")
        if last and cl.date_key(str(as_of)) < cl.date_key(str(last)):
            p_era, d_era = decade_era_melt(cfg, cache, as_of)
            if p_era:
                if live_ok and _same_date(live_date, d_era):
                    melt = copy_shallow_landed(live_melt)
                else:
                    melt = _load_melt_of_cache(cache, p_era, d_era)
                if melt is not None:
                    source_melts.append(os.path.basename(p_era))
                    p_next = tail_melt_candidate(cfg, cache, after=as_of)
                    if p_next:
                        try:
                            if live_ok and _same_date(live_date, _date_from_melt_path(p_next)):
                                next_lt = live_melt
                            else:
                                next_lt = cl.load_melt_section(p_next, "landed_titles")
                            _import_title_state(melt, next_lt, as_of, True, "十年截点",
                                                os.path.basename(p_next))
                            source_melts.append(os.path.basename(p_next))
                        except Exception as e:
                            llm.log(f"  十年截点并入失败: {e}")
                    else:
                        llm.log(f"  [十年截点] {as_of} 之后无熔件，跳过补头衔")
                    render_cache = cl.era_view(cache, melt, d_era)
                    llm.log(f"  第{decade}个十年按时代渲染: {os.path.basename(p_era)} ({d_era})"
                            f"; 直辖、政体与教名按该日")
    if melt is None:
        last = cache.get("last_date")
        if live_ok and _same_date(live_date, last):
            melt = copy_shallow_landed(live_melt)
            source_melts.append(f"live:{live_date}")
        else:
            melt = load_latest_melt(cfg, cache)
            if melt is None:
                llm.log(f"玩家 {cache.get('player_id')} 无可用 melt, 跳过生成")
                return None
            if melt.get("date"):
                source_melts.append(str(melt.get("date")))

    # A death and an abdication can both fall after the last snapshot merge: backfill the records.
    pd = cache.get("player_death") or {}
    _re_end = _reign_end(cache)
    _end_date = _re_end.get("date") or pd.get("date")
    if tail_state_applies(cache):
        p_tail = tail_melt_candidate(cfg, cache)
        tail_reuse = (live_ok and p_tail
                      and _same_date(live_date, _date_from_melt_path(p_tail)))
        _n_tail, _tail_melt = _backfill_tail_deaths(
            cfg, cache, preloaded_melt=(live_melt if tail_reuse else None))
        if _tail_melt is not None:
            source_melts.append(os.path.basename(p_tail or str(_tail_melt.get("date") or "")))
        _merge_tail_title_flags(melt, _tail_melt)
        _import_title_state(melt, _tail_melt, _end_date, False, "终了状态",
                            os.path.basename(p_tail or ""))

    nickname_override = None
    if decade and as_of:
        last = cache.get("last_date")
        if last and cl.date_key(as_of) < cl.date_key(last):
            pid = cache.get("player_id")
            rec = (cache.get("characters") or {}).get(str(pid)) or {}
            nick = cl.nickname_at(rec, as_of)
            src = "缓存沿革"
            if nick is None:
                src = "时代熔件"
                try:
                    p_era, _d_era = decade_era_melt(cfg, cache, as_of)
                    if p_era and os.path.isfile(p_era):
                        era = cl.load_melt(p_era)
                        raw = ((era.get("living") or {}).get(str(pid)) or {}).get(
                            "nickname_text")
                        nick = str(raw).strip() if raw is not None else ""
                except Exception as e:
                    llm.log(f"  按时代取绰号失败: {e}")
                    nick = None
            if nick is not None:
                nickname_override = {pid: str(nick).strip()}
                llm.log(f"  按时代取绰号 ({as_of}, {src}): {nick!r}")

    era_overrides = _era_name_diffs(cache, render_cache)
    house, fname = output_paths(cfg, render_cache, continue_mode=continue_mode, decade=decade,
                                cutoff=as_of)
    out_dir = os.path.join(cfg.get("output_dir", ""), house)
    out_path = os.path.join(out_dir, fname)
    return {
        "render_cache": render_cache,
        "melt": melt,
        "as_of": as_of,
        "nickname_override": nickname_override,
        "era_overrides": era_overrides,
        "house": house,
        "out_dir": out_dir,
        "out_path": out_path,
        "source_melts": source_melts,
    }


def copy_shallow_landed(melt):
    """Shallow copy of a melt with an independent landed_titles dict so _import_title_state /
    _merge_tail_title_flags never mutate a live melt shared with the merge loop."""
    if not isinstance(melt, dict):
        return melt
    out = dict(melt)
    lt = melt.get("landed_titles")
    if isinstance(lt, dict):
        lt2 = dict(lt)
        inner = lt.get("landed_titles")
        if isinstance(inner, dict):
            lt2["landed_titles"] = {k: (dict(v) if isinstance(v, dict) else v)
                                    for k, v in inner.items()}
        if isinstance(lt.get("dynamic_templates"), list):
            lt2["dynamic_templates"] = list(lt["dynamic_templates"])
        out["landed_titles"] = lt2
    return out


def _bio_output_exists(render_cache, out_dir, out_path, decade=None):
    """Whether the target biography Markdown already exists on disk."""
    if decade:
        pat = _decade_file_pattern(render_cache, decade)
        return os.path.isdir(out_dir) and any(pat.match(fn) for fn in os.listdir(out_dir))
    return os.path.exists(out_path)


def _finalize_bio_output(cfg, cache, house):
    """Persist folder binding (when missing) and refresh the campaign reading page."""
    cur_bind = cache.get("output_folder")
    cur_ok = cur_bind and os.path.isdir(os.path.join(cfg.get("output_dir", ""), cur_bind))
    if not cur_ok and cache.get("output_folder") != house:
        cache["output_folder"] = house
        path = find_cache_path(cfg, cache.get("player_id"), cache.get("playthrough_id"))
        if path:
            def _bind(cur):
                cb = cur.get("output_folder")
                if cb and os.path.isdir(os.path.join(cfg.get("output_dir", ""), cb)):
                    return None
                if cur.get("output_folder") == house:
                    return None
                cur["output_folder"] = house
                return True
            update_cache_now(path, _bind)
    try:
        import htmlview
        page = htmlview.rebuild_folder(cfg.get("output_dir", ""), house)
        if page:
            llm.log(f"阅读页已更新: {page}")
    except Exception as e:
        llm.log(f"更新阅读页失败: {e}")


def freeze_pending_bio(cfg, cache, kind="death", decade=None, continue_mode=True,
                       live_melt=None, force=False):
    """Plan B Stage 1: freeze a pending biography's facts & prompt packet to `pending_bios/`.

    Once frozen on disk, the task no longer needs any historical melt file. Returns the packet
    path on success, or None if already generated or no melt is available.
    """
    pid = cache.get("player_id")
    folder = cache.get("output_folder") or resolve_output_folder(cfg, cache, continue_mode)
    pkt_path = bio_packet_path(cfg, folder, pid, kind, decade)
    if not force and os.path.isfile(pkt_path):
        return pkt_path
    prep = _prepare_bio_inputs(cfg, cache, decade=decade, continue_mode=continue_mode,
                               live_melt=live_melt)
    if prep is None:
        return None
    if not force and _bio_output_exists(prep["render_cache"], prep["out_dir"],
                                        prep["out_path"], decade=decade):
        return None
    t0 = time.perf_counter()
    packet, _facts, _articles = bio.freeze_bio_packet(
        prep["render_cache"], prep["melt"], cfg,
        out_path=prep["out_path"], decade=decade, as_of=prep["as_of"],
        nickname_override=prep["nickname_override"],
        campaign=_campaign_caches(cfg, cache),
        meta={
            "kind": kind,
            "decade": decade,
            "house": prep["house"],
            "source_melts": prep["source_melts"],
        },
        era_name_overrides=prep["era_overrides"],
    )
    bio.save_bio_packet(packet, pkt_path)
    sz_kb = os.path.getsize(pkt_path) / 1024.0
    label = f"第{decade}个十年" if kind == "decade" and decade else "终传"
    llm.log(f"  [冻结] 玩家 {cache.get('player_name')} (id={pid}) {label}事实包已落盘: "
            f"{os.path.basename(pkt_path)} ({sz_kb:.0f} KB, {time.perf_counter() - t0:.1f}s)")
    return pkt_path


def render_pending_bio(cfg, cache, pkt_path, force=False):
    """Plan B Stage 2: render a biography purely from its frozen packet (zero melt reads).

    Returns `(out_path, facts)` or None; removes the frozen packet once output lands on disk.
    """
    packet = bio.load_bio_packet(pkt_path)
    decade = packet.get("decade")
    meta = packet.get("meta") or {}
    house = meta.get("house") or packet.get("output_folder") or cache.get("output_folder") or ""
    out_path = packet.get("out_path") or ""
    out_dir = os.path.dirname(out_path) if out_path else os.path.join(cfg.get("output_dir", ""), house)
    if not force and out_path and _bio_output_exists(cache, out_dir, out_path, decade=decade):
        try:
            os.remove(pkt_path)
        except OSError:
            pass
        llm.log(f"已存在对应传记, 跳过并清理冻结包: {os.path.basename(pkt_path)}")
        return out_path, None
    _md, facts, _articles = bio.render_bio_packet(packet, cache, cfg, out_path=out_path)
    if house:
        _finalize_bio_output(cfg, cache, house)
    try:
        os.remove(pkt_path)
    except OSError:
        pass
    return out_path, facts


def generate_bio(cfg, cache, force=False, decade=None, continue_mode=False):
    """Generate a biography (final, living or the decade-th decade one) for a player and refresh the
    family's index.html; returns (output path, facts) or None. The background biography thread passes
    continue_mode=True, which resolves the output folder from the cache binding or the same campaign
    and never creates a folder, so a death during a watch run cannot corrupt the binding."""
    prep = _prepare_bio_inputs(cfg, cache, decade=decade, continue_mode=continue_mode)
    if prep is None:
        return None
    out_path = prep["out_path"]
    if not force and _bio_output_exists(prep["render_cache"], prep["out_dir"],
                                        out_path, decade=decade):
        if decade:
            llm.log(f"已存在第{decade}个十年传记, 跳过 (加 --force 重新生成)")
        else:
            llm.log(f"已存在, 跳过 (加 --force 重新生成): {out_path}")
        return out_path, None
    _md, facts, _articles = bio.generate_biography(
        prep["render_cache"], prep["melt"], cfg, out_path=out_path,
        decade=decade, as_of=prep["as_of"],
        nickname_override=prep["nickname_override"],
        campaign=_campaign_caches(cfg, cache))
    _finalize_bio_output(cfg, cache, prep["house"])
    return out_path, facts


# --- Single-save processing and death cross-checks ------------------------------

def _process_save(cfg, save, continue_mode=False):
    """Melt and merge one save (watch path): a temp melt, then the player/campaign folder; returns
    (player_id, playthrough_id) or None. A merge exception cleans up the temp melt and is re-raised,
    so the caller records the failure and retries next round."""
    date = save["date"]
    tmp = temp_melt_path(cfg, date)
    t_all = time.perf_counter()
    llm.log(f"  熔化 {os.path.basename(save['path'])} ({save['magic']}) ...")
    t0 = time.perf_counter()
    try:
        melt_save(cfg, save["path"], tmp)
    except Exception as e:
        llm.log(f"  熔化失败: {e}")
        try:
            os.remove(tmp)
        except OSError:
            pass
        return None
    dt_rakaly = time.perf_counter() - t0
    try:
        t0 = time.perf_counter()
        melt = cl.load_melt(tmp)
        dt_parse = time.perf_counter() - t0
        player_id = cl.find_player(melt)
        if player_id is None:
            llm.log(f"  {date}: 存档中无玩家角色, 跳过")
            return None
        melt_pt = melt.get("playthrough_id")
        # Filter by campaign: player ids are reused, and without it an old campaign's cache loads.
        t0 = time.perf_counter()
        path0 = find_cache_path(cfg, player_id, melt_pt)
        if path0:
            flush_saves(path0)   # a background write of the same file must land before this read
        cache = cl.load_cache(path0 or "", fresh=True)  # an independent copy for extraction
        dt_cache = time.perf_counter() - t0
        # Last gate: a campaign that still disagrees rebuilds the cache empty, so no memory or title
        # history of the old campaign enters the new one.
        if cache.get("player_id") is not None and not same_campaign(cache, melt, player_id):
            llm.log(f"  {date}: 缓存战役与存档战役不一致 (玩家id复用/新局), "
                    f"从空缓存重建")
            cache = cl.new_cache()
        # Dedup: with continue a date already among the sources drops the temp melt and is skipped,
        # while a watch run is a new save period and always merges into a newly numbered folder;
        # repeats inside one run are caught by the mtime and date checks in step_watch.
        if continue_mode and date in (cache.get("sources") or []):
            llm.log(f"  {date}: 已并入过 (轮转副本/重存), 跳过")
            try:
                os.remove(tmp)
            except OSError:
                pass
            return None
        t0 = time.perf_counter()
        new_deaths = []
        ok = cl.extract_snapshot(cache, melt, date, _new_deaths=new_deaths)
        if not ok:
            llm.log(f"  {date}: 玩家不一致, 跳过")
            return None
        folder = ensure_output_folder(cfg, cache, continue_mode)
        # First save of a new session: a folder differing from the cache's own means the old session
        # data is dropped and the cache rebuilt empty from this save, with nothing stitched across.
        if not continue_mode and path0:
            dir0 = os.path.normpath(os.path.dirname(path0))
            dir1 = os.path.normpath(os.path.join(cfg.get("output_dir", ""), folder, "data"))
            if dir0 != dir1:
                house0 = os.path.basename(os.path.normpath(os.path.dirname(path0)))
                llm.log(f"  {date}: 新会话首档 ({house0} → {folder}), "
                        f"从空缓存重建, 不缝合旧会话数据")
                cache = cl.new_cache()
                cache["output_folder"] = folder
                new_deaths = []
                cl.extract_snapshot(cache, melt, date, _new_deaths=new_deaths)
        dt_extract = time.perf_counter() - t0
        t0 = time.perf_counter()
        _ingest_market_prices(cfg, folder, melt, "watch")
        dt_market = time.perf_counter() - t0
        mp = _move_melt_into(cfg, folder, date, player_id, tmp)
        _record_session_melt(folder, mp)
        t0 = time.perf_counter()
        _recover_dead_memories(cfg, cache, new_deaths)
        dt_recover = time.perf_counter() - t0
        t0 = time.perf_counter()
        save_session_cache(cfg, cache, continue_mode)
        dt_save = time.perf_counter() - t0
        llm.log(f"  并入 {date}: 玩家 {cache.get('player_name')} (id={cache.get('player_id')}), "
                f"相关人物 {len(cache['characters'])}")
        t0 = time.perf_counter()
        _cross_check_lineage(cfg, melt, player_id)
        dt_lineage = time.perf_counter() - t0
        llm.log(f"  [耗时] {date}: rakaly={dt_rakaly:.1f}s parse={dt_parse:.1f}s "
                f"cache={dt_cache:.1f}s extract={dt_extract:.1f}s market={dt_market:.1f}s "
                f"recover={dt_recover:.1f}s save={dt_save:.1f}s lineage={dt_lineage:.1f}s "
                f"(总计 {time.perf_counter() - t_all:.1f}s)", detail=True)
        # Plan B: freeze newly-triggered decade/final bio packets while `melt` is hot in memory,
        # queue sidecar after sync work (avoids GIL contention with recover/lineage), then prune
        # session-created cold melts that are no longer pinned.
        _freeze_ready_bios(cfg, folder, cache, live_melt=melt)
        _prebuild_melt_index(mp, melt, cfg=cfg, folder=folder)
        if not cfg.get("keep_cold_melts", False):
            _prune_cold_melts(cfg, folder, only_paths=_session_melts_of(folder))
        return player_id, melt_pt
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    finally:
        cl.clear_dyn_caches()


def _prebuild_melt_index(mp, melt, cfg=None, folder=None):
    """Queue the memory archive sidecar of a melt for the background worker and return at once.

    Backfill reads the save just before a death, so X's sidecar is needed once X+1 merges, and
    building it here avoids a second full parse (18.2 s for 244 MiB against 4 s to build and store).
    The build itself is pure CPU plus one compressed write, and the melt is already in memory and
    read-only, so the merge no longer waits for it: the sidecar used to hold the main thread for
    9-57 s per merge (v117 丙-4, measured in the production journal). The queue holds ONE melt, so
    the memory peak grows by at most one live melt; a producer that finds the worker still busy waits
    for that slot, i.e. it is never slower than building it inline. An existing sidecar is kept, and a
    failure is only logged because the sidecar is derived and falls back to the lazy path."""
    if not mp or not melt or not os.path.isfile(mp):
        return None
    try:
        if any(os.path.isfile(p) for p in cl._melt_index_variants(mp)):
            return None
        _ensure_sidecar_worker()
        with _SIDECAR_LOCK:
            if mp in _SIDECAR_PENDING:
                return None
            _SIDECAR_PENDING.add(mp)
        _SIDECAR_QUEUE.put((mp, melt, cfg, folder))
        llm.log(f"  [边车] {os.path.basename(mp)} 记忆归档已交后台预建")
    except Exception as e:
        with _SIDECAR_LOCK:
            _SIDECAR_PENDING.discard(mp)
        llm.log(f"  [边车] {os.path.basename(mp)} 入队失败: {e}")
    return None


def _sidecar_worker():
    """Background loop: build one queued memory archive sidecar, then take the next.

    Once a sidecar lands on disk, triggers a scoped lease-GC sweep over session-created cold melts
    so an earlier melt that was waiting solely on its sidecar can be freed promptly."""
    while True:
        item = _SIDECAR_QUEUE.get()
        mp = None
        melt = None
        cfg = folder = None
        try:
            if item is None:
                return
            if len(item) == 4:
                mp, melt, cfg, folder = item
            else:
                mp, melt = item
            if not os.path.isfile(mp):
                llm.log(f"  [边车] {os.path.basename(mp)} 期间已归档, 侧车留给回溯路径自建",
                        detail=True)
                continue
            if any(os.path.isfile(p) for p in cl._melt_index_variants(mp)):
                continue
            t0 = time.time()
            if cfg and cfg.get("sidecar_in_subprocess", False):
                subprocess.run(
                    [sys.executable, os.path.abspath(__file__), "_index-one", mp],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                )
            else:
                cl.save_melt_index(mp, melt)
            llm.log(f"  [边车] {os.path.basename(mp)} 记忆归档已预建 "
                    f"({time.time() - t0:.0f}s)")
        except Exception as e:
            llm.log(f"  [边车] 预建失败: {e}")
        finally:
            item = None
            melt = None
            cl.clear_dyn_caches()
            if mp is not None:
                with _SIDECAR_LOCK:
                    _SIDECAR_PENDING.discard(mp)
            _SIDECAR_QUEUE.task_done()
            if cfg and folder and not cfg.get("keep_cold_melts", False):
                try:
                    _prune_cold_melts(cfg, folder, only_paths=_session_melts_of(folder))
                except Exception:
                    pass


def _ensure_sidecar_worker():
    """Start the single background sidecar worker once."""
    global _SIDECAR_THREAD
    if _SIDECAR_THREAD is not None:
        return
    _SIDECAR_THREAD = threading.Thread(target=_sidecar_worker, daemon=True)
    _SIDECAR_THREAD.start()


def _recover_dead_memories(cfg, cache, new_deaths=None):
    """Restore the memories of cached characters that are dead with none left (the game clears them on
    death, while the autosave before it still holds them); returns the number restored.

    new_deaths limits the work to the ids found dead by this merge, so the scan does not grow with the
    campaign, and the sidecar archive (~20 MB) is preferred over a full old melt of up to 160 MB."""
    sources = cache.get("sources") or []
    # candidates: dead, no memories left, and (when new_deaths is given) newly dead here
    pending = []
    for cid, rec in (cache.get("characters") or {}).items():
        d = rec.get("death") or {}
        ddate = d.get("date")
        if not ddate or rec.get("memories"):
            continue
        if new_deaths is not None and int(cid) not in new_deaths:
            continue
        # save before the death: the newest source dated earlier than the death
        before = [s for s in sources if cl.date_key(s) < cl.date_key(ddate)]
        if not before:
            continue
        mp = melt_path_for_cache(cfg, cache, before[-1])
        # Decouple sidecar from full melt (v162): backfill succeeds as long as either a memory
        # sidecar (`*_idx.json[.gz|.xz]`) or the full melt itself is on disk.
        has_sidecar = any(os.path.isfile(p) for p in cl._melt_index_variants(mp))
        if not has_sidecar and not os.path.isfile(mp):
            continue
        pending.append((cid, mp, ddate, before[-1], rec))
    if not pending:
        return 0
    # group by source save, so each melt (or its archive) is read once
    by_melt = {}
    for cid, mp, ddate, src, rec in pending:
        by_melt.setdefault(mp, []).append((cid, ddate, src, rec))
    recovered = 0

    def _recover_items(idx_or_melt, items, via_index):
        nonlocal recovered
        for cid, ddate, src, rec in items:
            try:
                if via_index:
                    n = cl.recover_dead_memories_from_index(idx_or_melt, cache, int(cid))
                else:
                    n = cl.recover_dead_memories_from(idx_or_melt, cache, int(cid))
                if n:
                    llm.log(f"  [回溯] 角色 {cid} ({rec.get('name_zh') or rec.get('name_full') or ''}) "
                            f"死于{ddate}, 从{src}档{('归档' if via_index else '')}恢复 {n} 条记忆",
                            detail=True)
                    recovered += 1
            except Exception as e:
                llm.log(f"  [回溯失败] 角色 {cid}: {e}")

    for mp, items in by_melt.items():
        idx = cl.load_melt_index(mp)
        if idx is not None:
            _recover_items(idx, items, via_index=True)
            continue
        try:
            melt = cl.load_melt(mp)
        except Exception as e:
            for cid, _d, _s, _r in items:
                llm.log(f"  [回溯失败] 角色 {cid}: {e}")
            continue
        chars = cl.all_characters(melt)  # build the all-character index once per melt
        for cid, ddate, src, rec in items:
            try:
                n = cl.recover_dead_memories_from(melt, cache, int(cid), chars=chars)
                if n:
                    llm.log(f"  [回溯] 角色 {cid} ({rec.get('name_zh') or rec.get('name_full') or ''}) "
                            f"死于{ddate}, 从{src}档恢复 {n} 条记忆", detail=True)
                    recovered += 1
            except Exception as e:
                llm.log(f"  [回溯失败] 角色 {cid}: {e}")
        try:
            # build and persist the archive lazily, so later backfills read the sidecar
            cl.save_melt_index(mp, melt)
            llm.log(f"  [归档] {os.path.basename(mp)} 记忆归档已生成", detail=True)
        except Exception as e:
            llm.log(f"  [归档失败] {os.path.basename(mp)}: {e}")
    if recovered:
        llm.log(f"死角色记忆回溯: {recovered} 个角色补全记忆")
    return recovered


def _cross_check_deaths(cfg, melt, current_player):
    """Look for a previous player character's death among this save's dead_unprunable, verifying
    identity by name (ids are reused across campaigns) and by a death date after that character's last
    living save. Caches are indexed by id once, and a same-campaign cache is preferred."""
    caches = all_caches(cfg, meta_only=True)  # {(player_id, playthrough_id): (path, metadata)}
    melt_pt = melt.get("playthrough_id")
    # Index the metadata by character id once, so the scan below only looks at caches whose subject
    # is this id; the 259k dead characters of the melt thus cost no cache parse at all (v117 丙-2).
    by_cid = {}
    for key, hit in caches.items():
        by_cid.setdefault(key[0], []).append(hit)
    for cid, c in (melt.get("dead_unprunable") or {}).items():
        if not isinstance(c, dict):  # guard against a `none` entry (broken or half-written save)
            continue
        cid = int(cid)
        if cid == current_player:
            continue
        hits = by_cid.get(cid)
        if not hits:
            continue
        hits.sort(key=lambda hv: hv[1].get("playthrough_id") != melt_pt)
        for path, meta in hits:
            # Another campaign's cache never takes this death record: character ids are reused, and
            # same-campaign caches sort first, so only other campaigns remain here.
            prev_pt = meta.get("playthrough_id")
            if melt_pt and prev_pt and str(prev_pt) != str(melt_pt):
                continue
            dd = c.get("dead_data") or {}
            if not dd.get("date"):
                continue
            if meta.get("has_player_death"):
                continue
            # the death date must be later than that character's last living save
            if cl.date_key(dd.get("date")) <= cl.date_key(meta.get("last_date") or "0.0.0"):
                continue
            # A final biography triggers only once the newest save's played character is no longer the
            # previous subject, so this save's legacy chain must already hold the successor; copying it
            # into the previous cache is what lets that final biography name the successor.
            _lg = (melt.get("played_character") or {}).get("legacy") or []
            _chain = [{"cid": e.get("character"), "date": e.get("date")}
                      for e in _lg
                      if isinstance(e, dict) and isinstance(e.get("character"), int)]

            # everything above came from the index; the identity test and the write need the
            # record itself, taken from the file as it is now (a biography worker may have
            # written its flags since that read, and an older copy would erase them).
            def _record_death(prev):
                if prev.get("player_death"):
                    return None
                rec = (prev.get("characters") or {}).get(str(cid)) or {}
                cached_name = rec.get("name_zh") or rec.get("name_full") or ""
                dead_name = cl.name_zh(c)
                if cached_name and dead_name and cl.zh(cached_name) != cl.zh(dead_name):
                    return None  # colliding id, not the same person
                prev["player_death"] = {
                    "date": dd.get("date"),
                    "reason": dd.get("reason"),
                    "killer": dd.get("killer"),
                    "kills": dd.get("kills") or [],  # one data source of the assassin chapter
                }
                if _chain:
                    prev["played_legacy"] = _chain
                return cached_name

            cached_name = update_cache_now(path, _record_death)
            if cached_name is None:
                continue
            llm.log(f"  [检测] 前代玩家 {cid} ({cached_name}) 死于 {dd.get('date')}, "
                    f"原因 {dd.get('reason')} — 待生成终传")
            break


def _cross_check_lineage(cfg, melt, current_player):
    """Detect both ways a subject's tenure can end: first a death
    (_cross_check_deaths), then a change of subject that ends the reign while the former
    one lives (abdication, tonsure and retirement, deposition, loss of all land)."""
    _cross_check_deaths(cfg, melt, current_player)
    return _cross_check_reign_ends(cfg, melt, current_player)


# --- A reign ends without a death: the subject changes while the former one lives ---
# A Japanese Buddhist decision ("seek the pure land") makes the character tonsure and abdicate;
# `tgp_renounce_estate_effect` hands the headship and titles to the heir and calls
# `set_player_character`
# (game/common/scripted_effects/10_dlc_tgp_japan_scripted_effects.txt), leaving the former character
# alive, so a trigger chain that only writes player_death on an actual death misses the biography.
# Per-decision special cases are not an option: `set_player_character` appears in dozens of places
# across the game (dynastic rise and fall, usurpation, landless adventurers, nomadic kurultai, great
# holy war land grants, RICE files) and keeps growing, so only the shape is tested: the succession
# chain changed hands while the previous character is still alive.
_REIGN_END_WORD = {
    "tonsured": "剃发退位",      # Buddhist "seek the pure land": add_trait = devoted + give up the estate
    "abdicated": "退隐让位",     # generic "renounce head of house": only adds ep3_renounced_estate
    "landless": "去位转无地",    # lost all land
    # 失去所有土地在RtP以后并不意味着游戏结束，这里换人不合理
    "unknown": "让位",           # abdication without an attributed cause
}


def _lineage_chain(melt):
    """This save's `played_character.legacy` as [(cid, date), ...] in order, the last entry
    being the character currently played."""
    out = []
    for e in ((melt.get("played_character") or {}).get("legacy") or []):
        if not isinstance(e, dict):
            continue
        cid = e.get("character")
        if isinstance(cid, int):
            out.append((cid, e.get("date") or ""))
    return out


def _char_has_trait(melt, c, name):
    """Whether a character entry carries the trait `name`, looked up in the melt's top-level
    `traits_lookup` array."""
    tl = melt.get("traits_lookup") or []
    for t in (c.get("traits") or []):
        if isinstance(t, int) and 0 <= t < len(tl) and tl[t] == name:
            return True
    return False


def _reign_end_kind(melt, c):
    """Nature of an abdication, from save fields only: the `devoted` trait means `tonsured`, only the
    `ep3_renounced_estate` modifier means `abdicated`, no domain left means `landless`, anything else is
    `unknown`. Landlessness cannot be the criterion, since a character may abdicate and keep land, so it
    is only the fallback."""
    if _char_has_trait(melt, c, "devoted"):
        return "tonsured"
    if "ep3_renounced_estate" in cl._char_modifier_names(c):
        return "abdicated"
    if not ((c.get("landed_data") or {}).get("domain") or []):
        return "landless"
    return "unknown"


def _cross_check_reign_ends(cfg, melt, current_player):
    """Record a previous subject whose reign ended without a death as prev["reign_end"], copying the
    succession chain into that cache so its final biography can name the successor; returns how many
    entries were written.

    All criteria come from save fields, never a decision id: this save's played_character.legacy dates
    the succession, the former subject is still in `living` (so it is no death), death wins when the
    subject sits in `dead_unprunable`, and the date must follow the cache's last_date with matching
    names. Absence from `dead_unprunable` proves nothing, since the dead are pruned into
    `characters.dead_prunable`; with no `living` entry either, nothing is written."""
    rows = _lineage_chain(melt)
    if len(rows) < 2:
        return 0
    caches = all_caches(cfg, meta_only=True)
    melt_pt = melt.get("playthrough_id")
    by_cid = {}
    for key, hit in caches.items():
        by_cid.setdefault(key[0], []).append(hit)
    living = cl._living(melt)
    dead_un = cl._dead_unprunable(melt)
    n = 0
    for i in range(len(rows) - 1):
        cid = rows[i][0]
        succ_cid, succ_date = rows[i + 1]
        if cid == current_player or not succ_date:
            continue
        if str(cid) in dead_un:          # inherited by death -> the existing death path
            continue
        c = living.get(str(cid))
        if not isinstance(c, dict):      # "not dead" cannot be confirmed -> write nothing
            continue
        hits = by_cid.get(cid)
        if not hits:
            continue
        hits.sort(key=lambda hv: hv[1].get("playthrough_id") != melt_pt)
        for path, meta in hits:
            prev_pt = meta.get("playthrough_id")
            if melt_pt and prev_pt and str(prev_pt) != str(melt_pt):
                continue
            if meta.get("has_player_death") or meta.get("has_reign_end"):
                continue
            if cl.date_key(succ_date) <= cl.date_key(meta.get("last_date") or "0.0.0"):
                continue
            kind = _reign_end_kind(melt, c)
            succ_c = living.get(str(succ_cid)) or dead_un.get(str(succ_cid)) or {}
            _chain = [{"cid": c_, "date": d_} for c_, d_ in rows]

            # The identity test and the write need the file as it is now: a biography worker
            # may have written its flags since the index was read, and an older copy would
            # erase them (the lost update behind a final biography that never queued).
            def _record_reign_end(prev):
                if prev.get("reign_end") or prev.get("player_death"):
                    return None
                rec = (prev.get("characters") or {}).get(str(cid)) or {}
                cached_name = rec.get("name_zh") or rec.get("name_full") or ""
                now_name = cl.name_zh(c)
                if cached_name and now_name and cl.zh(cached_name) != cl.zh(now_name):
                    return None              # colliding id, not the same person
                prev["reign_end"] = {
                    "date": succ_date,       # successor's date = former subject's end of reign
                    "kind": kind,            # tonsured / abdicated / landless / unknown
                    "alive": True,           # still in this save's living section, so no death
                    "successor": int(succ_cid),
                    "successor_name": cl.name_zh(succ_c) or "",
                    "evidence": "played_character.legacy",
                }
                # copy the succession chain into the previous cache, as on the death path
                prev["played_legacy"] = _chain
                return cached_name

            cached_name = update_cache_now(path, _record_reign_end)
            if cached_name is None:
                continue
            llm.log(f"  [更替] 前代玩家 {cid} ({cached_name}) 在位终于 {succ_date}，"
                    f"非死亡（{_REIGN_END_WORD.get(kind, '让位')}），"
                    f"后任 {succ_cid} — 待生成终传")
            n += 1
            break
    return n


_BIO_LOCK = threading.Lock()
_BIO_PENDING = set()        # queued tasks ((pid, pt), kind, decade), deduplicated; "death"/"decade"
_BIO_INFLIGHT = set()       # tasks currently executing in _bio_worker_loop
_BIO_LAST_TRY = {}          # ((pid, pt), kind, decade) -> time.monotonic() of the last attempt
_BIO_RETRY_SECONDS = 300    # shortest wait before retrying a failed generation
_BIO_WORKER = None
_DECADE_SKIP_LOGGED = set()  # players already logged as "decade complete but dead, skipped"


def _ensure_bio_worker(cfg):
    """Start the background final-biography thread once, shared by watch/continue/scan. Producing a
    biography takes several LLM calls and minutes, so the poll loop never blocks on it."""
    global _BIO_WORKER
    if _BIO_WORKER is None:
        _BIO_WORKER = threading.Thread(target=_bio_worker_loop,
                                       args=(cfg,), daemon=True)
        _BIO_WORKER.start()


def _campaign_caches(cfg, anchor, meta_only=False):
    """Player caches of the campaign anchor belongs to (same playthrough_id) as
    {player_id: cache}; an anchor without a playthrough id returns only itself. Callers
    therefore look at the current campaign's players instead of scanning old campaigns.

    meta_only=True returns the small metadata records of the index instead of the parsed caches
    (v117 丙-2): the queue tests only read those fields, and the biography worker loads whichever
    cache it actually generates from disk."""
    out = {}
    if anchor is None:
        return out
    pt = anchor.get("playthrough_id")
    pid = anchor.get("player_id")
    if not pt:
        if pid is not None:
            out[pid] = anchor
        return out
    for _k, (_path, c) in all_caches(cfg, meta_only=meta_only,
                                     playthrough_id=pt).items():
        if c.get("playthrough_id") == pt:
            out[_k[0]] = c
    return out


def _auto_bio(cfg, caches=None):
    """Queue a final biography for every cache whose subject's tenure ended without one, whether by
    death (player_death) or not (reign_end); returns how many were queued. A failure leaves
    bio_generated unset so the next round retries after a backoff; caches limits the scope."""
    _ensure_bio_worker(cfg)
    if caches is None:
        caches = {k: c for k, (_path, c) in all_caches(cfg, meta_only=True).items()}
    else:
        # A caller may pass {player_id: cache} (int keys, from _campaign_caches), so the
        # keys are normalized to the (player_id, playthrough_id) tuples worker tasks use
        caches = {(k if isinstance(k, tuple) else (k, c.get("playthrough_id"))): c
                  for k, c in caches.items()}
    queued = 0
    now = time.monotonic()
    with _BIO_LOCK:
        for key, cache in caches.items():
            re_end = _reign_end(cache)
            death = cache.get("player_death")
            if not (re_end or death) or cache.get("bio_generated"):
                continue
            if not cfg.get("auto_bio_on_death", True):
                llm.log(f"[待生成] 玩家 {cache.get('player_name')} (id={key[0]}) 位终于 "
                        f"{re_end.get('date') or (death or {}).get('date')}, "
                        f"但 auto_bio_on_death=false, 跳过")
                continue
            qkey = (key, "death", None)
            if qkey in _BIO_PENDING or qkey in _BIO_INFLIGHT:
                continue
            if now - _BIO_LAST_TRY.get(qkey, 0) < _BIO_RETRY_SECONDS:
                continue
            _BIO_PENDING.add(qkey)
            queued += 1
            if re_end:
                llm.log(f"[触发] 玩家 {cache.get('player_name')} (id={key[0]}) 已于 "
                        f"{re_end.get('date')} 在位终结（非死亡), 后任 "
                        f"{re_end.get('successor_name') or re_end.get('successor')} "
                        f"— 排队生成终传")
            else:
                llm.log(f"[触发] 玩家 {cache.get('player_name')} (id={key[0]}) 已死于 "
                        f"{death.get('date')} — 排队生成终传")
    if queued:
        llm.log(f"待生成 {queued} 篇终传")
    return queued


def _completed_decades(cache):
    """Complete decade numbers [1, 2, ...] from the first data year, where decade k spans
    [start + (k-1)*10, start + k*10); the first exists only once the data covers a full 10 years."""
    sources = cache.get("sources") or []
    last = cache.get("last_date")
    if len(sources) < 2 or not last:
        return []
    try:
        start_y = int(str(sources[0]).split(".")[0])
        end_y = int(str(last).split(".")[0])
    except Exception:
        return []
    span = end_y - start_y
    if span < 10:
        return []
    return list(range(1, span // 10 + 1))


def _generated_decades_on_disk(cfg, cache):
    """Decade numbers already generated, read from the decade biography files in the output folder.
    Disk is authoritative because a file name carries its build date and bio_decades can be lost to a
    concurrent write, while files survive a crash and are shared between processes."""
    folder = cache.get("output_folder") or resolve_output_folder(cfg, cache, True)
    out_dir = os.path.join(cfg.get("output_dir", ""), folder)
    pid = cache.get("player_id")
    rec = (cache.get("characters") or {}).get(str(pid)) or {}
    by = str(rec.get("birth") or cache.get("birth") or "").split(".")[0]
    if by.isdigit():
        # birth-year anchor: see _decade_file_pattern (the display name changes with the life)
        pat = re.compile(rf".*\({by}\)_传记_第(\d+)个十年_.*\.md$")
    else:
        pat = re.compile(re.escape(_bio_pname(cache)) + r"_传记_第(\d+)个十年_.*\.md$")
    done = set()
    if os.path.isdir(out_dir):
        for fn in os.listdir(out_dir):
            m = pat.match(fn)
            if m:
                done.add(int(m.group(1)))
    return done


def _auto_decade_bios(cfg, caches=None):
    """Queue decade biographies for living players who completed a new decade; returns how many were
    queued. A decade biography draws on all data so far, so 40 years of rule read 40 years of data, and
    a subject whose tenure ended gets no more because the final biography covers the whole life."""
    _ensure_bio_worker(cfg)
    if caches is None:
        caches = {k: c for k, (_path, c) in all_caches(cfg, meta_only=True).items()}
    else:
        # normalize to (player_id, playthrough_id) tuple keys, as in _auto_bio
        caches = {(k if isinstance(k, tuple) else (k, c.get("playthrough_id"))): c
                  for k, c in caches.items()}
    queued = 0
    now = time.monotonic()
    with _BIO_LOCK:
        for key, cache in caches.items():
            pid = key[0]
            _re_end = _reign_end(cache)
            if cache.get("player_death") or _re_end:
                ds = _completed_decades(cache)
                if ds and key not in _DECADE_SKIP_LOGGED:
                    _DECADE_SKIP_LOGGED.add(key)
                    llm.log(f"  [十年] 玩家 {cache.get('player_name')} (id={pid}) "
                            f"数据已满十年 {ds} 但已终了"
                            f"（{'让位' if _re_end else '已死亡'}), "
                            f"按设计跳过 (终传覆盖一生)")
                continue
            # generated = cache flags plus files on disk, so a concurrently overwritten
            # bio_decades cannot trigger the same decade twice
            done = (set(cache.get("bio_decades") or [])
                    | _generated_decades_on_disk(cfg, cache))
            for k in _completed_decades(cache):
                if k in done:
                    continue
                qkey = (key, "decade", k)
                if qkey in _BIO_PENDING or qkey in _BIO_INFLIGHT:
                    continue
                if now - _BIO_LAST_TRY.get(qkey, 0) < _BIO_RETRY_SECONDS:
                    continue
                _BIO_PENDING.add(qkey)
                queued += 1
                llm.log(f"[触发] 玩家 {cache.get('player_name')} (id={pid}) "
                        f"数据已满第{k}个十年 — 排队生成十年传记")
    if queued:
        llm.log(f"待生成 {queued} 篇十年传记")
    return queued


# --- Plan B freezing & active-lease cold-melt GC (v162) ------------------------

_SESSION_MELTS_LOCK = threading.Lock()
_SESSION_MELTS = {}     # folder -> set of normpath melts created during this watch/continue run
_FREEZE_LOCK = threading.Lock()


def _record_session_melt(folder, mp):
    """Remember a melt created during the current session so auto-GC never touches pre-existing
    cold melts belonging to earlier runs."""
    if not folder or not mp:
        return
    with _SESSION_MELTS_LOCK:
        _SESSION_MELTS.setdefault(folder, set()).add(os.path.normpath(mp))


def _session_melts_of(folder):
    with _SESSION_MELTS_LOCK:
        return set(_SESSION_MELTS.get(folder) or ())


def _date_from_melt_filename(path):
    m = re.search(r"melt_(\d+_\d{2}_\d{2})(?:_p\d+)?\.json(?:\.gz|\.xz)?$",
                  os.path.basename(path or ""))
    if not m:
        return ""
    return ".".join(str(int(x)) for x in m.group(1).split("_"))


def _freeze_ready_bios(cfg, folder, anchor_cache, live_melt=None):
    """Freeze any newly-triggered final or decade biographies of this campaign while `live_melt`
    is still warm in memory, releasing their dependency on historical melts immediately."""
    if not folder or not anchor_cache:
        return 0
    frozen = 0
    caches = _campaign_caches(cfg, anchor_cache, meta_only=True)
    with _FREEZE_LOCK:
        for pid, meta in caches.items():
            pt = meta.get("playthrough_id")
            re_end = _reign_end(meta)
            death = meta.get("player_death")
            # 1) Final biography (death / abdication)
            if (re_end or death) and not meta.get("bio_generated") and cfg.get("auto_bio_on_death", True):
                if not has_pending_bio_packet(cfg, folder, pid, "death"):
                    cpath = find_cache_path(cfg, pid, pt)
                    if cpath:
                        try:
                            full = cl.load_cache(cpath)
                            if freeze_pending_bio(cfg, full, kind="death", continue_mode=True,
                                                  live_melt=live_melt):
                                frozen += 1
                        except Exception as e:
                            llm.log(f"  [冻结失败] 终传 (id={pid}): {e}")
                continue
            # 2) Living player's newly-completed decades
            if re_end or death:
                continue
            done = set(meta.get("bio_decades") or []) | _generated_decades_on_disk(cfg, meta)
            todo = [k for k in _completed_decades(meta)
                    if k not in done and not has_pending_bio_packet(cfg, folder, pid, "decade", k)]
            if not todo:
                continue
            cpath = find_cache_path(cfg, pid, pt)
            if not cpath:
                continue
            try:
                full = cl.load_cache(cpath)
            except Exception:
                continue
            for k in todo:
                try:
                    if freeze_pending_bio(cfg, full, kind="decade", decade=k,
                                          continue_mode=True, live_melt=live_melt):
                        frozen += 1
                except Exception as e:
                    llm.log(f"  [冻结失败] 第{k}个十年 (id={pid}): {e}")
    return frozen


def _queue_pending_bio_packets(cfg, anchor_cache):
    """Re-enqueue any frozen Plan-B packets left on disk from an earlier interrupted run."""
    if not anchor_cache:
        return 0
    folder = anchor_cache.get("output_folder")
    if not folder:
        return 0
    pt = anchor_cache.get("playthrough_id")
    pkts = list_pending_bio_packets(cfg, folder)
    if not pkts:
        return 0
    _ensure_bio_worker(cfg)
    queued = 0
    with _BIO_LOCK:
        for kind, pid, decade, _p in pkts:
            qkey = ((pid, pt), kind, decade)
            if qkey in _BIO_PENDING:
                continue
            _BIO_PENDING.add(qkey)
            queued += 1
    if queued:
        llm.log(f"已恢复 {queued} 份未完成冻结事实包进入成文队列")
    return queued


def _folder_melts(cfg, folder):
    """All melts in one campaign folder as [(path, date)], sorted by date."""
    d = campaign_data_dir(cfg, folder)
    pat = re.compile(r"^melt_(\d+_\d{2}_\d{2})(?:_p\d+)?\.json(?:\.gz|\.xz)?$")
    out = []
    if os.path.isdir(d):
        for fn in os.listdir(d):
            m = pat.match(fn)
            if m:
                dt = ".".join(str(int(x)) for x in m.group(1).split("_"))
                out.append((os.path.join(d, fn), dt))
    out.sort(key=lambda x: cl.date_key(x[1]))
    return out


def pinned_melt_dates(cfg, folder):
    """Set of date keys (`cl.date_key`) whose full melts are still actively needed in `folder`:
    1) the folder's newest melt (merge / manual bio / epilogue);
    2) un-frozen pending final biographies (`last_date` + `tail_melt_candidate`);
    3) un-frozen pending decade biographies (`decade_era_melt` + `tail_melt_candidate`);
    4) melts currently inside the background sidecar queue."""
    melts = _folder_melts(cfg, folder)
    if not melts:
        return set()
    pinned = {cl.date_key(melts[-1][1])}
    with _SIDECAR_LOCK:
        for sp in _SIDECAR_PENDING:
            dt = _date_from_melt_filename(sp)
            if dt:
                pinned.add(cl.date_key(dt))
    # Scan player caches inside this campaign folder
    d = campaign_data_dir(cfg, folder)
    if not os.path.isdir(d):
        return pinned
    for fn in os.listdir(d):
        if not (fn.startswith("player_") and fn.endswith(".json")):
            continue
        p = os.path.join(d, fn)
        meta = cache_meta_of(p) or cl.load_cache(p)
        if not meta or not meta.get("player_id"):
            continue
        pid = meta["player_id"]
        re_end = _reign_end(meta)
        death = meta.get("player_death")
        if (re_end or death) and not meta.get("bio_generated"):
            if not has_pending_bio_packet(cfg, folder, pid, "death"):
                if meta.get("last_date"):
                    pinned.add(cl.date_key(meta["last_date"]))
                p_tail = tail_melt_candidate(cfg, meta)
                dt_t = _date_from_melt_filename(p_tail)
                if dt_t:
                    pinned.add(cl.date_key(dt_t))
        elif not (re_end or death):
            done = set(meta.get("bio_decades") or []) | _generated_decades_on_disk(cfg, meta)
            for k in _completed_decades(meta):
                if k in done or has_pending_bio_packet(cfg, folder, pid, "decade", k):
                    continue
                as_of = _decade_cutoff(meta, k)
                if as_of:
                    _p_era, d_era = decade_era_melt(cfg, meta, as_of)
                    if d_era:
                        pinned.add(cl.date_key(d_era))
                    p_next = tail_melt_candidate(cfg, meta, after=as_of)
                    dt_n = _date_from_melt_filename(p_next)
                    if dt_n:
                        pinned.add(cl.date_key(dt_n))
    return pinned


def _prune_cold_melts(cfg, folder, *, only_paths=None, dry_run=False):
    """Remove unpinned cold full melts in `folder` whose memory sidecar already exists on disk.

    `only_paths` restricts deletion to a specific set of normalized paths (used during watch/continue
    so pre-existing melts from earlier sessions are never touched silently). Returns
    `(candidates_or_deleted_paths, bytes_freed)`."""
    melts = _folder_melts(cfg, folder)
    if len(melts) <= 1:
        return [], 0
    pinned = pinned_melt_dates(cfg, folder)
    allow = {os.path.normpath(p) for p in only_paths} if only_paths is not None else None
    removed = []
    freed = 0
    for mp, dt in melts[:-1]:  # newest melt is always kept
        norm = os.path.normpath(mp)
        if allow is not None and norm not in allow:
            continue
        if cl.date_key(dt) in pinned:
            continue
        # Guard: never delete a full melt until its memory sidecar exists on disk
        if not any(os.path.isfile(p) for p in cl._melt_index_variants(mp)):
            continue
        try:
            sz = os.path.getsize(mp)
        except OSError:
            continue
        if not dry_run:
            try:
                cl.melt_memo_drop(mp)
                os.remove(mp)
            except OSError as e:
                llm.log(f"  [清理失败] {os.path.basename(mp)}: {e}")
                continue
        removed.append(mp)
        freed += sz
    if removed and not dry_run:
        llm.log(f"  [冷档清理] {folder}: 删除 {len(removed)} 份已脱离租约的旧熔件, "
                f"释放 {freed / 1048576:.1f} MiB (边车完整保留)")
    return removed, freed


def step_prune(cfg, folder=None, execute=False):
    """Inspect or delete unpinned cold melts (default dry-run; pass execute=True with `--yes`)."""
    out_dir = cfg.get("output_dir", "")
    folders = []
    if folder:
        folders = [folder]
    elif os.path.isdir(out_dir):
        folders = [fn for fn in sorted(os.listdir(out_dir))
                   if os.path.isdir(os.path.join(out_dir, fn, "data"))]
    total_n = total_bytes = 0
    mode = "执行删除" if execute else "预演 (加 --yes 执行)"
    llm.log(f"冷熔件清理 [{mode}]: 扫描 {len(folders)} 个战役目录")
    for f in folders:
        paths, freed = _prune_cold_melts(cfg, f, only_paths=None, dry_run=not execute)
        total_n += len(paths)
        total_bytes += freed
        if paths:
            llm.log(f"  {f}: {'已删' if execute else '可删'} {len(paths)} 份, "
                    f"{freed / (1 << 30):.2f} GiB (最新档与未冻结任务受保护, 边车全留)")
        else:
            llm.log(f"  {f}: 无可清理熔件")
    llm.log(f"合计: {'已删' if execute else '可删'} {total_n} 份, "
            f"{total_bytes / (1 << 30):.2f} GiB")
    return total_n, total_bytes


def _bio_worker_loop(cfg):
    """Background loop: take a queued task (final or decade biography), render from its frozen
    Plan-B packet when available (zero melt reads), else freeze/generate directly, then set flags."""
    while True:
        key = None
        with _BIO_LOCK:
            # A death task goes first: its cache is the one most likely to be rewritten
            # meanwhile (a decade task finishing now would delay the final biography), and
            # the queue is a set, so the order would otherwise be arbitrary.
            pending = sorted(_BIO_PENDING, key=lambda k: 0 if k[1] == "death" else 1)
            if pending:
                key = pending[0]
                _BIO_PENDING.discard(key)
                _BIO_INFLIGHT.add(key)
        if key is None:
            time.sleep(2)
            continue
        pkey, kind, decade = key
        pid, pt = pkey
        failed = False
        try:
            path = find_cache_path(cfg, pid, pt)
            if not path:
                llm.log(f"  [传记] 跳过 {kind} 任务 (id={pid}): 找不到该战役的缓存文件")
                continue
            cache = cl.load_cache(path)
            folder = cache.get("output_folder") or ""
            pkt_path = bio_packet_path(cfg, folder, pid, kind, decade) if folder else ""
            if kind == "death":
                death = cache.get("player_death")
                re_end = _reign_end(cache)
                if not (death or re_end):
                    llm.log(f"  [传记] 跳过终传 (id={pid}): 缓存里没有 player_death / reign_end")
                    continue
                if cache.get("bio_generated"):
                    llm.log(f"  [传记] 跳过终传 (id={pid}): 终传已生成")
                    if pkt_path and os.path.isfile(pkt_path):
                        try:
                            os.remove(pkt_path)
                        except OSError:
                            pass
                    continue
                if pkt_path and os.path.isfile(pkt_path):
                    out = render_pending_bio(cfg, cache, pkt_path)
                else:
                    # Freeze first (releases melt pin as soon as packet lands), then render
                    fpkt = freeze_pending_bio(cfg, cache, kind="death", continue_mode=True)
                    if fpkt and os.path.isfile(fpkt):
                        if folder and not cfg.get("keep_cold_melts", False):
                            _prune_cold_melts(cfg, folder, only_paths=_session_melts_of(folder))
                        out = render_pending_bio(cfg, cache, fpkt)
                    else:
                        out = generate_bio(cfg, cache, continue_mode=True)
                if out:
                    out_path, _ = out
                    def _mark_final(cur):
                        if cur.get("bio_generated"):
                            return None
                        cur["bio_generated"] = True
                        return True
                    update_cache_now(path, _mark_final)
                    llm.log(f"终传已生成: {out_path}")
                else:
                    failed = True        # no melt to render: wait out the retry backoff
            elif kind == "decade":
                if cache.get("player_death") or _reign_end(cache):
                    llm.log(f"  [传记] 跳过第{decade}个十年 (id={pid}): 传主已终了，终传覆盖一生")
                    if pkt_path and os.path.isfile(pkt_path):
                        try:
                            os.remove(pkt_path)
                        except OSError:
                            pass
                    continue  # tenure ended (death or abdication): the final biography covers it
                if (decade in (cache.get("bio_decades") or [])
                        or decade in _generated_decades_on_disk(cfg, cache)):
                    llm.log(f"  [传记] 跳过第{decade}个十年 (id={pid}): 该十年已生成")
                    if pkt_path and os.path.isfile(pkt_path):
                        try:
                            os.remove(pkt_path)
                        except OSError:
                            pass
                    continue  # the decade file or flag already exists, so do not generate again
                if pkt_path and os.path.isfile(pkt_path):
                    out = render_pending_bio(cfg, cache, pkt_path)
                else:
                    fpkt = freeze_pending_bio(cfg, cache, kind="decade", decade=decade,
                                              continue_mode=True)
                    if fpkt and os.path.isfile(fpkt):
                        if folder and not cfg.get("keep_cold_melts", False):
                            _prune_cold_melts(cfg, folder, only_paths=_session_melts_of(folder))
                        out = render_pending_bio(cfg, cache, fpkt)
                    else:
                        out = generate_bio(cfg, cache, decade=decade, continue_mode=True)
                if out:
                    out_path, _ = out

                    def _mark_decade(cur):
                        done = cur.setdefault("bio_decades", [])
                        if decade in done:
                            return None
                        done.append(decade)
                        return True
                    update_cache_now(path, _mark_decade)
                    llm.log(f"十年传记已生成 (第{decade}个十年): {out_path}")
                else:
                    failed = True        # no melt to render: wait out the retry backoff
        except Exception as e:
            failed = True
            _tb = traceback.format_exc().strip().split("\n")
            llm.log(f"传记生成失败 (将重试): {e}"
                    + (f" | {_tb[-2].strip()} @ {_tb[-3].strip()}"
                       if len(_tb) >= 3 else ""))
        finally:
            cl.clear_dyn_caches()
            with _BIO_LOCK:
                _BIO_INFLIGHT.discard(key)
                if failed:
                    _BIO_LAST_TRY[key] = time.monotonic()


# --- watch / continue / scan ---------------------------------------------------

def _cleanup_tmp_melts(cfg):
    """Delete leftovers of an abnormal exit: temp melts (.tmp_melt_*.json) and the partial archives of
    an interrupted compaction (melt_*.json.xz.tmp, .gz.tmp, .mig.tmp), which would fake progress."""
    dirs = []
    data_dir = cfg.get("data_dir", "")
    if os.path.isdir(data_dir):
        dirs.append(data_dir)
    out_dir = cfg.get("output_dir", "")
    if os.path.isdir(out_dir):
        for folder in os.listdir(out_dir):
            d = os.path.join(out_dir, folder, "data")
            if os.path.isdir(d):
                dirs.append(d)
    n = 0
    for d in dirs:
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for fn in names:
            low = fn.lower()
            if not ((fn.startswith(".tmp_melt_") and fn.endswith(".json"))
                    or low.endswith(".xz.tmp")
                    or low.endswith(".gz.tmp")
                    or low.endswith(".mig.tmp")):
                continue
            try:
                os.remove(os.path.join(d, fn))
                n += 1
            except OSError:
                pass
    if n:
        llm.log(f"清理残留临时熔件 {n} 份")


def _newest_save(save_dir):
    """The save with the newest mtime, or None. Only it is read: autosave_1/2 are older copies rotated
    out of autosave.ck3 and cannot hold independent new data."""
    saves = scan_saves(save_dir)
    return max(saves, key=lambda s: s["mtime"]) if saves else None


def _wait_save_stable(path, seconds=2.0, attempts=4):
    """Wait until the save file's size and mtime are unchanged across consecutive checks, so
    that melting never starts while the game is still writing and a half-written save is
    never read."""
    try:
        prev = None
        for _ in range(attempts):
            st = os.stat(path)
            sig = (st.st_size, st.st_mtime_ns)
            if prev is not None and sig == prev:
                return True
            prev = sig
            time.sleep(seconds)
    except OSError:
        return False
    return False


def step_watch(cfg, continue_mode=False):
    """watch/continue: take the startup moment as the baseline and process only later saves.

    continue first catches up on the current campaign's newer saves; watch monitors straight away, and
    without a cache the first new save establishes the campaign. Each round handles only the save with
    the newest mtime, because rotated copies such as autosave_1/2 merely repeat autosave.ck3, and waits
    for the file to be stable (_wait_save_stable) before melting. Dedup works by file (the last seen
    mtime) and by date, where the same date may reappear after the player changes; _process_save skips
    a date that is already among the cache's sources in continue mode. A failure never stops the loop
    and the next round retries, and pending final biographies are checked every round in the background
    thread."""
    global _WATCH_SESSION, _LOW_PRIORITY_SUBPROCESS
    _LOW_PRIORITY_SUBPROCESS = True
    _lower_background_priority()
    # Watch/continue keeps at most 1 hot melt in RAM (frozen bio packets decouple background LLM
    # rendering from historical melts), avoiding 2-3 concurrent parsed melts in memory.
    cl.set_melt_memo_max(1)
    # watch opens a new save period and always creates a folder; continue reuses one and
    # keeps the per-run session folder disabled
    _WATCH_SESSION["active"] = not continue_mode
    _WATCH_SESSION["folder"] = None
    _WATCH_SESSION["player_key"] = None
    save_dir = cfg.get("save_dir", "")
    # The baseline is taken first: startup work below can take minutes, and a save written meanwhile
    # still counts as new; taking it later would skip those saves forever.
    baseline = max((s["mtime"] for s in scan_saves(save_dir)), default=0)
    _cleanup_tmp_melts(cfg)
    # Startup performs no localization check and rebuilds no table: tables are built by hand
    # (build-tables), and an outdated one only prints a line when loaded lazily. The baseline order is
    # unchanged (baseline first) so saves written during startup are not missed.
    # Background xz compaction runs only in debug/retention mode (`keep_cold_melts=True`).
    # In default production mode (v162 Plan B), newly-cooled melts are pruned once their sidecar
    # exists and pending bio packets are frozen, eliminating the 40s/melt GIL bottleneck.
    if not continue_mode and cfg.get("keep_cold_melts", False):
        _ensure_compact_worker(cfg)
    llm.log("监控存档中 (只处理本程序启动后保存的新存档)...")
    llm.log(f"基准时间: {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(baseline))} "
            f"— 更早的老存档一律不读、不记录")
    # The continue session anchor is resolved once at startup and then follows the player of a newly
    # merged save (succession or new game), instead of a global recomputation every round that could
    # drift to an old campaign.
    continue_anchor = None
    if continue_mode:
        pid, cache = active_cache(cfg)
        if cache:
            llm.log(f"续传模式: 继续战役 {cache.get('player_name')} (id={pid}, "
                    f"家族={cache.get('house_name')}, 最后存档={cache.get('last_date')})")
            n = _catchup(cfg, cache, continue_mode=True)
            if n:
                llm.log(f"补录完成: 并入 {n} 个新档")
            else:
                llm.log("补录完成: 当前战役无新档")
            continue_anchor = cache_meta_fields(cache)
            cache = None
        else:
            llm.log("续传模式: 暂无缓存, 等同 watch (首个新存档建立战役)")
        if cfg.get("keep_cold_melts", False):
            _ensure_compact_worker(cfg)
    # Startup check: continue uses the current campaign's cache; watch has no campaign yet and
    # waits until the first new save establishes one.
    if continue_anchor:
        _queue_pending_bio_packets(cfg, continue_anchor)
        _auto_bio(cfg, _campaign_caches(cfg, continue_anchor, meta_only=True))
        _auto_decade_bios(cfg, _campaign_caches(cfg, continue_anchor, meta_only=True))
    # Monitoring loop: newest save only, session dedup, wait for a stable file, and checks
    # scoped to the current campaign
    interval = max(5, int(cfg.get("poll_interval_seconds", 30)))
    max_interval = max(interval, int(cfg.get("poll_max_interval_seconds", 60)))
    last_mtime = None      # mtime of the last processed file, so one file is not handled twice
    last_date = None       # last processed date: a re-save or rotated copy of it is not merged again
    last_player = None     # player of the last processed save; a change means a new game, where the
                           # same date may legitimately reappear
    watch_anchor = None    # watch mode: cache built by the first new save; later rounds check only
                           # that campaign
    idle_rounds = 0        # consecutive rounds with no new save; only the first idle round prints
                           # to the console, later idle rounds go to the log file only
    while True:
        try:
            s = _newest_save(save_dir)
            processed = 0
            processed_player = None
            processed_pt = None
            if s is not None and s["mtime"] > baseline and s["mtime"] != last_mtime:
                nm = player_char_name(s.get("player"))
                if nm and last_player is not None and nm != last_player:
                    last_player = nm
                    last_date = None  # new game or new player: the same date may appear again
                if s["date"] == last_date:
                    llm.log(f"[{time.strftime('%H:%M:%S')}] "
                            f"{os.path.basename(s['path'])} ({s['date']}) 日期未变, 跳过 (避免重复)")
                    last_mtime = s["mtime"]
                else:
                    if not _wait_save_stable(s["path"]):
                        llm.log(f"[{time.strftime('%H:%M:%S')}] "
                                f"{os.path.basename(s['path'])} 仍在写入, 稍后重新检测...")
                        time.sleep(5)
                        continue
                    llm.log(f"[{time.strftime('%H:%M:%S')}] 检测到新存档: "
                            f"{os.path.basename(s['path'])} ({s['date']})")
                    try:
                        ret = _process_save(cfg, s, continue_mode=continue_mode)
                        if ret:
                            processed += 1
                            processed_player, processed_pt = ret
                        # Processing finished (merged, or judged duplicate), so remember this file and
                        # date; a failure advances nothing and is retried next round
                        last_mtime = s["mtime"]
                        last_date = s["date"]
                        if nm:
                            last_player = nm
                    except Exception as e:
                        llm.log(f"  处理失败, 下轮重试: {os.path.basename(s['path'])}: {e}")
            if processed:
                llm.log(f"并入 {processed} 个新档")
                idle_rounds = 0
            else:
                # Print only the first idle round to the console; later idle rounds stay in
                # journal.log so an unattended console never fills with idle heartbeats
                idle_rounds += 1
                msg = f"无新存档 (已空转 {idle_rounds} 轮)"
                if idle_rounds == 1:
                    llm.log(msg)
                else:
                    llm.log(msg, detail=True)
            # Checks look at the current campaign only: the anchor fixed at startup for continue
            # (following the player of a newly merged save so a succession is not missed), the new
            # saves' campaign for watch. Old campaigns' caches are never scanned.
            anchor = None
            if continue_mode:
                if processed_player:
                    # load filtered by campaign: player ids are reused across campaigns
                    p = find_cache_path(cfg, processed_player, processed_pt)
                    if p:
                        continue_anchor = cache_meta_of(p) or cl.load_cache(p, include_history=False)
                anchor = continue_anchor
            elif processed_player:
                p = find_cache_path(cfg, processed_player, processed_pt)
                if p:
                    watch_anchor = cache_meta_of(p) or cl.load_cache(p, include_history=False)
                anchor = watch_anchor
            else:
                anchor = watch_anchor
            if anchor:
                caches = _campaign_caches(cfg, anchor, meta_only=True)
                _auto_bio(cfg, caches)  # every round checks pending final biographies of this campaign
                _auto_decade_bios(cfg, caches)  # every round checks pending decade biographies
        except Exception as e:
            llm.log(f"扫描异常: {e}")
        # Smooth idle backoff: keep base interval on active/first-idle rounds, back off up to
        # poll_max_interval_seconds when idle so late-game polling doesn't spin unnecessarily.
        sleep_sec = interval if idle_rounds <= 2 else min(max_interval, interval * (2 ** min(idle_rounds - 2, 3)))
        time.sleep(sleep_sec)


def step_scan(cfg):
    """One catch-up pass: only current-campaign saves dated after the cache and written after
    the cache file. A save whose envelope character name disagrees is skipped without melting,
    and no other campaign is read."""
    _cleanup_tmp_melts(cfg)
    pid, cache = active_cache(cfg)
    if not cache:
        llm.log("暂无玩家缓存 — 请先运行 watch (新档) 或 continue (旧档) 建立素材库")
        return
    llm.log(f"当前战役: {cache.get('player_name')} (id={pid}, 家族={cache.get('house_name')}, "
            f"最后存档={cache.get('last_date')})")
    n = _catchup(cfg, cache, continue_mode=True)
    _auto_bio(cfg, _campaign_caches(cfg, cache, meta_only=True))
    _auto_decade_bios(cfg, _campaign_caches(cfg, cache, meta_only=True))
    llm.log(f"补录完成: 处理 {n} 个新档")


# --- Other commands ------------------------------------------------------------

def step_status(cfg):
    caches = all_caches(cfg, meta_only=True)
    if not caches:
        llm.log("暂无玩家缓存 (运行 watch 或 continue 建立素材库)")
        return
    for key in sorted(caches, key=lambda k: (k[0], str(k[1]))):
        path, _meta = caches[key]
        cache = cl.load_cache(path, fresh=True)
        n_mem = sum(len(c.get("memories") or []) for c in cache["characters"].values())
        death = cache.get("player_death")
        dstr = (f"已死于 {death.get('date')} ({death.get('reason')})"
                + (" [终传已生成]" if cache.get("bio_generated") else " [待生成终传]")
                if death else "在世")
        house = cache.get("house_name") or "(家族未定)"
        pt = cache.get("playthrough_id") or "—"
        print(f"玩家 {key[0]}: {cache.get('player_name')} (战役 {pt})")
        print(f"  家族: {house} | 来源档: {cache.get('sources')} | 最后日期: {cache.get('last_date')}")
        print(f"  相关人物: {len(cache['characters'])} | 累计记忆: {n_mem} | 状态: {dstr}")
        print()


def step_bio(cfg, player_id=None, decade=None):
    """Generate a biography by hand; player_id defaults to the current campaign's player and a non-empty
    decade selects that decade biography instead. Several caches sharing one id prefer the current
    campaign's playthrough_id and otherwise the newest last_date, which the log reports."""
    caches = all_caches(cfg, meta_only=True)
    if not caches:
        llm.log("暂无玩家缓存 (先运行 watch/continue)")
        return None
    if player_id is None:
        player_id, _ = active_cache(cfg)
    if player_id is None:
        return None
    cands = {k: v for k, v in caches.items() if k[0] == player_id}
    if not cands:
        llm.log(f"玩家 {player_id} 无缓存")
        return None
    if len(cands) == 1:
        key = next(iter(cands))
    else:
        # one id across campaigns: prefer the current campaign (active_cache reads the newest save)
        act_pid, act = active_cache(cfg)
        act_pt = act.get("playthrough_id") if act else None
        key = next((k for k in cands if k[1] == act_pt), None)
        if key is None:
            key = max(cands, key=lambda k: cl.date_key(
                cands[k][1].get("last_date") or ""))
            llm.log(f"玩家 {player_id} 存在多战役缓存且未匹配当前战役, "
                    f"取 {cands[key][1].get('player_name')} "
                    f"(last={cands[key][1].get('last_date')})")
    path, _meta = cands[key]
    cache = cl.load_cache(path)
    llm.log(f"生成传记: {cache.get('player_name')} (id={player_id}, "
            f"战役={cache.get('playthrough_id')})")
    out_path, _ = generate_bio(cfg, cache, force=True, decade=decade)
    return out_path


def _iter_melts(cfg):
    """Walk every melt as (campaign folder, absolute path, date), sorted by date. `.json`,
    `.json.gz` and `.json.xz` are recognized."""
    pat = re.compile(r"melt_(\d+_\d{2}_\d{2})(?:_p\d+)?\.json(?:\.gz|\.xz)?$")
    out = []
    out_dir = cfg.get("output_dir", "")
    if os.path.isdir(out_dir):
        for folder in sorted(os.listdir(out_dir)):
            d = os.path.join(out_dir, folder, "data")
            if not os.path.isdir(d):
                continue
            for fn in os.listdir(d):
                m = pat.match(fn)
                if m:
                    out.append((folder, os.path.join(d, fn),
                                ".".join(str(int(x)) for x in m.group(1).split("_"))))
    out.sort(key=lambda x: cl.date_key(x[2]))
    return out


def step_rebuild_cache(cfg):
    """Rebuild caches from the melts in the campaign folders, one per player and session folder, into
    output/<house>/data/. Melts of one player in different session folders are rebuilt independently,
    so nothing is stitched across sessions."""
    melts = _iter_melts(cfg)
    if not melts:
        llm.log("未找到 melt 文件 (战役文件夹 data/)")
        return
    llm.log(f"重建缓存: {len(melts)} 份 melt")
    built = {}  # player_id -> (folder, cache); another session folder starts a new cache
    for folder, path, date in melts:
        melt = cl.load_melt(path)
        player_id = cl.find_player(melt)
        if player_id is None:
            llm.log(f"  {date}: 无玩家, 跳过")
            continue
        ent = built.get(player_id)
        # The melt's campaign folder decides; another folder for the same player is another
        # session, rebuilt from that folder's melts only.
        if ent is None or ent[0] != folder:
            prev = cl.load_cache(os.path.join(
                cfg.get("output_dir", ""), folder, "data",
                f"player_{player_id}.json"))
            cache = cl.new_cache()
            if prev.get("player_death"):
                cache["player_death"] = prev["player_death"]
            if prev.get("reign_end"):        # an abdication record must not be lost
                cache["reign_end"] = prev["reign_end"]
            if prev.get("bio_generated"):
                cache["bio_generated"] = prev["bio_generated"]
            if prev.get("bio_decades"):
                cache["bio_decades"] = prev["bio_decades"]  # keep the decade flags
            if prev.get("playthrough_id"):
                cache["playthrough_id"] = prev["playthrough_id"]
            built[player_id] = (folder, cache)
        else:
            cache = ent[1]
        cl.extract_snapshot(cache, melt, date)
        _ingest_market_prices(cfg, folder, melt, "merge")
        cache["output_folder"] = folder
        path_out = session_data_path(cfg, cache, folder)
        _recover_dead_memories(cfg, cache)
        cl.save_cache(cache, path_out)
        llm.log(f"  {date}: 玩家 {player_id} → {path_out} "
                f"(相关人物 {len(cache['characters'])})")


def step_demo_death(cfg):
    """Simulate the subject's death to exercise the automatic final-biography path."""
    pid, cache = active_cache(cfg)
    if not cache:
        llm.log("暂无玩家缓存")
        return
    import copy
    demo = json.loads(json.dumps(cache))
    demo["player_death"] = {
        "date": "869.12.31",
        "reason": "death_old_age",
        "killer": None,
    }
    demo["bio_generated"] = False
    llm.log(f"== 演示: 模拟玩家 {demo.get('player_name')} (id={pid}) 死亡 ==")
    house, fname = output_paths(cfg, demo)
    out_path = os.path.join(cfg.get("output_dir", ""), house, f"demo_{fname}")
    md, facts, articles = bio.generate_biography(demo, load_latest_melt(cfg, cache),
                                                 cfg, out_path=out_path)
    llm.log(f"已生成演示终传: {out_path}")
    print()
    print("\n".join(md.splitlines()[:6]))


# --- Main entry points ---------------------------------------------------------

def step_index_melts(cfg):
    """Pre-build the memory archive sidecar (melt_<date>_idx.json) of every melt. Backfill prefers the
    archive and loads a full 160 MB melt only once when it is missing, so this fills in historical melts
    after an upgrade and can be rerun for new ones."""
    melts = _iter_melts(cfg)
    if not melts:
        llm.log("未找到 melt 文件 (战役文件夹 data/ 或根 data/)")
        return
    llm.log(f"预建记忆归档: {len(melts)} 份熔件")
    built = skipped = failed = 0
    for _folder, path, date in melts:
        idx_path = cl.melt_index_path(path)
        # the sidecar may already be archived, so both suffixes count as present
        if any(os.path.isfile(p) for p in cl._melt_index_variants(path)):
            skipped += 1
            continue
        t0 = time.time()
        try:
            melt = cl.load_melt(path)
        except Exception as e:
            llm.log(f"  {date}: 加载失败 {e}")
            failed += 1
            continue
        try:
            cl.save_melt_index(path, melt)
        except Exception as e:
            llm.log(f"  {date}: 归档失败 {e}")
            failed += 1
            continue
        built += 1
        llm.log(f"  {date}: 归档完成 ({time.time() - t0:.0f}s)")
    llm.log(f"归档完成: 新建 {built} 份, 已有 {skipped} 份, 失败 {failed} 份")


# Archiving CPU budget (v117 丙-5): preset 3 compresses a melt in roughly a third of preset 6's time
# for a few percent more bytes, and the background archiver shares CPU and disk with the merge loop.
# config.compact_lzma_preset overrides it; a manual `compact` run uses the same value.
_LZMA_PRESET = 3
# The background archiver works on the campaign being played only, and on at most this many of its
# newest melts per pass, so those older campaigns' archives no longer load the machine for 20-35 min.
_COMPACT_BG_MELTS = 3


def _compress_file(path, codec="xz", out_path=None, preset=None):
    """Archive a cold melt or sidecar: atomic write plus a round-trip sha1 check, deleting the source
    only on success; a path already ending in `.gz`/`.xz` comes back as is unless it is migrated.

    The default codec xz (lzma preset `_LZMA_PRESET`) shrinks a 244 MiB melt from 37.1 MB with gzip to
    22.8 MB at preset 6, which costs 46 s to compress and 1.22 s to decompress. The round-trip check is
    not optional, because these melts are the only copy of 60 years of saves: a mismatch removes the
    partial file and raises."""
    p = str(path)
    low = p.lower()
    if out_path is None:
        if low.endswith((".gz", ".xz")):
            return p
        out_path = p + (".xz" if codec == "xz" else ".gz")
    out = str(out_path)
    if os.path.isfile(out):
        return out
    tmp = out + ".tmp"
    use_xz = str(codec).lower() == "xz"
    lvl = _LZMA_PRESET if preset is None else int(preset)
    h_in = hashlib.sha1()
    try:
        with open(p, "rb") as fi:
            opener = (lzma.open(tmp, "wb", preset=lvl) if use_xz
                      else gzip.open(tmp, "wb", compresslevel=6))
            with opener as fo:
                while True:
                    buf = fi.read(8 << 20)
                    if not buf:
                        break
                    h_in.update(buf)
                    fo.write(buf)
        h_out = hashlib.sha1()
        creader = (lzma.open(tmp, "rb") if use_xz else gzip.open(tmp, "rb"))
        with creader as fc:
            while True:
                buf = fc.read(8 << 20)
                if not buf:
                    break
                h_out.update(buf)
        if h_in.digest() != h_out.digest():
            raise RuntimeError("往返 sha1 不一致")
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    os.replace(tmp, out)
    cl.melt_memo_drop(p)   # the source is archived, so drop its stale memo entry
    return out


def _recompress_file(path, codec="xz", preset=None):
    """Archive a cold file or sidecar in the target format for the codec migration and delete the source
    on success: plaintext is compressed directly, a `.gz` file is decompressed to a temporary plaintext
    and compressed to `.xz`, and a file already in the target format comes back as is."""
    p = str(path)
    low = p.lower()
    want = ".xz" if str(codec).lower() == "xz" else ".gz"
    if low.endswith(want):
        return p
    if low.endswith(".xz") and want == ".gz":
        # Upgrading only: `compact --gz` touches plaintext and never inflates an existing .xz.
        return p
    if not low.endswith((".gz", ".xz")):
        out = _compress_file(p, codec, preset=preset)
        if out != p:
            try:
                os.remove(p)
            except OSError:
                pass
        return out
    out = cl.melt_stem(p) + want
    if os.path.isfile(out):
        return out
    tmp_plain = p + ".mig.tmp"
    reader = lzma.open(p, "rb") if low.endswith(".xz") else gzip.open(p, "rb")
    try:
        with reader as fi, open(tmp_plain, "wb") as fo:
            shutil.copyfileobj(fi, fo, 8 << 20)
        got = _compress_file(tmp_plain, codec, out_path=out, preset=preset)
    finally:
        try:
            os.remove(tmp_plain)
        except OSError:
            pass
    if got == out:
        cl.melt_memo_drop(p)   # drop the stale memo entry before removing the source
        try:
            os.remove(p)
        except OSError:
            pass
    return got


def _compact_keep_paths(cfg):
    """Melt paths that stay plaintext: the newest melt of every campaign folder. Every merge and
    biography generation reads it, so plaintext saves a decompression, while older melts are read only
    by backfill, catch-up and verification."""
    keep = set()
    by_folder = {}
    for folder, path, date in _iter_melts(cfg):
        by_folder.setdefault(folder or "", []).append((cl.date_key(date), path))
    for _f, items in by_folder.items():
        keep.add(max(items)[1])
    return keep


def _compact_scope(melts, scope):
    """Melt list of one archiving pass.

    `current` narrows the sweep to the campaign of the newest melt — the one being played — and to its
    newest `_COMPACT_BG_MELTS` melts, so the background archiver stays off the other campaigns' files
    instead of loading the machine for 20-35 minutes. `all` keeps the full sweep a manual
    `compact` run wants."""
    if scope != "current" or not melts:
        return melts
    folder = melts[-1][0]          # _iter_melts is sorted by date, so the last one is the newest
    mine = [t for t in melts if t[0] == folder]
    return mine[-_COMPACT_BG_MELTS:]


def step_compact(cfg, codec=None, quiet_if_idle=True, scope="all"):
    """Archive cold melts and memory archive sidecars; safe to run repeatedly.

    quiet_if_idle keeps the console silent when there is nothing to do. `scope="current"` restricts the
    pass to the campaign being played (see `_compact_scope`); the manual command uses "all". The codec
    defaults to xz (lzma preset `_LZMA_PRESET` or config.compact_lzma_preset), overridable through
    config.compact_codec or `compact --gz`; existing `.gz` archives are recompressed to `.xz` and files
    already in the target format are skipped, while every reader accepts all three suffixes. Returns
    (files archived, bytes freed)."""
    codec = (codec or cfg.get("compact_codec") or "xz").lower()
    preset = cfg.get("compact_lzma_preset")
    want = ".xz" if codec == "xz" else ".gz"
    melts = _compact_scope(_iter_melts(cfg), scope)
    if not melts:
        llm.log("未找到 melt 文件, 无需归档")
        return 0, 0
    keep = _compact_keep_paths(cfg)
    targets = []
    for _folder, path, _date in melts:
        if path not in keep:
            targets.append(path)
        idx = None
        for cand in cl._melt_index_variants(path):
            if os.path.isfile(cand):
                idx = cand
                break
        if idx:
            targets.append(idx)
    done = freed = 0
    # Only pending items are numbered, so the counter never exceeds the total; with nothing to do a
    # manual `compact` asks for one confirming line while the log file always gets a detail line.
    todo = [p for p in targets if not p.lower().endswith(want)]
    if not todo:
        llm.log(f"冷熔件归档 ({codec}): 无需归档 "
                f"(共 {len(targets)} 份已达标或为最新一份)", detail=quiet_if_idle)
        return 0, 0
    llm.log(f"冷熔件归档 ({codec}): 待处理 {len(todo)} 份 "
            f"(已 {want} 的跳过; 最新熔件保持明文)")
    for k, p in enumerate(todo, 1):
        try:
            before = os.path.getsize(p)
            out = _recompress_file(p, codec, preset=preset)
        except Exception as e:
            llm.log(f"  [归档失败] {os.path.basename(p)}: {e}")
            continue
        if out == p:
            continue
        after = os.path.getsize(out)
        done += 1
        freed += max(0, before - after)
        llm.log(f"  [{k}/{len(todo)}] {os.path.basename(out)} "
                f"{before / 1048576:.1f} → {after / 1048576:.1f} MiB "
                f"({after / before * 100:.0f}%)", detail=True)
    llm.log(f"冷熔件归档 ({codec}): {done} 份, 释放 {freed / (1 << 30):.2f} GB "
            f"(最新熔件保持明文, 读取口三种后缀皆认)")
    return done, freed


_COMPACT_THREAD = None


# Memory archive sidecar queue (v117 丙-4): one melt at a time, one worker thread.
_SIDECAR_QUEUE = queue.Queue(maxsize=1)
_SIDECAR_PENDING = set()
_SIDECAR_LOCK = threading.Lock()
_SIDECAR_THREAD = None


def _compact_loop(cfg):
    """Background archiving thread: one pass at startup, then one every 10 minutes, since the
    previous newest melt turns cold once a newer save is merged. The pass stays on the campaign being
    played, so it never competes with the merge loop across every old campaign."""
    while True:
        try:
            step_compact(cfg, scope="current")
        except Exception as e:
            llm.log(f"  [归档] 失败: {e}")
        time.sleep(600)


def _ensure_compact_worker(cfg):
    """Start the background archiving thread once, shared by watch/continue and never blocking
    the poll loop."""
    global _COMPACT_THREAD
    if _COMPACT_THREAD is not None:
        return
    _COMPACT_THREAD = threading.Thread(target=_compact_loop, args=(cfg,), daemon=True)
    _COMPACT_THREAD.start()


def _log_loc_source(cfg):
    """Read-only check reporting the localization source (game directory, enabled mods, fingerprint) and
    how the three derived tables (localization, trait display names, trait tracks) compare with it, so
    `status` shows the state at a glance. Nothing is rebuilt here."""
    try:
        import localization as loc
        rep = loc.inspect_source_tables(cfg)
        fp = (rep.get("fingerprints") or {}).get("loc") or {}
        llm.log(f"本地化来源: 游戏 {fp.get('game') or '(未找到)'}, "
                f"启用 Mod {len(fp.get('mods') or [])} 个, "
                f"来源指纹 {str(fp.get('hash'))[:12]}")
        llm.log("本地化自检 (只读): " + "、".join(
            f"{r['name']}{loc.state_text(r['state'])}"
            for r in rep.get("rows") or []) + "。")
    except Exception as e:
        llm.log(f"本地化来源检查失败: {e}")


def _ensure_source_tables(cfg):
    """Fingerprint self-check with rebuild-on-demand, no longer called from the startup path and kept for
    manual use; tables are built through `pipeline.py build-tables` instead."""
    try:
        import localization as loc
        return loc.ensure_source_tables(cfg)
    except Exception as e:
        llm.log(f"本地化自检失败 ({e}) —— 沿用现有表, 程序继续。")
        return None


# --- Manual table building (startup neither checks nor rebuilds any table) ------
# Derived tables (game/mod files -> data/*.json) are rebuilt in full with force here; manual tables
# (maintained by hand, no builder, gone once deleted) are only checked for existence.
# force always writes and only an empty result is refused, because a manual command means the rebuild
# is wanted: a smaller table from a disabled mod must still be written. Old row counts are printed for
# comparison only.
_MANUAL_TABLES = (
    ("宗族名(手工维护·无构建器)", "patronym_rules.json"),
)


def _table_builders():
    """Every game/mod derived table as (display name, current path, builder, writer)."""
    import localization as loc
    import flavorization as fl
    return [
        ("本地化总表", loc._localization_path, loc.build_localization_table,
         lambda cfg, d: loc.save_localization_table(
             cfg, d[0] if isinstance(d, tuple) else d,
             d[1] if isinstance(d, tuple) else None,
             fingerprint=loc.source_fingerprint(cfg))),
        ("特质显示名表", loc._trait_names_path, loc.build_trait_names, loc.save_trait_names),
        ("特质轨道表", loc._trait_tracks_path, loc.build_trait_tracks, loc.save_trait_tracks),
        ("宫廷职位变体", loc._court_positions_path, loc.build_court_positions,
         loc.save_court_positions),
        ("议会任务→席位", loc._council_tasks_path, loc.build_council_tasks,
         loc.save_council_tasks),
        ("议会席位名链", loc._council_names_path, loc.build_council_names,
         loc.save_council_names),
        ("主教称谓臂表", loc._bishop_titles_path, loc.build_bishop_titles,
         loc.save_bishop_titles),
        # theocracy title arms from custom localization (GetActualDuke/CountTheocracyTitle)
        ("神权官称臂表", loc._custom_loc_path, loc.build_theocracy_titles,
         loc.save_theocracy_titles),
        # spiritual fulfillment tiers (common/spiritual_fulfillment/*.txt)
        ("灵性满足分档", loc._spiritual_fulfillment_path,
         loc.build_spiritual_fulfillment, loc.save_spiritual_fulfillment),
        ("宗族与家族名", loc._dynasties_path, loc.build_dynasty_table,
         loc.save_dynasty_table),
        ("牵制类型", loc._hook_types_path, loc.build_hook_types, loc.save_hook_types),
        ("教义/信条参数", loc._doctrine_params_path, loc.build_doctrine_parameters,
         loc.save_doctrine_parameters),
        ("省份→伯爵领", loc._province_map_path, loc.build_province_map,
         loc.save_province_map),
        ("简称头衔", loc._short_titles_path, loc.build_short_titles, loc.save_short_titles),
        # dynasty_named_realms governments (common/governments) and the titles exempt from the
        # rule (can_be_named_after_dynasty = no), both read by facts.realm_name
        ("王朝冠名政体", loc._governments_path, loc.build_governments, loc.save_governments),
        ("头衔冠名豁免", loc._title_name_flags_path, loc.build_title_name_flags,
         loc.save_title_name_flags),
        ("币种档位", loc._currency_levels_path, loc.build_currency_levels,
         loc.save_currency_levels),
        # short explanations of every law, resolved from common/laws once so that
        # biography rendering never reads the game drive
        ("共和法度说明", loc._law_descriptions_path, loc.build_law_descriptions,
         loc.save_law_descriptions),
        ("头衔风味规则", fl._path, fl.build_flavorization, fl.save_flavorization),
    ]


def _count_keys(obj):
    """Row count of a table object, read from its primary container; -1 when unavailable. Taking the
    largest container would be skewed by side containers such as `categories` or `fingerprint`, and a
    plain len() would count the province_map shape {province: {county, barony}} as its row count."""
    _PRIMARY = ("table", "entries", "traits", "tracks", "arms", "positions", "tasks",
                "hook_types", "doctrines", "by_parameter", "map", "titles",
                "dynasties", "houses", "rules", "positions",
                "dynasty_named", "name_locked")
    if isinstance(obj, tuple):
        obj = obj[0] if obj else {}
    if isinstance(obj, dict):
        for k in _PRIMARY:
            v = obj.get(k)
            if isinstance(v, int):
                return v
            if isinstance(v, (dict, list)):
                return len(v)
        if "schema" in obj:                      # wrapped, primary name absent -> take the largest
            best = -1
            for v in obj.values():
                if isinstance(v, (dict, list)) and len(v) > best:
                    best = len(v)
            return best if best >= 0 else len(obj)
        return len(obj)                          # a plain mapping, such as province_map's map
    if isinstance(obj, (list, set)):
        return len(obj)
    return -1


def step_build_tables(cfg, only=None):
    """Rebuild every game/mod derived table by hand, writing with force.

    python pipeline.py build-tables [--only=loc,traits]
    """
    import json as _json
    only = set(only or ())
    rows = []
    t_all = time.time()
    print("游戏目录:", cfg.get("ck3_game_dir") or "(自动发现)")
    print("建表中…… 每张表都会落盘 (手动命令一律 force)。\n")
    for name, path_fn, build, save in _table_builders():
        try:
            path = path_fn(cfg)
        except Exception:
            path = ""
        key = os.path.splitext(os.path.basename(path or ""))[0]
        if only and key not in only and name not in only:
            continue
        old_n = -1
        if path and os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fp:
                    old_n = _count_keys(_json.load(fp))
            except Exception:
                old_n = -1
        t0 = time.time()
        try:
            data = build(cfg)
            if isinstance(data, tuple):
                new_n = _count_keys(data[0])
            else:
                new_n = _count_keys(data)
            if new_n == 0:
                rows.append((name, old_n, 0, time.time() - t0, "空结果, 未落盘"))
                print(f"  [跳过] {name}: 重建结果为空 (游戏目录不可用?), 保留旧表")
                continue
            save(cfg, data)
            note = ""
            if old_n >= 0 and new_n < old_n:
                note = f"  (少于旧表 {old_n - new_n} 条: 多为 Mod 停用, 已按手动口径落盘)"
            rows.append((name, old_n, new_n, time.time() - t0, note))
            print(f"  [完成] {name}: {old_n if old_n >= 0 else '—'} → {new_n} 条 "
                  f"({time.time() - t0:.1f} 秒){note}")
        except Exception as e:
            rows.append((name, old_n, -1, time.time() - t0, str(e)))
            print(f"  [失败] {name}: {type(e).__name__}: {e}")
    # manual tables: existence check only
    for name, fn in _MANUAL_TABLES:
        p = os.path.join(cfg.get("data_dir", ""), fn)
        if os.path.isfile(p):
            print(f"  [手工] {name}: 在 ({p})")
        else:
            print(f"  [手工] {name}: **缺失** —— 该表无构建器, 需从版本库取回"
                  f" (git checkout HEAD -- data/{fn})")
    secs = time.time() - t_all
    ok = sum(1 for r in rows if r[2] >= 0)
    print(f"\n建表完成: {ok}/{len(rows)} 张表落盘, 合计 {secs:.1f} 秒。")
    try:
        import localization as loc
        loc.inspect_source_tables(cfg)
    except Exception:
        pass
    return rows


# --- Campaign epilogue (封档总评) ------------------------------------------------

def epilogue_candidates(cfg):
    """Campaign folders holding 终传 files: [{folder, n, last_date, player_name, pid, path, epilogue}].

    The newest save of the folder names the campaign: every cache in that folder belongs to one
    playthrough, and its largest `last_date` is the save an epilogue describes. Cheap by design — the
    cache index is a small sidecar, so drawing the menu loads neither a cache nor a melt."""
    import epilogue as E
    out = []
    base = cfg.get("output_dir") or ""
    if not os.path.isdir(base):
        return out
    for folder in sorted(os.listdir(base)):
        d = os.path.join(base, folder)
        if not os.path.isdir(d):
            continue
        n = sum(1 for fn in os.listdir(d) if fn.endswith(".md") and "_终传_" in fn)
        if not n:
            continue
        metas = [(e.get("meta") or {})
                 for e in (load_caches_index(os.path.join(d, "data")) or {}).values()]
        metas = [m for m in metas if m.get("player_id") is not None]
        newest = max(metas, key=lambda m: cl.date_key(str(m.get("last_date")))) if metas else {}
        out.append({"folder": folder, "n": n, "last_date": newest.get("last_date") or "",
                    "player_name": newest.get("player_name") or "—",
                    "pid": newest.get("player_id"), "path": d,
                    "epilogue": E.epilogue_file(d)[0]})
    out.sort(key=lambda r: cl.date_key(r["last_date"]) if r["last_date"] else 0, reverse=True)
    return out


def epilogue_menu(cands):
    """Arrow-key menu (↑/↓, Enter, Q); returns the chosen row, or None when cancelled.

    `msvcrt` reads the console directly and echoes nothing, so the list is redrawn per key. Without a
    console (a redirected run, a test) it falls back to a numbered prompt."""
    if not cands:
        print("output/ 下没有含终传的家族文件夹")
        return None
    try:
        import msvcrt
    except ImportError:
        msvcrt = None
    if msvcrt is None or not sys.stdin.isatty():
        for i, c in enumerate(cands, 1):
            print(f"  {i}. {c['folder']}｜{c['n']} 篇终传｜最新存档 {c['last_date']}｜"
                  f"传主 {c['player_name']}")
        try:
            pick = int(input("选择战役文件夹（序号，回车取消）: ").strip() or "0")
        except (EOFError, ValueError):
            return None
        return cands[pick - 1] if 1 <= pick <= len(cands) else None
    idx = 0
    while True:
        os.system("cls")
        print("===== 封档总评：选择战役文件夹 =====")
        print("  ↑/↓ 选择 · 回车开始撰写 · Q 退出\n")
        for i, c in enumerate(cands):
            mark = "▶" if i == idx else " "
            state = "已封档" if c["epilogue"] else "待封档"
            print(f" {mark} {c['folder']:<14}{c['n']:>3} 篇终传   "
                  f"最新存档 {c['last_date']:<11}传主 {c['player_name']:<14}[{state}]")
        key = msvcrt.getch()
        if key in (b"\x00", b"\xe0"):
            key = msvcrt.getch()
            if key == b"H":
                idx = (idx - 1) % len(cands)
            elif key == b"P":
                idx = (idx + 1) % len(cands)
        elif key in (b"\r", b"\n"):
            return cands[idx]
        elif key in (b"q", b"Q", b"\x1b"):
            return None
        elif key == b"k":
            idx = (idx - 1) % len(cands)
        elif key == b"j":
            idx = (idx + 1) % len(cands)
        elif key.isdigit() and 1 <= int(key) <= len(cands):
            idx = int(key) - 1


def _draft_epilogue_part(msgs, cfg, min_chars, label):
    """Draft one part of the epilogue. The model sometimes closes a part after a short opening or
    stops mid-sentence, so a draft below `min_chars` or without a closing mark is redrafted once; the
    longer draft survives."""
    best = ""
    for i in range(2):
        text = llm.call_deepseek(msgs, cfg).strip()
        text = llm.normalize_zh_punct(llm.clean_number_spaces(text))
        if len(text) > len(best):
            best = text
        if len(text) >= min_chars and text.rstrip()[-1:] in "。！？…」』）\"'":
            return text
        llm.log(f"封档总评{label}第{i + 1}稿偏短或未收尾 ({len(text)} 字, 末句 {text[-24:]}), 重写一次")
        print(f"  {label}第{i + 1}稿仅 {len(text)} 字且未收尾，重写一次…", flush=True)
    return best


def _draft_epilogue_parts(msgs_list, cfg, min_chars_list, labels):
    """Draft several part-2 segments concurrently, preserving request order.

    Each request gets its own `cfg` copy (the LLM layer reads but never mutates it), so a shared
    dict is safe; the executor size follows `llm_max_concurrency` and never exceeds the number of
    segments. A failed segment is retried once by `_draft_epilogue_part`; here an unexpected
    exception is logged and that segment contributes an empty string so the other families still
    reach the article.
    """
    from concurrent.futures import ThreadPoolExecutor

    n = len(msgs_list)
    workers = min(n, max(1, int(cfg.get("llm_max_concurrency") or 4)))
    if workers <= 1:
        return [_draft_epilogue_part(msgs_list[i], dict(cfg), min_chars_list[i], labels[i])
                for i in range(n)]
    out = [""] * n
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_draft_epilogue_part, msgs_list[i], dict(cfg),
                          min_chars_list[i], labels[i]) for i in range(n)]
        for i, fut in enumerate(futs):
            try:
                out[i] = fut.result()
            except Exception as exc:                          # noqa: BLE001
                llm.log(f"封档总评{labels[i]}生成失败: {exc!r}")
    return out


def _refresh_reading_page(cfg, folder):
    """Rebuild the folder's reading page so it carries the epilogue on disk, whether this run
    wrote it or found it already existing."""
    try:
        import htmlview
        page = htmlview.rebuild_folder(cfg.get("output_dir", ""), folder)
        if page:
            print("阅读页已更新:", page)
    except Exception as e:
        llm.log(f"更新阅读页失败: {e}")


def step_epilogue(cfg, folder=None, force=False):
    """Write the campaign epilogue of one folder: part 1 over the 终传 first chapters, part 2 over the
    same-dynasty rulers of the newest save. Returns the written path, None when cancelled or skipped,
    and False when the requested folder does not exist (the caller turns that into a non-zero exit)."""
    import epilogue as E
    import facts as F
    import style
    cands = epilogue_candidates(cfg)
    row = None
    if folder:
        row = next((c for c in cands if c["folder"] == folder), None)
        if row is None:
            print(f"没有找到家族文件夹: {folder}")
            print("可选: " + "、".join(c["folder"] for c in cands))
            return False
    else:
        row = epilogue_menu(cands)
        if row is None:
            print("已取消")
            return None
    ch = E.chapters(row["path"])
    if not ch["rows"]:
        print(f"{row['folder']} 没有终传，无法撰写封档总评")
        return None
    path = find_cache_path(cfg, row["pid"], None)
    if not path:
        print(f"找不到最新缓存 (player {row['pid']})")
        return None
    cache = cl.load_cache(path)
    melt = load_latest_melt(cfg, cache)
    if melt is None:
        print("无可用 melt")
        return None
    if tail_state_applies(cache):
        # a death or abdication can fall after the last snapshot merge: backfill the records
        _n_tail, _tail_melt = _backfill_tail_deaths(cfg, cache)
        _merge_tail_title_flags(melt, _tail_melt)
    out_name = E.output_name(row["folder"], cache.get("last_date"))
    out_path = os.path.join(row["path"], out_name)
    # Older builds left a sub-1000 year unpadded (`990_1_1`); reuse that file when it describes
    # the same save so the widened naming does not create a second epilogue for one archive.
    try:
        save_slug = cl.date_filekey(cache.get("last_date") or "")
    except (TypeError, ValueError):
        save_slug = ""
    existing_path, existing_slug = E.epilogue_file(row["path"])
    if existing_path and save_slug and existing_slug == save_slug:
        out_path = existing_path
    if os.path.exists(out_path) and not force:
        print(f"已存在, 跳过 (加 --force 重新撰写): {out_path}")
        _refresh_reading_page(cfg, row["folder"])
        return out_path
    print(f"战役 {row['folder']}：{len(ch['rows'])} 篇终传, {ch['chars']} 字首章材料, "
          f"最新存档 {cache.get('last_date')}", flush=True)
    facts = F.build_facts(cache, melt, bio._names_path(cfg, cache), cfg=cfg,
                          campaign=_campaign_caches(cfg, cache))
    f = facts["_facts"]
    # the reading page's 家谱 is a program artifact of the same facts: write it here so the family
    # chart ends up as of the archive's last save, without a separate run (v119)
    bio._write_genealogy_tree(facts, out_path)
    # the roster and part 2 read kin against the protagonist the campaign closed on: the last 终传
    rep = E.roster(f, ref_cid=(ch["rows"][-1]["cid"] if ch["rows"] else None))
    print(f"同宗在世 {rep['alive']} 人，有地者 {len(rep['rows'])} 人", flush=True)
    rule_block = style.rule_block(facts.get("bio_style") or style.DEFAULT_STYLE)
    cfg1 = dict(cfg)
    cfg1["max_tokens"] = min(cfg.get("max_tokens", 12800), 9000)
    print("撰写第一部分《历代总述》…", flush=True)
    part1 = _draft_epilogue_part(E.part1_messages(ch, rep, row["folder"], rule_block),
                                 cfg1, 1600, "第一部分")
    cfg2 = dict(cfg)
    cfg2["max_tokens"] = min(cfg.get("max_tokens", 12800), 6000)
    parts = E.part2_plan(rep)
    if parts:
        total = len(parts)
        msgs_list, min_chars_list, labels = [], [], []
        for i, part in enumerate(parts, 1):
            n_part = len(E.part_rows(part))
            lo = max(160, 35 * n_part)
            msgs_list.append(E.part2_messages(ch, rep, row["folder"], rule_block,
                                              part=part, part_no=i, part_total=total))
            min_chars_list.append(max(120, int(lo * 0.8)))
            labels.append(f"第二部分第{i}段")
        print(f"撰写第二部分《当世同宗诸统治者》（{total} 段，{len(rep['rows'])} 人）…",
              flush=True)
        texts = _draft_epilogue_parts(msgs_list, cfg2, min_chars_list, labels)
        part2 = "\n\n".join(t.strip() for t in texts if t.strip())
    else:
        table = E.roster_others_text(rep)
        print("撰写第二部分《当世同宗诸统治者》…", flush=True)
        part2 = _draft_epilogue_part(
            E.part2_messages(ch, rep, row["folder"], rule_block, roster_override=table),
            cfg2, 900, "第二部分")
    md = E.assemble(row["folder"], ch, rep, part1, part2, row["pid"])
    with open(out_path, "w", encoding="utf-8", newline="") as fp:
        fp.write(md)
    llm.log(f"封档总评已写出: {out_path} (第一部分 {len(part1)} 字, 第二部分 {len(part2)} 字, "
            f"同宗有地者 {len(rep['rows'])} 人)")
    print(f"第一部分 {len(part1)} 字, 第二部分 {len(part2)} 字")
    _refresh_reading_page(cfg, row["folder"])
    print("已写出:", out_path)
    return out_path


def main():
    cfg = llm.load_config()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "watch":
        if len(sys.argv) > 2:
            cfg["poll_interval_seconds"] = int(sys.argv[2])
        step_watch(cfg, continue_mode=False)
    elif cmd == "continue":
        if len(sys.argv) > 2:
            cfg["poll_interval_seconds"] = int(sys.argv[2])
        step_watch(cfg, continue_mode=True)
    elif cmd == "scan":
        # startup performs no self-check: tables are always handled by hand
        step_scan(cfg)
    elif cmd == "build-tables":
        only = set()
        for a in sys.argv[2:]:
            if a.startswith("--only="):
                only = {x.strip() for x in a.split("=", 1)[1].split(",") if x.strip()}
        step_build_tables(cfg, only=only)
    elif cmd == "status":
        _log_loc_source(cfg)
        step_status(cfg)
    elif cmd == "bio":
        pid = int(sys.argv[2]) if len(sys.argv) > 2 and not sys.argv[2].startswith("-") else None
        decade = None
        if "--decade" in sys.argv:
            i = sys.argv.index("--decade")
            try:
                decade = int(sys.argv[i + 1])
            except (IndexError, ValueError):
                print("--decade 需要数字参数, 如: python pipeline.py bio 38725 --decade 1")
                return
        out = step_bio(cfg, pid, decade=decade)
        if out:
            print("已生成:", out)
    elif cmd == "demo-death":
        step_demo_death(cfg)
    elif cmd == "rebuild-cache":
        step_rebuild_cache(cfg)
    elif cmd == "index-melts":
        step_index_melts(cfg)
    elif cmd == "_index-one":
        # Internal subprocess entry point for GIL-free sidecar construction
        mp = sys.argv[2] if len(sys.argv) > 2 else ""
        if mp and os.path.isfile(mp):
            cl.save_melt_index(mp, cl.load_melt(mp, use_memo=False))
    elif cmd == "compact":
        # default xz; `compact --gz` selects gzip, ~10x faster to compress but 63% larger
        codec = "gz" if "--gz" in sys.argv else None
        # a manual run confirms "nothing to do" with one line; the background thread stays silent
        step_compact(cfg, codec=codec, quiet_if_idle=False)
    elif cmd == "prune":
        # default dry-run; pass `--yes` to actually delete unpinned cold melts (sidecars stay)
        folder = None
        if "--folder" in sys.argv:
            i = sys.argv.index("--folder")
            folder = sys.argv[i + 1] if i + 1 < len(sys.argv) else None
        step_prune(cfg, folder=folder, execute="--yes" in sys.argv)
    elif cmd == "epilogue":
        # 封档总评: pick a campaign folder (arrow keys) and write its closing assessment
        folder = None
        if len(sys.argv) > 2 and not sys.argv[2].startswith("-"):
            folder = sys.argv[2]
        elif "--folder" in sys.argv:
            i = sys.argv.index("--folder")
            folder = sys.argv[i + 1] if i + 1 < len(sys.argv) else None
        _epilogue_result = step_epilogue(cfg, folder=folder, force="--force" in sys.argv)
        if _epilogue_result is False:
            # a wrong folder name must fail for a script calling this command
            raise SystemExit(1)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
