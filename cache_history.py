# -*- coding: utf-8 -*-
"""Append-oriented SQLite side store (`history.db`) for player cache history fields.

Moves the three largest, mostly append-only character fields (`memories`, `trait_history`,
`trait_xp`, ~68.5% of player_*.json bytes) out of the monolithic JSON file into a per-campaign
SQLite WAL database (`output/<house>/data/history.db`), keyed by `(player_id, char_id)`.

Design guarantees:
- Transparent to callers: `cache_lib.load_cache` hydrates the three fields back into the returned
  dict (unless `include_history=False`), and `save_cache` strips them only from the on-disk JSON
  copy without mutating the caller's in-memory dict.
- Incremental writes: each character carries a cheap structural signature; unchanged characters
  (dead characters and quiet living ones — typically >95% per yearly merge) perform zero JSON
  serialization and zero SQL writes.
- Crash-safe and backward-compatible: `history.db` is committed before the slim JSON replaces the
  old file; legacy single-file caches without `history_store` continue to load untouched, and a
  missing `history.db` degrades gracefully with empty defaults and a warning log.
"""
import os
import sqlite3
import zlib

import llm

HISTORY_STORE_NAME = "history.db"
HISTORY_SCHEMA = 1
HISTORY_FIELDS = ("memories", "trait_history", "trait_xp")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS char_history (
    player_id INTEGER NOT NULL,
    char_id TEXT NOT NULL,
    sig TEXT NOT NULL,
    codec INTEGER NOT NULL DEFAULT 0,
    payload BLOB NOT NULL,
    PRIMARY KEY (player_id, char_id)
) WITHOUT ROWID;
"""


def history_db_path(cache_path):
    """Return `history.db` living beside `player_<pid>.json`."""
    return os.path.join(os.path.dirname(os.path.abspath(cache_path)), HISTORY_STORE_NAME)


def _connect(db_path):
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    con = sqlite3.connect(db_path, timeout=30.0)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA temp_store=MEMORY")
    con.executescript(_SCHEMA_SQL)
    con.execute(
        "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema', ?)",
        (str(HISTORY_SCHEMA),),
    )
    return con


def char_history_sig(rec):
    """Cheap structural signature of a character's three history fields.

    Returns empty string when all three fields are empty (so empty rows take zero DB space).
    """
    m = rec.get("memories") or ()
    th = rec.get("trait_history") or {}
    tx = rec.get("trait_xp") or ()
    if not m and not th and not tx:
        return ""
    if m:
        last_m = m[-1]
        if isinstance(last_m, dict):
            m_tail = (
                f"{last_m.get('id')},{last_m.get('creation_date')},"
                f"{len(last_m.get('vars') or ())}"
            )
        else:
            m_tail = str(last_m)[:24]
    else:
        m_tail = ""
    th_segs = 0
    th_closed = 0
    th_last_to = ""
    if isinstance(th, dict) and th:
        for segs in th.values():
            if not isinstance(segs, list):
                continue
            th_segs += len(segs)
            for s in segs:
                if isinstance(s, dict) and s.get("to"):
                    th_closed += 1
                    th_last_to = str(s.get("to"))
    if tx:
        last_tx = tx[-1]
        if isinstance(last_tx, dict):
            tx_tail = f"{last_tx.get('from')},{len(last_tx.get('xp') or ())}"
        else:
            tx_tail = str(last_tx)[:24]
    else:
        tx_tail = ""
    return f"{len(m)}:{m_tail}|{len(th)}:{th_segs}:{th_closed}:{th_last_to}|{len(tx)}:{tx_tail}"


def _encode_payload(m, th, tx, dumps_bytes, compress=False):
    raw = dumps_bytes([m, th, tx])
    if compress and len(raw) >= 256:
        return 1, zlib.compress(raw, 1)
    return 0, raw


def _decode_payload(codec, payload, loads_bytes):
    if codec == 1:
        payload = zlib.decompress(payload)
    return loads_bytes(payload)


def sync_cache_history(cache, cache_path, dumps_bytes, *, compress=False):
    """Incrementally persist dirty characters' history fields into `history.db`.

    Returns `(db_path, n_upserted, n_skipped)`.
    """
    pid = cache.get("player_id")
    if pid is None:
        return None, 0, 0
    pid_i = int(pid)
    db_path = history_db_path(cache_path)
    chars = cache.get("characters") or {}
    con = _connect(db_path)
    try:
        existing = dict(
            con.execute(
                "SELECT char_id, sig FROM char_history WHERE player_id=?",
                (pid_i,),
            ).fetchall()
        )
        upserts = []
        skipped = 0
        for cid, rec in chars.items():
            if not isinstance(rec, dict):
                continue
            sig = char_history_sig(rec)
            if not sig:
                continue
            if existing.get(cid) == sig:
                skipped += 1
                continue
            m = rec.get("memories") or []
            th = rec.get("trait_history") or {}
            tx = rec.get("trait_xp") or []
            codec, payload = _encode_payload(m, th, tx, dumps_bytes, compress=compress)
            upserts.append((pid_i, cid, sig, codec, payload))
        if upserts:
            with con:
                con.executemany(
                    "INSERT OR REPLACE INTO char_history(player_id, char_id, sig, codec, payload) "
                    "VALUES (?, ?, ?, ?, ?)",
                    upserts,
                )
        return db_path, len(upserts), skipped
    finally:
        con.close()


def strip_cache_history(cache):
    """Return a shallow slim copy of `cache` with `memories`/`trait_history`/`trait_xp` omitted
    and `history_store` set to `'history.db'`. Never mutates `cache` or its character dicts."""
    slim = dict(cache)
    slim["history_store"] = HISTORY_STORE_NAME
    chars = cache.get("characters") or {}
    slim_chars = {}
    for cid, rec in chars.items():
        if not isinstance(rec, dict):
            slim_chars[cid] = rec
            continue
        slim_chars[cid] = {
            k: v for k, v in rec.items()
            if k not in HISTORY_FIELDS
        }
    slim["characters"] = slim_chars
    return slim


def hydrate_cache_history(cache, cache_path, loads_bytes):
    """Populate `memories`, `trait_history`, `trait_xp` back into `cache` from `history.db`.

    No-op for legacy caches without `history_store == 'history.db'`. When the DB is missing,
    fills empty defaults and logs a warning instead of crashing.
    """
    if not isinstance(cache, dict) or cache.get("history_store") != HISTORY_STORE_NAME:
        return 0
    pid = cache.get("player_id")
    chars = cache.get("characters") or {}
    # Ensure every character record has the three keys present with standard empty defaults
    for rec in chars.values():
        if isinstance(rec, dict):
            rec.setdefault("memories", [])
            rec.setdefault("trait_history", {})
            rec.setdefault("trait_xp", [])
    if pid is None:
        return 0
    db_path = history_db_path(cache_path)
    if not os.path.isfile(db_path):
        llm.log(f"[警告] {os.path.basename(cache_path)} 指向 {HISTORY_STORE_NAME} 但文件缺失，历史字段回退为空")
        return 0
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=30.0)
    try:
        rows = con.execute(
            "SELECT char_id, codec, payload FROM char_history WHERE player_id=?",
            (int(pid),),
        ).fetchall()
    finally:
        con.close()
    loaded = 0
    # Fast path: stitch all uncompressed JSON payloads into one JSON array so we cross the
    # C/Python JSON-parser boundary once instead of ~50,000 times (2-3x faster hydration).
    batch_cids = []
    batch_parts = []
    for cid, codec, payload in rows:
        rec = chars.get(cid)
        if not isinstance(rec, dict):
            continue
        if codec == 1:
            payload = zlib.decompress(payload)
        if isinstance(payload, memoryview):
            payload = payload.tobytes()
        elif isinstance(payload, str):
            payload = payload.encode("utf-8")
        batch_cids.append(cid)
        batch_parts.append(payload)
    if batch_parts:
        all_arrs = loads_bytes(b"[" + b",".join(batch_parts) + b"]")
        for cid, arr in zip(batch_cids, all_arrs):
            if isinstance(arr, list) and len(arr) == 3:
                rec = chars[cid]
                rec["memories"] = arr[0] if isinstance(arr[0], list) else []
                rec["trait_history"] = arr[1] if isinstance(arr[1], dict) else {}
                rec["trait_xp"] = arr[2] if isinstance(arr[2], list) else []
                loaded += 1
    return loaded
