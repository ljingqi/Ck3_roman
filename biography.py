# -*- coding: utf-8 -*-
"""CK3 biography generator: five Record-style articles per player character (life, friend,
enemy, household, politics); prompts carry only the clean Chinese facts facts.py renders."""
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import llm
import cache_lib as cl
import facts as F
import style

# ---------------------------------------------------------------------------
# prompt text lives in style.py: RULES, SECTION_TITLES + SECTION_REQ, PROMPTS
# ---------------------------------------------------------------------------

POLITICAL_TYPES = {
    "ascended_throne_memory", "lost_title_memory", "imprisoned",
    "released_from_prison_memory", "escaped_from_prison_memory",
    "became_rivals", "became_grudge",
    "became_nemesis", "stopped_being_rivals", "offensive_war",
    "defensive_war", "war_won", "war_lost", "joined_allys_war",
    "battle_won_memory", "battle_lost_memory",
}


# ---------------------------------------------------------------------------
# protagonist / friend / enemy / household selection
# ---------------------------------------------------------------------------

def _friend_types():
    return {"became_friends", "became_soulmates", "became_blood_brother"}


def _enemy_types():
    return {"became_rivals", "became_grudge", "became_nemesis"}


def _is_dead(cache, cid, as_of=None):
    """True when the cache holds a death record. With as_of passed in, a death dated
    after as_of counts as still alive, so a decade article keeps its contemporaries."""
    d = ((cache.get("characters") or {}).get(str(cid), {}) or {}).get("death") or {}
    if not d:
        return False
    if as_of and d.get("date") and cl.date_key(d["date"]) > cl.date_key(as_of):
        return False
    return True


def _relation_dates(cache, types):
    """{cid: earliest date the protagonist befriended or feuded with them}, from other characters'
    memories and the protagonist's own (whose participants hold only the other id)."""
    pid = cache.get("player_id")
    out = {}
    if pid is None:
        return out

    def add(cid, d):
        try:
            cid = int(cid)
        except (TypeError, ValueError):
            return
        if cid == pid:
            return
        dk = cl.date_key(d or "9999.9.9")
        if cid not in out or dk < cl.date_key(out[cid]):
            out[cid] = d

    for cid, rec in (cache.get("characters") or {}).items():
        for mem in rec.get("memories") or []:
            if mem.get("type") not in types:
                continue
            parts = mem.get("participants") or {}
            if any(isinstance(v, int) and v == pid for v in parts.values()):
                add(cid, mem.get("creation_date"))
    prec = (cache.get("characters") or {}).get(str(pid)) or {}
    for mem in prec.get("memories") or []:
        if mem.get("type") not in types:
            continue
        for v in (mem.get("participants") or {}).values():
            if isinstance(v, int):
                add(v, mem.get("creation_date"))
    return out


def _select_friend(cache, as_of=None):
    """Earliest-befriended living friend/soulmate/blood-brother; kin excluded (household article);
    all dead -> earliest, none -> None (see _pick_friend). as_of drops later friendships."""
    pid = cache.get("player_id")
    if pid is None:
        return None
    fam = _family_ids(cache)
    dates = {c: d for c, d in _relation_dates(cache, _friend_types()).items()
             if c not in fam}
    if as_of:
        dates = {c: d for c, d in dates.items()
                 if cl.date_key(d) <= cl.date_key(as_of)}
    if not dates:
        return None
    alive = {c: d for c, d in dates.items()
             if not _is_dead(cache, c, as_of=as_of)}
    pool = alive or dates
    return min(pool, key=lambda c: cl.date_key(pool[c]))


def _select_fallback_friend(cache, as_of=None):
    """Fallback with no real friend: the living court colleague (court office holder or
    politics-event participant) with the most memories; the prompt notes the substitution."""
    pid = cache.get("player_id")
    if pid is None:
        return None
    fam = _family_ids(cache)
    enemies = _select_enemies(cache)
    candidates = set()
    for h in cache.get("court_positions") or []:
        for p in h.get("positions") or []:
            if isinstance(p.get("employee"), int):
                candidates.add(p["employee"])
    for cid, rec in (cache.get("characters") or {}).items():
        for mem in rec.get("memories") or []:
            if mem.get("type") in POLITICAL_TYPES:
                for v in (mem.get("participants") or {}).values():
                    if isinstance(v, int) and v != pid:
                        candidates.add(v)
    best, best_score = None, -1
    for cid in candidates:
        cid = int(cid)
        if cid == pid or cid in fam or cid in enemies:
            continue
        if _is_dead(cache, cid, as_of=as_of):
            continue
        n = len((cache.get("characters") or {}).get(str(cid), {}).get("memories") or [])
        if n > best_score:
            best, best_score = cid, n
    return best


def _pick_friend(cache, as_of=None):
    """True friend, else the court-colleague fallback. Returns (cid, is_fallback)."""
    f = _select_friend(cache, as_of=as_of)
    if f is not None:
        return f, False
    return _select_fallback_friend(cache, as_of=as_of), True


def _enemy_dates(cache):
    """{cid: earliest feud date with the protagonist} (dead included; see _relation_dates)."""
    return _relation_dates(cache, _enemy_types())


def _select_enemies(cache):
    """Ids of every rival, grudge or nemesis of the protagonist."""
    return set(_enemy_dates(cache))


ENEMY_MIN_DEEDS = 2  # minimum deed score for an enemy candidate (sparse material writes nothing)

# Interaction with the protagonist outranks the subject's own deeds. Tiers: 3 = inflicted on the
# other side or taking his property; 2 = suffered from him or jointly involved; 1 = the relation itself.
_SHARED_HISTORY_WEIGHTS = {
    3: ("successful_murder", "imprisoned_other", "torturer_memory",
        "offensive_war", "war_won", "defensive_war", "war_lost",
        "lost_title_memory", "ascended_throne_memory", "broke_up_lovers",
        "became_grudge", "became_nemesis", "faction_demand"),
    2: ("imprisoned", "tortured_memory", "released_from_prison_memory",
        "escaped_from_prison_memory", "joined_allys_war",
        "battle_won_memory", "battle_lost_memory", "stopped_being_friends",
        "stopped_being_rivals", "saved_from_assault_memory",
        "ignored_assault_memory"),
}
# carnal or forced memories (Carnalitas had_sex_* and had_sex) also score 2
_SHARED_HISTORY_SEX_WEIGHT = 2


def _shared_history_score(cache, cid, as_of=None, since=None):
    """Weighted count of memories in which either side lists the other as a participant; a
    symmetric event leaves one memory on each side, so both are counted. as_of/since clip it."""
    pid = cache.get("player_id")
    if pid is None or cid is None:
        return 0
    try:
        cid = int(cid)
    except (TypeError, ValueError):
        return 0
    if cid == pid:
        return 0
    w3 = set(_SHARED_HISTORY_WEIGHTS[3])
    w2 = set(_SHARED_HISTORY_WEIGHTS[2])
    chars = cache.get("characters") or {}
    ak = cl.date_key(as_of) if as_of else None
    sk = cl.date_key(since) if since else None
    score = 0
    for a, b in ((pid, cid), (cid, pid)):
        for m in (chars.get(str(a)) or {}).get("memories") or []:
            parts = m.get("participants") or {}
            if b not in [v for v in parts.values() if isinstance(v, int)]:
                continue
            d = m.get("creation_date")
            if d:
                dk = cl.date_key(d)
                if ak is not None and dk > ak:
                    continue
                if sk is not None and dk < sk:
                    continue
            t = str(m.get("type") or "")
            if t in w3:
                score += 3
            elif t in w2 or t == "had_sex" or t.startswith(F._SEX_MEM_PREFIX):
                score += _SHARED_HISTORY_SEX_WEIGHT
            else:
                score += 1
    return score

# deed types scoring for an enemy candidate: active doing counts, passive background does not.
_ENEMY_DEED_TYPES = {
    "ascended_throne_memory", "lost_title_memory", "successful_murder",
    "offensive_war", "defensive_war", "war_won", "war_lost",
    "joined_allys_war", "battle_won_memory", "battle_lost_memory",
    "married", "grand_wedding_completed_guest", "became_lovers",
    "child_born", "first_born", "twins_born", "became_friends",
    "became_soulmates", "became_blood_brother", "imprisoned_other",
    "hostage_created_hostage", "hostage_created_warden", "torturer_memory",
    "became_acclaimed", "witnessed_a_coronation_memory",
    "held_a_coronation_memory", "passed_provincial_exam_memory",
    "passed_metropolitan_exam_memory", "passed_palace_exam_memory",
    "completed_hajj_memory", "ward_education_completed",
    "completed_rites_of_passage", "completed_adult_education",
    "faith_changed",
}


def _enemy_deeds(cache, cid, as_of=None, since=None):
    """Deed score: counts only _ENEMY_DEED_TYPES memories, clipped by as_of/since."""
    rec = (cache.get("characters") or {}).get(str(cid)) or {}
    n = 0
    for mem in rec.get("memories") or []:
        if mem.get("type") not in _ENEMY_DEED_TYPES:
            continue
        d = mem.get("creation_date")
        if as_of and d and cl.date_key(d) > cl.date_key(as_of):
            continue
        if since and d and cl.date_key(d) < cl.date_key(since):
            continue
        n += 1
    return n


def _enemy_has_cause(facts, cid, rel_date):
    """True when the feud has a program-supplied cause (facts.relation_reasons, facts.relation_cause_lines);
    without one the candidate leaves the pool, so the model cannot invent a cause from a bare date."""
    gi = facts.get("_facts") if isinstance(facts, dict) else None
    if gi is None:
        return True          # no fact layer (cache-only call): no such gate
    try:
        if gi.relation_reasons(int(cid), ("rival", "grudge", "nemesis")):
            return True
    except Exception:
        pass
    try:
        if rel_date and F.relation_cause_lines(gi, int(cid), rel_date):
            return True
    except Exception:
        pass
    return False


def _select_primary_enemy(cache, as_of=None, since=None, allow=None):
    """Primary enemy: the relevant feud (alive past as_of, or active in [since, as_of]) with the
    highest deed score. allow(cid, rel_date) is an optional hard gate; since = decade window bound."""
    dates = _enemy_dates(cache)
    if allow is not None:
        dates = {c: d for c, d in dates.items() if allow(c, d)}
    if as_of:
        dates = {c: d for c, d in dates.items()
                 if cl.date_key(d) <= cl.date_key(as_of)}
    if not dates:
        return None
    relevant = {c: d for c, d in dates.items()
                if not _is_dead(cache, c, as_of=as_of)
                or _enemy_deeds(cache, c, as_of=as_of, since=since) > 0}
    pool = relevant or dates
    rich = {c: d for c, d in pool.items()
            if _enemy_deeds(cache, c, as_of=as_of) >= ENEMY_MIN_DEEDS}
    pool = rich or pool

    # soft criterion: shared history outranks the candidate's own deeds; zero shared can still win.
    shared = {c: _shared_history_score(cache, c, as_of=as_of) for c in pool}
    shared_dec = {c: _shared_history_score(cache, c, as_of=as_of, since=since)
                  for c in pool}

    def _key(c):
        return (-shared.get(c, 0), -shared_dec.get(c, 0),
                -_enemy_deeds(cache, c, as_of=as_of),
                1 if _is_dead(cache, c, as_of=as_of) else 0,
                cl.date_key(pool[c]))

    return min(pool, key=_key)


def _enemy_for_facts(facts, cache):
    """Enemy pick shared by the article title and body, so the two cannot disagree; decade
    articles pass the window lower bound since, lifetime ones do not (_enemy_has_cause gates)."""
    as_of = facts.get("as_of")
    since = None
    if as_of and facts.get("decade"):
        try:
            since = f"{int(str(as_of).split('.')[0]) - 10}.1.1"
        except Exception:
            since = None
    allow = None
    if facts.get("_facts") is not None:
        allow = lambda c, d: _enemy_has_cause(facts, c, d)   # noqa: E731
    return _select_primary_enemy(cache, as_of=as_of, since=since, allow=allow)


def _family_ids(cache):
    """Family ids (spouses/former spouses/children/siblings); kin belong to the household article.
    Spouse side reads ever_spouses, which survives a death record clearing the older keys."""
    pid = cache.get("player_id")
    if pid is None:
        return set()
    rec = (cache.get("characters") or {}).get(str(pid)) or {}
    fam = rec.get("family") or {}
    out = set()
    for key in ("primary_spouse", "spouse", "former_spouses", "ever_spouses",
                "concubine", "former_concubines", "child", "siblings"):
        for x in fam.get(key) or []:
            if isinstance(x, int):
                out.add(int(x))
    return out


def _sec_key(section):
    """Section key; a missing key means the lead section."""
    return (section or {}).get("key") or "lead"


def _murder_link_line(facts, key=None, section_key=None):
    """Index line replacing the murder module this section excludes (the assassins article
    carries it whole). Empty unless (key, section_key) is in F.MODULE_EXCLUDE and kills exist."""
    if key is not None and (key, section_key) not in F.MODULE_EXCLUDE:
        return ""
    if not _has_assassins(facts):
        return ""
    n = F.murder_module_count(facts.get("timeline") or [])
    if not n:
        return ""
    return f"另有谋杀{n}人，详见《刺客列传·刀下诸魂》。"


def _has_assassins(facts):
    """Whether this run generates the assassins article: at least one kill in the window."""
    return len(facts.get("killed") or []) >= 1


def _family_ids_by_kind(cache, kind):
    """Household split: kind='spouse' -> wives and concubines, kind='child' -> children and
    siblings. Same ever_spouses source as _family_ids."""
    pid = cache.get("player_id")
    if pid is None:
        return set()
    rec = (cache.get("characters") or {}).get(str(pid)) or {}
    fam = rec.get("family") or {}
    keys = (("primary_spouse", "spouse", "former_spouses", "ever_spouses",
             "concubine", "former_concubines") if kind == "spouse"
            else ("child", "siblings"))
    return {int(x) for k in keys for x in (fam.get(k) or [])
            if isinstance(x, int) or str(x).isdigit()}


def _consort_affair_lines(facts, cache):
    """Per-lover block for a spouse: _profile_lines plus the arc in facts.consort_affairs."""
    entries = facts.get("consort_affairs") or []
    if not entries:
        return []
    grouped = {}
    for e in entries:
        grouped.setdefault(e.get("spouse_label") or "", []).append(e)
    out = []
    for slabel, items in grouped.items():
        # plain-sentence header: the style checker rejects the "noun (noun)" parenthetical form
        out.append(f"{slabel}情事脉络：")
        for e in items:
            pid = e.get("partner")
            if pid is not None:
                for x in _profile_lines(facts, pid, with_real_parentage=True):
                    out.append("　" + x)
            arc = e.get("arc") or ""
            if arc:
                out.append(f"　与{slabel}之情：{arc}。")
        out.append("")
    while out and not out[-1]:
        out.pop()
    return out


def _split_span(items, part, total=2):
    """Split an ordered list two ways: part 0 = lead half, part 1 = the rest."""
    n = len(items or [])
    if n == 0:
        return []
    if total <= 1:
        return list(items)
    cut = (n + total - 1) // total
    return list(items)[:cut] if part == 0 else list(items)[cut:]


# attention anchors ("Lost in the Middle"): the most writable dates, placed before the closing requirements.
_ANCHOR_MODULES = ("起家发迹", "失位让土", "开战兴兵", "战和胜负",
                   "囚禁入狱", "获释出狱", "拥戴加冕", "婚配联姻",
                   "丧偶之痛", "夭折", "谋害人命",
                   # coronation gains and clashes: same tier as the accession-coronation module
                   "加冕索求", "加冕对抗")


def _subject_events(facts, key, events, subject=None):
    """Friend/enemy articles keep only events naming the subject (protagonist-related events
    merged two people in one sentence); an unknown subject name drops the block."""
    if key not in ("friend", "enemy") or subject is None:
        return events
    name = ((facts.get("characters") or {}).get(str(subject)) or {}).get("name") or ""
    if not name:
        return []
    return [e for e in events if name in (e.get("text") or "")]


def _key_events_block(facts, key, section, limit=4, subject=None):
    """Key-events card: up to limit slice events naming the protagonist or from a high-drama
    module, date-ascending; friend/enemy sections filter by subject first (see _subject_events)."""
    evs = F.slice_events(facts.get("timeline") or [], key, _sec_key(section),
                         exclude=_has_assassins(facts))
    evs = _subject_events(facts, key, evs, subject)
    if not evs:
        return ""
    pname = (facts.get("protagonist") or {}).get("name") or ""

    def rank(e):
        s = 0
        if pname and pname in (e.get("text") or ""):
            s -= 2
        if (e.get("module") or "") in _ANCHOR_MODULES:
            s -= 1
        return s

    picked = sorted(evs, key=rank)[:limit]
    picked.sort(key=lambda e: e.get("date") or "")
    return "【本板块大事】\n" + "\n".join(e["text"] for e in picked)


_LEAD_QUOTE_RE = re.compile(r"[「『“\"]([^」』”\"]{1,40})[」』”\"]")
_LEAD_LATIN_RE = re.compile(r"[A-Za-z]")
_LEAD_SENT_SPLIT_RE = re.compile(r"(?<=[。！？])")


def _sanitize_lead_digest(digest, facts_text=""):
    """Drop whole sentences whose quoted fragment contains Latin letters and does not occur in
    this request's fact text: hallucinated names vanish, real Latin names survive. Idempotent."""
    t = (digest or "").strip()
    if not t:
        return t
    facts = facts_text or ""
    sents = [s for s in _LEAD_SENT_SPLIT_RE.split(t) if s]
    kept = []
    for s in sents:
        drop = False
        for m in _LEAD_QUOTE_RE.finditer(s):
            frag = (m.group(1) or "").strip()
            if not frag or not _LEAD_LATIN_RE.search(frag):
                continue
            if frag not in facts:
                drop = True
                break
        if not drop:
            kept.append(s)
    return "".join(kept).strip()


def _digest_head(t, limit):
    """Head of the digest: whole sentences up to limit; a first sentence longer than limit is
    still returned whole rather than cut mid-word."""
    out = ""
    for s in _LEAD_SENT_SPLIT_RE.split(t or ""):
        if not s:
            continue
        if out and len(out) + len(s) > limit:
            break
        out += s
    return out.strip()


def _digest_tail(t, tail):
    """Tail of the digest: whole sentences from the end, up to tail characters."""
    out = ""
    for s in reversed([s for s in _LEAD_SENT_SPLIT_RE.split(t or "") if s]):
        if out and len(out) + len(s) > tail:
            break
        out = s + out
    return out.strip()


def _lead_digest(text, limit=260, tail=180, facts_text=""):
    """Lead digest head + ellipsis + tail, so mid-article requests stop re-sending the whole lead
    and a prefix cut keeps an event's outcome; sanitized, both ends sentence-aligned."""
    t = re.sub(r"[#*_>`~\-]", " ", text or "")
    t = re.sub(r"\s+", " ", t).strip()
    # sanitize before cutting: a quote split by the ellipsis would slip a hallucinated name past the
    # sanitizer, so it would enter the chronicle request.
    t = _sanitize_lead_digest(t, facts_text)
    if len(t) <= limit + tail:
        return t
    head = _digest_head(t, limit)
    tail_t = _digest_tail(t, tail)
    # head+tail already span the text: return it whole, no overlap and no ellipsis
    if not head or not tail_t or len(head) + len(tail_t) + 3 >= len(t):
        return t
    return head + "……" + tail_t


def _relation_reasons(facts, cache, cid, types):
    """Clean Chinese sentences telling why the two are friends or feuds: the protagonist's own
    memories first, the other side's as a fallback, deduplicated."""
    pid = cache.get("player_id")
    out = []
    seen = set()
    fi = facts.get("_facts")  # Facts instance (renders memory sentences)

    def add(s):
        if s and s not in seen:
            seen.add(s)
            out.append(s)

    prec = (cache.get("characters") or {}).get(str(pid)) or {}
    for mem in prec.get("memories") or []:
        if mem.get("type") not in types:
            continue
        parts = mem.get("participants") or {}
        if any(isinstance(v, int) and v == cid for v in parts.values()):
            add(F._mem_sentence(fi, pid, mem))
    crec = (cache.get("characters") or {}).get(str(cid)) or {}
    for mem in crec.get("memories") or []:
        if mem.get("type") not in types:
            continue
        parts = mem.get("participants") or {}
        if any(isinstance(v, int) and v == pid for v in parts.values()):
            add(F._mem_sentence(fi, cid, mem))
    return out


# ---------------------------------------------------------------------------
# fact-block rendering (clean Chinese output only)
# ---------------------------------------------------------------------------

def _feud_sentences(facts, cache, cid, reasons, rel_date):
    """Game-cause memory sentences: "at <place>, <cause>, so <enemy> bears a grudge against him, <date>";
    the place is facts.station_place of whichever side the cause names first. [] when there is no cause."""
    gi = (facts or {}).get("_facts")
    pid = cache.get("player_id")
    if gi is None or pid is None or not reasons:
        return []
    plabels = [gi.name_or(pid, "") or "",
               ((cache.get("characters") or {}).get(str(pid)) or {}).get("name_full"),
               ((cache.get("characters") or {}).get(str(pid)) or {}).get("name_zh"),
               gi.person_label(pid, date=rel_date, style="brief"),
               gi.name_with_regnal(pid, rel_date) or "",
               (facts.get("protagonist") or {}).get("name") or ""]
    # `name_or` leads so the tail names the enemy exactly as the cause sentence does (both go
    # through `_sub_relation_loc`): the cached `name_full` can be a stale rendering computed
    # before this volume knew the enemy's culture (see facts._adopt_campaign_cultures).
    elabels = [gi.name_or(cid, "") or "",
               gi.person_label(cid, date=rel_date, style="brief"),
               gi.name_with_regnal(cid, rel_date) or "",
               ((facts.get("characters") or {}).get(str(cid)) or {}).get("name") or "",
               ((cache.get("characters") or {}).get(str(cid)) or {}).get("name_full"),
               ((cache.get("characters") or {}).get(str(cid)) or {}).get("name_zh")]
    plabels = [x for x in plabels if x]
    elabels = [x for x in elabels if x]
    elabel = elabels[0] if elabels else ""
    if not elabel:
        return []
    pfemale = bool(((cache.get("characters") or {}).get(str(pid)) or {}).get("female"))
    date_z = gi.date(rel_date) if rel_date else ""

    def _pos(text, labels):
        best = None
        for lb in labels:
            i = text.find(lb)
            if i != -1 and (best is None or i < best):
                best = i
        return best

    out = []
    for s in reasons:
        body = (s or "").strip().rstrip("。")
        if not body:
            continue
        pp = _pos(body, plabels)
        ep = _pos(body, elabels)
        place = ""
        if pp is not None and (ep is None or pp <= ep):
            place = gi.station_place(pid, rel_date) or ""
        tail = f"{elabel}由此与{'她' if pfemale else '他'}结怨"
        if date_z:
            tail += f"，{date_z}"
        out.append(f"{'在' + place + '，' if place else ''}{body}，{tail}。")
    return out


def _house_text(facts, p=None):
    """House label of a character, read from facts.house_label (or the profile's cached copy);
    otherwise joins house and branch, directly after a 氏 clan suffix or after a comma."""
    p = p or {}
    lab = p.get("house_label") or (facts or {}).get("house_label") or ""
    if lab:
        return lab
    h = (facts or {}).get("house") or p.get("house") or ""
    b = (facts or {}).get("house_branch") or p.get("house_branch") or ""
    if h and b:
        if h.endswith("氏"):
            return f"{h[:-1]}{b}"
        return f"{h}，{b}"
    return h


def _num1(v, nd=1):
    """Number → one-decimal short string with trailing zeros trimmed; same format the
    protagonist profile uses for treasury gold and monthly income."""
    try:
        return f"{float(v):.{nd}f}".rstrip("0").rstrip(".")
    except Exception:
        return ""


def _marital_row(label, text):
    """Head word for one spouse/concubine list: dropped when the first entry already opens with a
    marriage word of its own (`facts._consort_row_entry` composes 「妻子兼妹妹X」), so the row can
    never read 「妻室妻子兼妹妹X」."""
    if not text:
        return ""
    head = text.split("；")[0].split("、")[0]
    for w in sorted(F.MARITAL_ROW_WORDS["former_concubines"]
                    + F.MARITAL_ROW_WORDS["former_spouses"]
                    + F.MARITAL_ROW_WORDS["primary_spouse"], key=len, reverse=True):
        if head.startswith(w):
            return text
    return f"{label}{text}"


def _pairs_or_text(p, ekey, tkey):
    """[(text, cid)] of one household row: the cid-paired entries the fact layer supplies, else the
    joined row text split back on its separators (each part then has no cid and is never pruned)."""
    ent = p.get(ekey)
    if ent:
        return [(t, c) for t, c in ent if t]
    txt = p.get(tkey) or ""
    if not txt:
        return []
    return [(x, None) for x in re.split("[、；]", txt) if x]


def _household_rows(facts, p, cid, with_real_parentage, spouse_lbl, former_lbl,
                    conc_lbl, former_conc_lbl):
    """The household half of the archive as prunable rows, in the order it is written.

    Each row carries its people as (text, cid) pairs, so a section can drop the relatives its own
    material never names (`_prune_household_rows`). Rows: kind `consort` (the four marital rows,
    which share one sentence), `kids` (one headed block per sex), `kin` (父/母/兄弟姊妹) and `raw`
    (the birth rank, the real father, the wife's other children, the language notes)."""
    rows = []
    for _lbl, _ek, _tk in ((spouse_lbl, "spouse_entries", "spouses"),
                           (former_lbl, "former_spouse_entries", "former_spouses"),
                           (conc_lbl, "concubine_entries", "concubines"),
                           (former_conc_lbl, "former_concubine_entries",
                            "former_concubines")):
        _e = _pairs_or_text(p, _ek, _tk)
        if _e:
            rows.append({"kind": "consort", "header": _lbl, "entries": _e, "text": _tk})
    for _label, _tk, _ek in (("儿子", "children_sons", "child_son_entries"),
                             ("女儿", "children_daughters", "child_daughter_entries")):
        _e = _pairs_or_text(p, _ek, _tk)
        if _e:
            rows.append({"kind": "kids", "header": _label, "entries": _e})
    if not (p.get("children_sons") or p.get("children_daughters")) and p.get("children"):
        _e = _pairs_or_text(p, "child_entries", "children")
        if _e:
            rows.append({"kind": "kids", "header": "子女", "entries": _e})
    # the spouse's children by another parent: own sentence, household article only
    if cid is None and p.get("wife_other_children") and with_real_parentage:
        rows.append({"kind": "raw", "text": p["wife_other_children"]})
    # speech relation: intelligibility or interpreter need decided in facts; the model copies it
    for _t in ([p["language_relation"]] if p.get("language_relation") else []):
        rows.append({"kind": "raw", "text": _t})
    if p.get("language_relations"):
        rows.extend({"kind": "raw", "text": _t} for _t in p["language_relations"])
    elif p.get("language_bridge"):
        rows.append({"kind": "raw", "text": p["language_bridge"]})
    # One relative per sentence: the father, the mother and the sibling list are separate
    # statements, so the sibling list can never be read together with the mother's name.
    # The birth rank (`facts._kin_counts_line`) sits directly behind the row of the parent it
    # counts: the father's for a standard marriage, the mother's for a matrilineal one.
    _fe = _pairs_or_text(p, "father_entries", "father")
    if p.get("father") and _fe:
        _fl = p["father"]
        # the succession line above already gives the father's full appellation (「其父爱尔兰
        # 至高王…」), so the 「父」 row carries only his name then
        if cid is None and p.get("father_name") \
                and any(p["father_name"] in ln for ln in (p.get("succession") or [])):
            _fl = p["father_name"]
        _fl_first = re.split("[、；]", _fl)[0] if _fl else ""
        _fe = [(_fl_first or t, c) for _t, c in _fe]
        rows.append({"kind": "kin", "kin": True, "header": "父", "entries": _fe})
    if p.get("kin_counts") and p.get("kin_counts_parent") != "母亲":
        rows.append({"kind": "raw", "text": p["kin_counts"], "parent": "父"})
    if with_real_parentage and p.get("real_father") \
            and p.get("real_father") != p.get("father"):
        rows.append({"kind": "raw", "text": f"实父{p['real_father']}。"})
    _me = _pairs_or_text(p, "mother_entries", "mother")
    if p.get("mother") and _me:
        rows.append({"kind": "kin", "kin": True, "header": "母", "entries": _me})
    if p.get("kin_counts") and p.get("kin_counts_parent") == "母亲":
        rows.append({"kind": "raw", "text": p["kin_counts"], "parent": "母"})
    # per-person profiles omit siblings; the protagonist's own profile keeps the line
    if cid is None and p.get("siblings"):
        _se = _pairs_or_text(p, "sibling_entries", "siblings")
        if _se:
            rows.append({"kind": "kin", "kin": True, "header": "兄弟姊妹", "entries": _se})
    return rows


def _render_household_rows(rows):
    """Household rows → fact lines, keeping the shape the archive had before the pruning: the four
    marital rows share one 「，」-joined sentence, a child group gets its headed block, every kinship
    row one statement of its own."""
    out = []
    bits = []
    for r in rows:
        _ent = [(t, c) for t, c in (r.get("entries") or []) if t]
        if r.get("kind") == "consort":
            if _ent:
                _row = _marital_row(r.get("header") or "", F.join_consort_entries(_ent))
                if _row:
                    bits.append(_row)
            continue
        if bits:
            out.append("，".join(bits) + "。")
            bits = []
        if r.get("kind") == "kids":
            if _ent:
                out.append(f"{r.get('header')}：")
                out.extend("　" + t for t, _c in _ent)
        elif r.get("kind") == "kin":
            if _ent:
                # A sibling who was also the subject's spouse carries a comma clause
                # （「，曾为其妻」）. Joining that entry to the next name with 「、」 would read the
                # clause onto the next sibling (the 杨献忠 case), so switch to 「；」 as soon as any
                # entry owns a comma — the same rule `Facts.sibling_list` uses.
                sep = "；" if any("，" in t for t, _c in _ent) else "、"
                out.append(f"{r.get('header')}{sep.join(t for t, _c in _ent)}。")
        else:
            _t = r.get("text") or ""
            if _t:
                out.append(_t)
    if bits:
        out.append("，".join(bits) + "。")
    return out


def _person_names(facts, cache, cid):
    """Every written form of one person, longest first. The section material is prose, so the prune
    test of `_prune_household_rows` asks whether the material names the person, not whether it
    carries his id."""
    out = []
    for _src in ((cache.get("characters") or {}).get(str(cid)) or {},
                 (facts.get("characters") or {}).get(str(cid)) or {}):
        for _k in ("name_full", "name_zh", "name", "first_name"):
            _v = _src.get(_k)
            if _v and str(_v) not in out:
                out.append(str(_v))
    _fi = facts.get("_facts")
    if _fi is not None:
        try:
            _v = _fi.name(cid)
            if _v and _v not in out:
                out.append(_v)
        except Exception:
            pass
    return sorted((x for x in out if len(x) >= 2), key=len, reverse=True)


def _mentioned_cids(facts, cache, cids, hay):
    """The subset of cids whose name the section material carries (empty hay keeps none)."""
    if not hay:
        return set()
    return {c for c in cids if c is not None
            and any(n in hay for n in _person_names(facts, cache, c))}


def _prune_household_rows(rows, keep, whole_kin=False):
    """Drop the household rows whose people this section never mentions.

    The archive shipped one identical household block to every article, so a section about rites or
    feuds listed wives, parents and children its prose never names (measured: 1266 B / 24 lines
    repeated into 12 sections of `v107.json`). A person survives when the section's own material or
    its declared member list carries him; a row whose people carry no id is kept as it stands, and
    `whole_kin` keeps the 家世 half (父/母/兄弟姊妹) entire for the boards that write about the
    protagonist's own origin (本纪/交友/仇敌)."""
    out = []
    dropped_parents = set()
    for r in rows:
        if r.get("kind") in ("consort", "kids", "kin"):
            _ent = [(t, c) for t, c in (r.get("entries") or []) if t]
            if not _ent:
                continue
            if r.get("kin") and whole_kin:
                out.append(r)
                continue
            if not r.get("kin"):
                _kept = [(t, c) for t, c in _ent if c is None or c in keep]
            else:
                _kept = [(t, c) for t, c in _ent if c is None or c in keep]
            if r.get("kin") and not _kept and any(c is not None for _t, c in _ent):
                dropped_parents.add(r.get("header"))
            if _kept:
                r = dict(r)
                r["entries"] = _kept
                out.append(r)
        else:
            _par = r.get("parent")
            if _par and _par in dropped_parents:
                continue
            out.append(r)
    return out


def _profile_lines(facts, cid=None, with_real_parentage=False,
                   with_private_chains=False, scope=None, with_death=True,
                   with_court=True, household_split=False, household_rows=None):
    """Profile of the protagonist (cid=None) or of character cid → one prose line per fact class;
    scope = kin register; with_real_parentage/with_private_chains add lineage facts; with_court/with_death suppress court and death data.
    household_split additionally returns the household lines apart: (identity, household, tail)."""
    if cid is None:
        p = facts["protagonist"]
    else:
        p = (facts["characters"].get(str(cid)) or {})
    lines = []
    name = p.get("name") or p.get("name_zh") or ""
    # head comes from the facts-side person_label, re-read at as_of (a cached label reflects the last government form).
    _fi = facts.get("_facts")
    _anchor = facts.get("as_of")
    _tid = cid if cid is not None else facts.get("player_id")
    head = ""
    if _fi is not None and cid is not None:
        head = _fi.person_label(cid, date=_anchor, style="brief") or ""
    head = head or p.get("label") or name
    if not p.get("label"):
        if p.get("office"):
            head = f"{p['office']}{name}"
        elif p.get("prince"):
            head = f"{p['prince']}{name}"
    if scope is not None and _fi is not None and _tid is not None:
        _tagged = _fi.kin_attrib_label(_tid, date=_anchor, style="brief",
                                       scope=scope, base=head)
        if _tagged:
            head = _tagged
    # the profile's kin line already names father, mother, children and spouse, so those relatives claim
    # no further attributive; seed only when the profile is the board subject, not a relative's own profile.
    if scope is not None and _fi is not None and _tid is not None \
            and _tid == scope.subject:
        scope.seed(p.get("kin_ids"), _fi)
    bits = []
    h = _house_text(None, p)
    # the subject's own name line omits the house word, which the shared prefix already carries
    _dup_house = bool(cid is None and p.get("house_label"))
    if h and not _dup_house and (p.get("house_branch") or h not in name):
        bits.append(h)
    if p.get("culture"):
        bits.append(p["culture"])
    if p.get("faith"):
        bits.append(f"信{p['faith']}")
    # Birth date and birth place share ONE bit ("880年8月4日生于平安京"): while the place sat on a bare
    # line of its own seven rows below, the model stitched the two rows together by hand and wrote
    # 「生于…，地点是X」/「出生地是X」 (方案 v121 §1).
    _bp_head = p.get("birth_place") or ""
    if p.get("birth"):
        bits.append(f"{p['birth']}生于{_bp_head}" if _bp_head else f"生于{p['birth']}")
    elif _bp_head:
        bits.append(f"生于{_bp_head}")
    if p.get("court_service"):
        bits.append(p["court_service"])
    if p.get("motto"):
        bits.append(f"家训「{p['motto']}」")
    # rank and blood relation from facts.consort_of_line, else names sharing a house and a generation character read as siblings
    if cid is not None and p.get("consort_rel"):
        bits.append(p["consort_rel"])
    lines.append(f"{head}，{'，'.join(bits)}。" if bits else f"{head}。")
    # co-ruler identity (game co_ruler rule), own sentence
    if p.get("co_ruler"):
        lines.append(p["co_ruler"])
    if p.get("culture_history"):
        lines.append(p["culture_history"])
    for ln in (p.get("house_history") or []):
        if ln:
            lines.append(ln)
    if p.get("house_head"):
        lines.append(f"家主：{p['house_head']}。")
    for ln in (p.get("succession") or []):
        if not ln:
            continue
        # with_death=False drops the successor line too: it carries the protagonist's death date
        if not with_death and str(ln).startswith("后任："):
            continue
        lines.append(ln)
    if p.get("language_line"):
        lines.append(p["language_line"])
    if p.get("traits"):
        lines.append(f"为人：{p['traits']}。")
    if p.get("trait_history"):
        lines.append(f"特质履历：{p['trait_history']}。")
    # conversion steps: the name line carries only the current faith
    if p.get("faith_history"):
        lines.append(f"信仰履历：{p['faith_history']}。")
    # birth name once, for those renamed on accession: every display face uses the new name.
    if p.get("birth_name"):
        lines.append(f"本名：{p['birth_name']}。")
    # personal tenets: sequence assembled in facts (facts.personal_tenet_lines), landed rulers only
    if p.get("personal_tenets"):
        lines.append(f"个人教义：{p['personal_tenets']}")
    if p.get("merchant_company"):
        _co = []
        if p.get("government"):
            _co.append(f"政体{p['government']}")
        if p.get("company_name"):
            if p.get("company_since"):
                _co.append(f"{p['company_since']}起经营{p['company_name']}")
            else:
                _co.append(f"经营{p['company_name']}")
        if p.get("company_seat"):
            _co.append(f"商会设于{p['company_seat']}")
        if _co:
            lines.append("，".join(_co) + "。")
    elif p.get("landless"):
        camp_bits = []
        if p.get("camp_name"):
            camp_bits.append(f"营{p['camp_name']}")
        if p.get("camp_laws"):
            camp_bits.append(f"营规{p['camp_laws']}")
        if p.get("camp_strength"):
            camp_bits.append(f"营力{p['camp_strength']}")
        if p.get("camp_county"):
            loc = [f"现驻{p['camp_county']}"]
            if p.get("camp_county_holder"):
                loc.append(f"{p['camp_county_holder']}执掌")
            if p.get("camp_liege_chain"):
                loc.append(f"其上为{p['camp_liege_chain']}")
            if p.get("camp_top_liege"):
                loc.append(f"最高领主为{p['camp_top_liege']}")
            camp_bits.append("，".join(loc))
        if camp_bits:
            lines.append("，".join(camp_bits) + "。")
        elif p.get("government"):
            lines.append(f"以{p['government']}之身行事。")
    else:
        gov = ""
        if p.get("government"):
            gov = f"政体{p['government']}"
        if p.get("ruler_since"):
            gov = (gov + "，" if gov else "") + f"{p['ruler_since']}起执掌一方"
        if p.get("domain"):
            cap = f"，治所{p['capital']}" if p.get("capital") else ""
            gov = (gov + "，" if gov else "") + f"直辖{p.get('domain_count', '')}地：{p['domain']}{cap}"
        if p.get("vassal_count") is not None and with_court:
            gov = (gov + "，" if gov else "") + f"封臣{p['vassal_count']}人"
        # provisions arrive as a band word from facts.provisions_band (facts gates by domicile, drops zeros).
        if p.get("provisions_word"):
            gov = (gov + "，" if gov else "") + p["provisions_word"]
        if gov:
            lines.append(gov + "。")
        # estate identity, kept apart from the camp line (a camp wanders, an estate is rooted)
        if p.get("estate_name"):
            # holder named in a main clause, never a parenthetical appositive (project rule)
            _place = f"，庄园在{p['estate_place']}" if p.get("estate_place") else ""
            _since = f"{p['estate_since']}立" if p.get("estate_since") else ""
            if p.get("estate_holder"):
                lines.append(f"{_since}{p.get('estate_word') or '家族庄园'}"
                             f"「{p['estate_name']}」，主人称{p['estate_holder']}"
                             f"{_place}。")
            else:
                lines.append(f"{_since}{p.get('estate_word') or '家族庄园'}"
                             f"「{p['estate_name']}」{_place}。")
    # v122 (user): the retainer roster line ("廷中/营中/帐下僚属任职：…") is gone; each retainer's
    # office now rides on his own name wherever the timeline or a section mentions him.
    if p.get("court_position"):
        lines.append(f"在主角处任{p['court_position']}。")
    # court office granted to the protagonist himself, opposite the roster above (cid is None)
    if cid is None and p.get("court_office") and with_court:
        lines.append(f"朝廷职位：{p['court_office']}。")
    # spouse labels follow the profile subject's sex
    fem = bool(p.get("female"))
    spouse_lbl = "夫婿" if fem else "妻室"
    former_lbl = "前夫" if fem else "前妻"
    conc_lbl = "男宠" if fem else "妾"
    former_conc_lbl = "前男宠" if fem else "前妾"
    # Consorts and children are two sentences: one run of 「，」 put the subject's wives and the
    # children in one statement, and the last wife then read as the mother of the names that
    # followed her -- her own two husbands among them (docs/方案_v104 问题 6-A).
    # The household run starts here: from the spouse rows through the kin rows. It is the half of the
    # archive that boards which do not write about a family (礼仪志/宝物志/历代记…) never use, so it
    # ships apart from the identity half (`_wants_household_block`).
    _hh_start = len(lines)
    # The household half is built as prunable rows: a section drops the relatives its own material
    # never names (`_prune_household_rows`), so one identical block no longer rides along to every
    # article of the family. The rendered text is byte-identical to the flat form above.
    _rows = _household_rows(facts, p, cid, with_real_parentage, spouse_lbl, former_lbl,
                            conc_lbl, former_conc_lbl)
    if household_rows is not None:
        household_rows.extend(_rows)
    lines.extend(_render_household_rows(_rows))
    _hh_end = len(lines)
    # Barony-level place of death, same source as the assassin article's victim_place; with_death=False
    # drops it. The birth place no longer gets a row of its own (it rides on the identity line above,
    # 方案 v121 §1), so a person with a birth place and no death place produces no row here at all.
    _dp = (p.get("death_place") or "") if with_death else ""
    # a protagonist-killer's death sentence already ends with the place (facts._death_sentence_body)
    if _dp and _dp in (p.get("death") or ""):
        _dp = ""
    if _dp:
        lines.append(f"死于{_dp}。")
    # birth mother's standing (not the child's origin), inner-household articles only, as its own sentence
    if with_real_parentage and p.get("mother_note"):
        lines.append(p["mother_note"])
    if p.get("clan_line"):
        lines.append(p["clan_line"])
    if p.get("government_change"):
        lines.append(p["government_change"])
    # title history: the colon keeps the years from running into the label
    if p.get("titles_held"):
        lines.append(f"历任：{p['titles_held']}。")
    # seat-clearing note: predecessors who died by the protagonist's hand; inner-household articles only
    if with_real_parentage and p.get("seat_note"):
        lines.append(p["seat_note"])
    if p.get("dynastic_cycle"):
        lines.append(p["dynastic_cycle"] + "。")
    # a status whose text starts with a year merges with the "now" prefix into a prose sentence
    if p.get("status"):
        st = p["status"]
        lines.append(("现" + st) if st.startswith("年") else f"现状：{st}")
    # a death on the road folds departure/origin/destination/purpose into one sentence (transit_death_clause)
    if p.get("death") and with_death:
        lines.append(p["death"])
    # lineage-revealing dramatic facts enter the internal tier only
    df = list(p.get("dramatic_facts") or [])
    if with_private_chains:
        df += [x for x in (p.get("dramatic_facts_private") or []) if x not in df]
    if df:
        lines.append("戏剧性事件：" + "；".join(
            str(x).rstrip("。") for x in df) + "。")
    if household_split:
        return lines[:_hh_start], lines[_hh_start:_hh_end], lines[_hh_end:]
    return lines


def _subject_facts(facts, cid, scope=None):
    """Profile lines plus events for one character (friend/foe), public tier: no real father.
    With scope passed, this profile's lineage line pre-claims the board's kin slots (KinScope.seed)."""
    p = facts["characters"].get(str(cid)) or {}
    lines = _profile_lines(facts, cid, scope=scope)
    events = p.get("events") or []
    return lines, events


def _timeline_texts(facts, names=None, types=None):
    """Timeline texts filtered by person name or event type (ids are never included)."""
    out = []
    for e in facts["timeline"]:
        if types and e["type"] not in types:
            continue
        if names and not any(n and n in e["text"] for n in names):
            continue
        out.append(e["text"])
    return out


# Natural paragraphing of the six year-list fact blocks (sends only; the appendix table is rendered
# by `_appendix_text`): header lines stay alone, event lines group by ≤4 lines and a ≤5-year span,
# joined on a semicolon with the date first; lines are sanitized before grouping.
_PARAGRAPH_BLOCKS = ("大事年表", "相关年表", "朝局动态", "传主行迹",
                     "本板块大事", "家族恩怨")
_PARA_MAX_LINES = 4
_PARA_MAX_YEAR_GAP = 5
_PARA_EVENT_RE = re.compile(r"^\s*(\d{3,4})年")


def _paragraphize_fact_lines(lines):
    """Year-list block lines → paragraphs (event lines grouped, headers left alone).
    Returns a line list, with an empty string between paragraphs."""
    out, buf, last_year, first = [], [], None, True
    _EV = _PARA_EVENT_RE

    def _flush():
        nonlocal buf, last_year
        if buf:
            if not first_flag[0]:
                out.append("")
            seg = []
            for ln in buf:
                t = ln.strip()
                seg.append(t.rstrip("。"))
            out.append("；".join(seg) + "。")
            first_flag[0] = False
        buf, last_year = [], None

    first_flag = [True]
    for ln in lines:
        m = _EV.match(ln or "")
        if not m:
            _flush()
            if (ln or "").strip():
                if not first_flag[0]:
                    out.append("")
                out.append((ln or "").rstrip())
                first_flag[0] = False
            continue
        y = int(m.group(1))
        if buf and (len(buf) >= _PARA_MAX_LINES
                    or (last_year is not None and abs(y - last_year) > _PARA_MAX_YEAR_GAP)):
            _flush()
        buf.append(ln)
        last_year = y
    _flush()
    return out


def _render_block(title, lines):
    """Fact block → text, non-empty lines only, sanitized on the way out (a bare key drops the
    line and audits it); year-list blocks are paragraphized by `_paragraphize_fact_lines`."""
    body = [x for x in lines if x]
    if not body:
        return ""
    if title in _PARAGRAPH_BLOCKS:
        safe = [F.sanitize_fact_text(x, where=title) for x in body]
        safe = [x for x in safe if x]
        if safe:
            return F.sanitize_fact_text(
                f"{title}\n" + "\n".join(_paragraphize_fact_lines(safe)),
                where=title)
    return F.sanitize_fact_text(f"{title}\n" + "\n".join(body), where=title)


def _set_block(blocks, key, text):
    """Set the block key only when there is material: placeholder strings ("no record of
    X") would enter the prompt, cost tokens and get copied into the article."""
    if text:
        blocks[key] = text


# Assassin article scope: a victim is named with his office, plus kin and marriage/love memories only;
# his other life events (accession, war, exams) stay out.
_MARRIAGE_TYPES = {
    "married", "grand_wedding_completed_guest", "broke_up_lovers",
    "became_lovers", "had_sex", "spouse_died", "divorced",
}
# Legacy station annotations inside a death sentence (protagonist's whereabouts; victim's place of
# death) are stripped first, since the archive lines render them on their own; all three historic forms count.
_STATION_RE = re.compile(r"(?:（(?:时主角驻|死于)[^）]*）|，死于[^，。；]*)")


def _strip_station(s):
    return _STATION_RE.sub("", s or "")


def _kin_tag(facts, scope, cid, base, date=None):
    """Adds a kin attributive to the title base, first appearance on this board only; base comes
    from the caller (a victim's title is dated at his death, never recomputed at as_of)."""
    if scope is None or cid is None or not base:
        return base
    fi = facts.get("_facts")
    if fi is None:
        return base
    return fi.kin_attrib_label(cid, date=date, style="brief", scope=scope,
                               base=base) or base


def _assassin_lead_line(k, facts=None, scope=None):
    """One roster line of the assassin article's opening (victim: title, uprising, death); blood
    relatives share a line, an uprising leader carries his home prefecture, first mention gets a kin attributive."""
    nm = k.get("name") or ""
    off = k.get("office") or ""
    plain = k.get("label") or (f"{off}{nm}" if off else nm)
    disp = _kin_tag(facts, scope, k.get("id"), plain)
    db = k.get("death") or ""
    # the death sentence is built from the *untagged* label, so the prefix match runs on `plain`
    # first: a path word in front of the label (「领主的姐姐曹飞燕」) would otherwise leave
    # 「曹飞燕，曹飞燕死于…」 behind
    for _p in (plain, nm, disp):
        if _p and db.startswith(_p + "死于"):
            db = "死于" + db[len(_p) + 2:]  # drop the "title + died at" prefix
            break
    db = _strip_station(db)  # the compressed opening roster carries no station annotation
    base = (k.get("uprising") or {}).get("base") or ""
    if base:
        db = f"{base}起事；{db}" if db else f"{base}起事。"
    grp = list(k.get("group") or [])
    if grp:
        disps = [disp] + [g.get("label") or g.get("name") or "" for g in grp]
        disps = [d for d in disps if d]
        note = k.get("kin_note") or ""
        tail = "；".join(x for x in (note, db) if x)
        return f"死者：{'、'.join(disps)}，{tail}" if tail \
            else f"死者：{'、'.join(disps)}"
    return f"死者：{disp}，{db}" if db and not F.is_unknown(db) \
        else f"死者：{disp}"


def _victim_place_of(e):
    return (e.get("victim_place") or "").strip()


def _victim_death_when(e):
    """`{death date}在{place}{cause}` for one victim, or the fact layer's sentence when the save
    records no death date. The place is a clause of the same sentence, never a line of its own."""
    date = (e.get("death_date_cn") or "").strip()
    if not date:
        db = _strip_station(e.get("death") or "")
        for _p in (e.get("label"), e.get("name")):
            if _p and db.startswith(_p + "死于"):
                db = "死于" + db[len(_p) + 2:]
                break
        return db if db and not F.is_unknown(db) else ""
    place = _victim_place_of(e)
    cause = (e.get("death_clause") or "").strip()
    out = f"{date}在{place}" if place else date
    return out + cause if cause else out


def _victim_merged_line(k, facts, disp, plain=None):
    """`死者：{身份}{死者}，{死日}在{地点}{死法}，享年{N}岁。`
    One merged sentence (user 2026-10-06): the identity word, the place and the age ride along the
    death date instead of filling separate lines. A piece the save does not record is omitted
    whole, and a victim with no death date keeps the fact layer's own sentence.

    The identity word and the kin-tagged label draw on the same relation source, so carrying both
    repeats it (「…的同族兄弟兼仇敌同族兄弟兼仇敌户部尚书石从古」, user 2026-10-08): with an
    identity the plain label `plain` follows it, and the kin-tagged `disp` stands in only when no
    identity was resolved.

    Every victim here was killed by the subject and the line already speaks of him, so the
    identity is written without a 「{主角}的」 prefix (user 2026-10-27)."""
    ident = (k.get("identity") or "").strip()
    who = (plain or disp) if ident else disp
    subject = f"{ident}{who}" if ident else who
    body = _victim_death_when(k)
    if not body:
        bd = k.get("birth") or ""
        return f"死者：{subject}，生于{bd}" if bd else f"死者：{subject}"
    age = k.get("age")
    if isinstance(age, int) and (k.get("death_date_cn") or "").strip():
        body += f"，享年{age}岁"
    return f"死者：{subject}，{body}。"


def _assassin_kill_lines(facts, cache, k, scope=None):
    """Archive lines for one victim (or a kin group): office + name, birth/death, kin, marriage;
    returns 死者：… entries. Grouped kin share a line, and the first mention carries a kin tag."""
    lines = []
    grp = list(k.get("group") or [])
    nm = k["name"]
    off = k.get("office") or ""
    plain = k.get("label") or (f"{off}{nm}" if off else nm)
    # A victim with an identity word is merged with `plain` (the identity already states the tie),
    # so claiming a kin label here would consume the section quota without ever reaching the text.
    ident = (k.get("identity") or "").strip()
    disp = plain if (ident and not grp) else _kin_tag(facts, scope, k.get("id"), plain)
    if grp:
        disps = [disp] + [g.get("label") or g.get("name") or "" for g in grp]
        disps = [d for d in disps if d]
        note = k.get("kin_note") or ""
        # the group shares one death date, so the merged sentence carries the leader's place and no
        # age (the members' ages differ); the members' own rows come only when a place differs
        tail = "；".join(x for x in (note, _victim_death_when(k)) if x)
        lines.append(f"死者：{'、'.join(disps)}，{tail}" if tail
                     else f"死者：{'、'.join(disps)}")
    else:
        lines.append(_victim_merged_line(k, facts, disp, plain))
    # a kin group's members may die in different places: a member whose barony differs from the
    # leader's keeps his own row, so the merged sentence above never claims his place
    for e in (grp if grp else []):
        vp = _victim_place_of(e)
        if vp and vp != _victim_place_of(k):
            lines.append(f"{e.get('name') or ''}死于{vp}。")
    # an uprising's true place (capital → prefecture) on its own line, else the dead move home
    for e in [k] + grp:
        ul = (e.get("uprising_line") or "").strip()
        if ul:
            lines.append(ul)
    # kin from the cache's family records; grouped kin share both parents, spouses are per person
    def _fam_of(e):
        return ((cache.get("characters") or {}).get(str(e.get("id"))) or {}) \
            .get("family") or {}

    def _fids(e, key):
        out = set()
        for x in (_fam_of(e).get(key) or []):
            try:
                out.add(int(x))
            except (TypeError, ValueError):
                continue
        return out

    # kin-line wording: the spouse slot follows the deceased's sex; father/mother and children
    # carry their own slot word (see below)
    _fi = facts.get("_facts")

    def _gword(subject, other, kind):
        if _fi is not None:
            return _fi.kin_word_gendered(subject, other, kind)
        return {"spouse": "妻", "former": "前妻",
                "concubine": "妾", "f_concubine": "前妾"}.get(kind, "")

    bits = []
    seen_bits = set()
    if grp:
        for key, label in (("father", "父"), ("mother", "母")):
            sets = [s for s in (_fids(e, key) for e in [k] + grp) if s]
            common = set.intersection(*sets) if sets else set()
            for x in sorted(common):
                # parents are listed by name alone: their birth years said nothing about the
                # victim's own lifespan and padded the row (user 2026-10-08)
                bits.append(f"{label}{_kin_or(facts, cache, x)}")
        for e in [k] + grp:
            _seen_sp = set()      # one relationship word per spouse (see single-subject branch)
            for key, kind in (("primary_spouse", "spouse"), ("spouse", "spouse"),
                              ("former_spouses", "former"),
                              ("concubine", "concubine")):
                for x in (_fam_of(e).get(key) or []):
                    try:
                        x = int(x)
                    except (TypeError, ValueError):
                        continue
                    if x in _seen_sp:
                        continue
                    _seen_sp.add(x)
                    b = f"{e.get('name')}之{_gword(e.get('id'), x, kind)}" \
                        f"{_kin_or(facts, cache, x)}"
                    if b not in seen_bits:
                        seen_bits.add(b)
                        bits.append(b)
    else:
        fam = _fam_of(k)
        for key, label in (("father", "父"), ("mother", "母")):
            for x in (fam.get(key) or []):
                try:
                    x = int(x)
                except (TypeError, ValueError):
                    continue
                bits.append(f"{label}{_kin_or(facts, cache, x)}")
        _seen_sp = set()
        # one relationship word per person: `family_data.former_spouses` also lists current spouses, so
        # dedupe by id (the two built strings differ); pick order is the loop order, primary spouse first.
        for key, kind in (("primary_spouse", "spouse"), ("spouse", "spouse"),
                          ("former_spouses", "former"),
                          ("concubine", "concubine")):
            for x in (fam.get(key) or []):
                try:
                    x = int(x)
                except (TypeError, ValueError):
                    continue
                if x in _seen_sp:
                    continue
                _seen_sp.add(x)
                lbl = _gword(k.get("id"), x, kind)
                b = f"{lbl}{_kin_or(facts, cache, x)}"
                if b not in seen_bits:
                    seen_bits.add(b)
                    bits.append(b)
    # children sit alongside father/mother, so "husband X, daughter Y" holds within one record.
    for e in [k] + grp:
        kids = _fids(e, "child")
        if not kids:
            continue
        if _fi is not None:
            try:
                kids = set(F._asof_ids(_fi, sorted(kids)))
            except Exception:
                pass
        # the 子/女 word opens a same-sex run and the rest of the run is listed by name alone
        # (user 2026-10-08): 「子朱俭、朱师尹、女朱琼」 keeps the sexes apart without repeating the
        # slot word before every child
        prev_female = None
        for x in sorted(kids):
            kf = ((cache.get("characters") or {}).get(str(x)) or {}).get("female")
            lbl = "" if kf == prev_female else ("女" if kf else "子")
            b = f"{lbl}{_kin_or(facts, cache, x)}"
            prev_female = kf
            if b not in seen_bits:
                seen_bits.add(b)
                bits.append(b)
    if bits:
        lines.append("亲缘：" + "、".join(bits))
    # romance: match by **memory type** (`event_types`, from facts._killed_by_player), since reworded love
    # sentences drop the keyword and would vanish whole; a missing event_types (old snapshot) falls back to keywords.
    _MAR_TYPES = ("married", "became_lovers", "became_lovers_spouse",
                  "had_sex", "had_sex_spouse", "broke_up_lovers", "spouse_died")
    _MAR_WORDS = ("成婚", "相恋", "私情", "分手", "丧偶", "离婚", "强迫", "半推半就")
    mar = []
    for e in [k] + grp:
        ev = e.get("events") or []
        et = e.get("event_types") or []
        for i, x in enumerate(ev):
            if i < len(et):
                if et[i] in _MAR_TYPES or F.is_sex_memory(et[i]):
                    mar.append(x)
            elif any(m in x for m in _MAR_WORDS):
                mar.append(x)
    # per person, at most 3 lines — 19 people in a cluster would otherwise flood the roster
    if len(mar) > 3:
        mar = mar[-3:]
    if mar:
        lines.append("婚恋与强迫之事：" if any(
            ("强迫" in x or "半推半就" in x) for x in mar) else "婚恋：")
        lines.extend("  " + e for e in mar)
    return lines


def _kin_or(facts, cache, cid):
    """Kin appellation: Facts.kin_label (former/current title + name) first,
    falling back to the unified display-name chain."""
    try:
        fi = facts.get("_facts")
        if fi is not None:
            nm = fi.kin_label(cid)
            if nm:
                return nm
    except Exception:
        pass
    return _name_or(facts, cache, cid)


def _name_or(facts, cache, cid):
    """Character name: archive entry first, then Facts' name_with_regnal (family name / epithet /
    lineage, with its own fallbacks), then the plain cache name last so kin keep their surname."""
    try:
        p = (facts.get("characters") or {}).get(str(cid)) or {}
        if p.get("name"):
            return p["name"]
    except Exception:
        pass
    try:
        fi = facts.get("_facts")
        if fi is not None:
            nm = fi.name_with_regnal(cid)
            if nm:
                return nm
    except Exception:
        pass
    try:
        r = ((cache.get("characters") or {}).get(str(cid)) or {})
        nm = r.get("name_full") or r.get("name_zh") or ""
        if nm:
            return nm
    except Exception:
        pass
    return "某人"


# multi-character words marking "kinship already stated": 「其父」/「其兄」 side references and 「妻室」/「子」
# markers; single characters (子/女/父/母) stay out, since titles like 皇子/国皇女 would collide.
_KIN_MARKS = (
    "其父", "其母", "其子", "其女", "其兄", "其弟", "其姊", "其妹", "其妻",
    "其夫", "其配偶", "其岳父", "其女婿", "其儿媳", "其姻亲兄弟", "其姻亲姊妹",
    "其继子", "其继女", "妻室", "夫婿", "男宠", "前妻", "前夫", "前妾",
    "前男宠", "子女", "实父", "兄弟姊妹", "岳父", "女婿", "儿媳",
    "姻亲兄弟", "姻亲姊妹", "继子", "继女",
)
# the facts side writes the relation into the sentence itself, so every multi-character kin word counts as stated
_KIN_MARKS = tuple(sorted(set(_KIN_MARKS) | {w for w in F.kin_texts() if len(w) >= 2},
                          key=len, reverse=True))
# generic non-blood relation words in death sentences count as stated too
_KIN_MARKS = tuple(sorted(set(_KIN_MARKS) | {"亲属", "仇人", "友人", "情人",
                                             "灵魂伴侣", "挚友", "死敌", "生父"}
                          | set(F.RELATION_WORDS.values()),
                          key=len, reverse=True))
_KIN_MARK_RE = re.compile("|".join(_KIN_MARKS))


def _names_for_line(facts, line):
    """(cid, appellation) pairs registered for this line, the in-line offset and the matched bare
    sentence; a miss retries the suffixes after a punctuation mark (at most 24 chars)."""
    idx = facts.get("name_index") or {}
    hit = idx.get(line)
    if hit is not None:
        return hit, 0, line
    for i in range(len(line) - 1):
        if i >= 24:
            break
        if line[i] in "，；。、 ":
            hit = idx.get(line[i + 1:])
            if hit is not None:
                return hit, i + 1, line[i + 1:]
    return None, 0, None


def _kin_tag_line(facts, scope, line):
    """Prefix the first in-line mention of each name with its kin word (a line out of quota, with no
    kin word, or with the relation stated is unchanged); facts["line_owner"] re-bases third-party words."""
    if scope is None or not line:
        return line
    fi = facts.get("_facts")
    if fi is None:
        return line
    names, off, key = _names_for_line(facts, line)
    if not names:
        return line
    # this line's subject (unregistered → the article subject); the table sits in the facts dict, so a
    # snapshot rerun recomputes the same words from the original data.
    owner = (facts.get("line_owner") or {}).get(key) if key else None
    # the day this line is about, when the fact layer registered one: relations are read as of it,
    # so a tie formed later never words an earlier sentence (v125)
    line_date = (facts.get("line_date") or {}).get(key) if key else None
    # counterpart whose relation the sentence already states → no attributive, which would add
    # "married husband X"-style redundancy
    stated = set((facts.get("line_stated") or {}).get(key) or ()) if key else set()
    scan = off
    for cid, label in names:
        if not label:
            continue
        if cid in stated:
            continue
    # entries may mention it as a third party
        if cid == scope.subject:
            continue
        i = line.find(label, scan)
        if i < 0:
            # the index records words as built; some never reach the final sentence, so a miss claims no quota
            continue
        # a kin word already at that spot states the relation: no insert, no quota. Must run before `word_for`
        if _KIN_MARK_RE.search(line[max(off, i - 12):i]):
            scan = i + len(label)
            continue
        # third-party name → relative to the line subject; the line's own subject → the article subject
        _subj = scope.subject
        if owner is not None and int(cid) != owner:
            _subj = owner
        w = scope.word_for(cid, fi, subject=_subj, date=line_date)
        if not w:
            scan = i + len(label)
            continue
        line = f"{line[:i]}{w}{line[i:]}"
        scan = i + len(w) + len(label)
    return line


def _tag_blocks(facts, scope, blocks):
    """Add kin attributives to already-built blocks in block order, idempotently, ahead of the roster
    and victim-line passes, so quotas are consumed in reading order."""
    if scope is None:
        return blocks
    for k, v in list(blocks.items()):
        if not isinstance(v, str) or k in scope.tagged:
            continue
        scope.tagged.add(k)
        blocks[k] = "\n".join(_kin_tag_line(facts, scope, ln)
                              for ln in v.split("\n"))
    return blocks


def _article_subject(facts, cache, key):
    """Subject id behind this article's kin attributives: the friend/enemy themself for a subject
    article, else the protagonist id — not `article["subject"]`, which is a name string."""
    pid = facts.get("player_id")
    if key == "friend":
        try:
            return _pick_friend(cache, as_of=facts.get("as_of"))[0]
        except Exception:
            return pid
    if key == "enemy":
        try:
            return _enemy_for_facts(facts, cache)
        except Exception:
            return pid
    return pid


# Boards whose sections write about the protagonist's household. The other boards state no wife,
# child or parent (style.py's section requirements never ask for one), so the household half of the
# archive would only spend tokens and pull the model's attention there: 礼仪志 wrote a roster of
# wives and daughters into a section about rites and doctrine.
_HOUSEHOLD_BOARD_KEYS = ("benji", "jiashi", "secrets", "qizu", "feuds")


def _wants_household_block(key, subject=None):
    """Whether an article receives the household half of the protagonist archive. The subject
    articles (friend/enemy) print the protagonist file only in the no-subject fallback, where the
    archive is the article's own material, so they keep both halves there."""
    if key in _HOUSEHOLD_BOARD_KEYS:
        return True
    return key in ("friend", "enemy") and subject is None


def _article_facts(facts, cache, key, section=None):
    """Fact text blocks for one article, as {block name: text}; the assassin article slices by board
    (compressed roster for the lead, time slice per chronicle) and keys a local per-call KinScope."""
    pid = facts.get("player_id")
    pname = (facts["protagonist"] or {}).get("name") or ""
    blocks = {}
    _hh_rows = []
    _hh_wanted = False
    subject = _article_subject(facts, cache, key)
    scope = F.KinScope(subject) if subject is not None else None
    # profile and year-by-year digest ship per article; the internal file (「实父X」 plus the reveal chain) goes only to
    # the household-interior articles (jiashi / secrets / qizu), the rest get the public file.
    private_boards = ("jiashi", "secrets", "qizu")
    # the two subject articles override the 「传主档案」 block with their own file
    if key not in ("friend", "enemy") or subject is None:
        # dynasty-chronicle sections get no protagonist profile, else the model moves that household onto the
        # earlier reigns; the lead section keeps the profile.
        _mid_sec = _sec_key(section) not in ("lead", None)
        if not (key == "chaoju" and _mid_sec):
            # the identity half ships to every board (its bytes stay identical, so the request keeps
            # its cacheable prefix); the household half only to `_wants_household_block`
            _ident, _home = _protagonist_archive_lines(
                facts, private=key in private_boards, scope=scope,
                # the assassin article gets no protagonist death year (death/successor lines)
                with_death=(key != "assassins"),
                # the dynasty-chronicle article gets no court details (vassals / council / offices)
                with_court=(key != "chaoju"), household=True, household_rows=_hh_rows)
            _set_block(blocks, "传主档案", "\n".join(_ident))
            if _wants_household_block(key, subject) and _hh_rows:
                # The household block keeps its slot in the material order, but is filled at the end
                # of this function: the pruning asks which of its people this section's own material
                # names, and that material is built below (v109 §2.2).
                blocks["传主家室"] = ""
                _hh_wanted = True
    if key == "benji":
        # lead and chronicle sections take disjoint module slices; 【大事年表】 carries the year anchors
        sk = _sec_key(section)
        # 《本纪》 records the protagonist's own children only: a spouse's children by another man belong to
        # 《家室列传》 and 《阴私录》 instead, as the wife's children.
        tl_events = [e for e in F.slice_events(facts.get("timeline") or [], key, sk,
                                               exclude=_has_assassins(facts))
                     if e.get("own_birth") is not False]
        tl = [e["text"] for e in tl_events]
        _set_block(blocks, "大事年表", "\n".join(tl))
        link = _murder_link_line(facts, key, sk)
        if link:
            blocks["说明"] = link
    elif key in ("friend", "enemy"):
        sk = _sec_key(section)
        cid = subject
        if cid is not None:
            lines, events = _subject_facts(facts, cid, scope)
            if sk == "lead":
                blocks["传主档案"] = "\n".join(lines)
            else:
                _prof = facts.get("characters", {}).get(str(cid)) or {}
                ev = list(_prof.get("events_subjectless") or events)
                _death = (_prof.get("death") or "").strip()
                if _death and _death not in ev:
                    ev.append(_death)
                _set_block(blocks, "传主行迹", "\n".join(ev))
                # the only outlet for sexual matter, which the profile and public timeline blocks exclude
                _gi = facts.get("_facts")
                if _gi is not None:
                    try:
                        _sx = _gi.sex_mem_lines(cid, as_of=facts.get("as_of"),
                                                player=facts.get("player_id"))
                    except Exception:
                        _sx = []
                    _set_block(blocks, "强迫之事", "\n".join(_sx))
                tl = F.slice_events(facts.get("timeline") or [], key, sk,
                                    exclude=_has_assassins(facts))
                # subject articles list only events the subject took part in, so third parties stay out
                tl = _subject_events(facts, key, tl, cid)
                tl = [e["text"] for e in tl]
                if tl:
                    blocks["相关年表"] = "\n".join(tl)
            # reasons for a friendship or feud; how the bond formed belongs to the lead article
            if sk == "lead" and key == "friend":
                fcid, is_fallback = _pick_friend(cache, as_of=facts.get("as_of"))
                if cid == fcid and is_fallback:
                    blocks["说明"] = ("传主与主角没有结友的记录，本传按同朝共事的关系立传，"
                                      "以传主的生平为主。")
                else:
                    rs = _relation_reasons(facts, cache, cid, _friend_types())
                    gi = facts.get("_facts")
                    gr = []
                    if gi:
                        gr = gi.relation_reasons(
                            cid, ("friend", "best_friend", "soulmate",
                                  "blood_brother"))
                    all_r = gr + [x for x in rs if x not in gr]
                    if all_r:
                        blocks["结友缘由"] = "；".join(all_r)
            elif sk == "lead":
                rs = _relation_reasons(facts, cache, cid, _enemy_types())
                # game relation reasons first (rival/grudge/nemesis), then computed causes
                # (kinsman murdered / spouse unfaithful / cuckoo heir) to fill the gaps
                gi = facts.get("_facts")
                causes = []
                if gi:
                    rd = _enemy_dates(cache).get(cid)
                    feud = _feud_sentences(
                        facts, cache, cid,
                        gi.relation_reasons(cid, ("rival", "grudge", "nemesis")),
                        rd)
                    causes.extend(feud)
                    if feud:
                        rs = [x for x in rs
                              if not re.search(r"(结怨|结仇|死敌)", x or "")]
                    if rd:
                        causes.extend(F.relation_cause_lines(gi, cid, rd))
                all_r = causes + [x for x in rs if x not in causes]
                if all_r:
                    blocks["结仇缘由"] = "；".join(all_r)
    elif key == "jiashi":
        sk = _sec_key(section)
        # the clan's canonized ancestors, with the year the campaign dates them (v114): canonization
        # is a family matter, so every section of the household article may name them
        _set_block(blocks, "封圣", "\n".join(facts.get("saints") or []))
        fam_lines = []
        # household article filters kin by as_of (the rule of _asof_ids), so children born after the decade end stay out
        fam_ids = _family_ids(cache)
        fi = facts.get("_facts")
        if fi is not None:
            fam_ids = set(F._asof_ids(fi, sorted(fam_ids)))
        # lead = spouses, chronicles = children and siblings grouped by household (facts.household_groups)
        members = section.get("members") if isinstance(section, dict) else None
        if members:
            pick = [c for c in members if c in fam_ids]
        else:
            spouse_ids = _family_ids_by_kind(cache, "spouse")
            if fi is not None:
                spouse_ids = set(fi.spouses_in_window(sorted(spouse_ids)))
            pick = ([c for c in sorted(fam_ids) if c in spouse_ids]
                    if sk == "lead"
                    else [c for c in sorted(fam_ids) if c not in spouse_ids])
        # reading order: tag names inline in the earlier blocks, then the per-person entry headers
        _tag_blocks(facts, scope, blocks)
        for cid in pick:
            p = facts["characters"].get(str(cid))
            if not p or not p.get("name"):
                continue
            # household article is a private record, so a child's real father is shown
            fam_lines.append("\n".join(
                _profile_lines(facts, cid, with_real_parentage=True,
                               scope=scope)))
            # per-person entries use the subjectless event strings: the profile line above already names
            # the person, so repeating the day's full office and name would only duplicate it.
            ev = p.get("events_subjectless") or p.get("events") or []
            if ev:
                fam_lines.append("  " + "\n  ".join(ev))
        _set_block(blocks, section.get("block_title") or "家室档案",
                   "\n".join(fam_lines))
        # one line per lover (identity plus the affair -> lover -> soulmate arc), so a wife's affairs
        # become writable as a thread instead of isolated date sentences.
        if sk != "lead":
            _set_block(blocks, "妻室情事脉络",
                       "\n".join(_consort_affair_lines(facts, cache)))
            _set_block(blocks, "强纳为妾",
                       "\n".join(facts.get("forced_concubines") or []))
            # the severed prior marriage names the game-designated spouse, not an invented wife; read right
            # after the forced-concubine block it makes the whole cause and effect.
            _set_block(blocks, "妾室原有婚配",
                       "\n".join(facts.get("concubine_divorces") or []))
        tl = F.slice_timeline(facts.get("timeline") or [], key, sk,
                                 exclude=_has_assassins(facts))
        if tl:
            blocks["相关年表"] = "\n".join(tl)
    elif key == "chaoju":
        # data sources: realm.top_title_history (dynasty names and holders) and realm.dynasty_chronicle (one row per ruler)
        realm = facts.get("realm") or {}
        dashi = []
        dc = realm.get("dynasty_chronicle") or {}
        _segs = (section or {}).get("periods") \
            if _sec_key(section) not in ("lead",) else None
        if _segs:
            rows, wars = [], []
            for _p in _segs:
                _rs = list(_p.get("rows") or [])
                _ds = list(_p.get("rows_detail") or [])
                for _i, _r in enumerate(_rs):
                    if not _r:
                        continue
                    _d = _ds[_i] if _i < len(_ds) else None
                    _ok = (_r.count("｜") >= 2) if _d is None else bool(_d)
                    if _ok:
                        rows.append(_r)
                wars.extend(_chrono_wars_in(dc, _p, prev_cut=(section or {}).get("prev_cut")))
            if rows:
                _set_block(blocks, "王朝历代·纪事", "\n".join(rows))
            if wars:
                _set_block(blocks, "本朝战事", "\n".join(_chrono_dedup_wars(wars)))
            if (section or {}).get("is_last"):
                # The closing section's own requirement promises this reign's capital and the
                # protagonist's tenure in it, so those reach the section that has to write them
                # rather than only the opening. The current holder goes with them: the rows stop at the
                # last accession, and without a name on the seat the closing has nothing to go on.
                _close = [x for x in (dc.get("subs") or []) if x]
                _tenure = next((ln for ln in (realm.get("top_title_history") or [])
                                if ln.startswith("主角本朝任期：")), "")
                if _tenure:
                    _close.append(_tenure)
                if _close:
                    _set_block(blocks, "本朝治所与任期", "\n".join(_close))
                if dc.get("holder_now"):
                    _set_block(blocks, "本朝现任", dc["holder_now"])
        else:
            for ln in (realm.get("top_title_history") or []):
                dashi.append(ln)
            for _x in (dc.get("subs") or []):
                if _x:
                    dashi.append(_x)
            if dc.get("holder_now"):
                dashi.append(dc["holder_now"])
            _set_block(blocks, "王朝历代", "\n".join(dashi))
    elif key == "assassins":
        killed = facts.get("killed") or []
        if killed:
            sec_key = (section or {}).get("key") or ""
            plabel = ((facts.get("protagonist") or {}).get("label")
                      or (facts.get("protagonist") or {}).get("name") or "")
            n_victims = sum(1 for k in killed) + sum(len(k.get("group") or [])
                                                     for k in killed)
            head = (style.FACT_WORDING["assassin_lead"].format(
                n=n_victims, killer=plabel) if plabel else "")
            purges = facts.get("family_purges") or []
            purge_txt = "；".join(purges) + "。" if purges else ""
            _tag_blocks(facts, scope, blocks)
            if sec_key == "lead":
                parts = [head] if head else []
                if purge_txt:
                    parts.append(purge_txt)
                for k in killed:
                    parts.append(_assassin_lead_line(k, facts, scope))
                _set_block(blocks, "刀下诸魂", "\n".join(parts))
            else:
                # chronicles slice by period with full profiles; a blood-kin group is one entry, so offsets count groups
                sl = (section or {}).get("slice")
                picked = killed[sl[0]:sl[1]] if sl else killed
                parts = [head] if head else []
                if purge_txt:
                    parts.append(purge_txt)
                parts += ["\n".join(_assassin_kill_lines(facts, cache, k, scope))
                          for k in picked]
                _set_block(blocks, "刀下诸魂", "\n\n".join(parts))
    elif key == "youxia":
        # profile is in the shared prefix; travel records split in two (lead / chronicles)
        wander = list(facts.get("wandering") or [])
        seg = _split_span(wander, 0 if _sec_key(section) == "lead" else 1)
        _set_block(blocks, "行纪", "\n".join(seg))
    elif key == "qizu":
        imp = facts.get("imperial_spouses") or []
        if imp:
            parts = []
            for e in imp:
                lines = [f"妻族：{e['name']}"]
                if e.get("reasons"):
                    lines.append("门第：" + "、".join(e["reasons"]))
                prof = facts["characters"].get(str(e["id"])) or {}
                for i, x in enumerate(_profile_lines(facts, e["id"])):
                    if i == 0:
                        continue
                    lines.append(x)
                ev = prof.get("events") or []
                if ev:
                    lines.append("经历：")
                    lines.extend("  " + s for s in ev)
                parts.append("\n".join(lines))
            _set_block(blocks, "帝胄姻亲", "\n\n".join(parts))
    elif key == "qunying":
        # court news is sliced per module, with murders excluded
        lum = facts.get("luminaries") or []
        _set_block(blocks, "朝堂群英", "、".join(lum))
        tl = F.slice_timeline(facts.get("timeline") or [], key,
                              _sec_key(section),
                              exclude=_has_assassins(facts))
        _set_block(blocks, "朝局动态", "\n".join(tl))
        link = _murder_link_line(facts, key, sk)
        if link:
            blocks["说明"] = link
    elif key == "lvzhi":
        # current laws open the lead; the changes fill the chronicle (no mid without changes)
        lw = facts.get("laws") or {}
        if _sec_key(section) == "lead":
            _set_block(blocks, "共和法度", "\n".join(lw.get("current") or []))
        else:
            _set_block(blocks, "法度沿革", "\n".join(lw.get("changes") or []))
    elif key == "shanglu":
        # overview plus the first routes in the lead, the rest in the chronicle; a short
        # list leaves one route to close the chronicle
        tr = facts.get("trade_routes") or {}
        items = list(tr.get("条陈") or [])
        if _sec_key(section) == "lead":
            parts = [tr.get("总览")] if tr.get("总览") else []
            parts += items[:2] if len(items) > 2 else items
            _set_block(blocks, "商路总览", "\n\n".join(parts))
        else:
            rest = items[2:] if len(items) > 2 else items[-1:]
            _set_block(blocks, "商路条陈", "\n\n".join(rest))
    elif key == "shihuo":
        # overview plus the two busiest goods in the lead, the rest in the chronicle;
        # the note names what the lead already covered so the model fills no missing slot
        fg = facts.get("food_goods") or {}
        items = list(fg.get("条陈") or [])
        if _sec_key(section) == "lead":
            parts = [fg.get("总览")] if fg.get("总览") else []
            parts += items[:2] if len(items) > 2 else items
            _set_block(blocks, "市廛总览", "\n\n".join(parts))
        else:
            rest = items[2:] if len(items) > 2 else items[-1:]
            if len(items) > 2:
                done = "、".join(x.split("：", 1)[0] for x in items[:2])
                rest = [f"开篇已写{done}；本篇写其余{len(rest)}货。"] + rest
            _set_block(blocks, "市场动态", "\n\n".join(rest))
    elif key == "feuds":
        feuds = facts.get("house_feuds") or []
        if feuds:
            parts = []
            for fd in feuds:
                parts.append(f"家族：{fd.get('house_label') or fd['house']}，"
                             f"两族为{fd['level']}")
                if fd.get("events"):
                    parts.append("恩怨史：")
                    parts.extend("  " + e for e in fd["events"])
            _set_block(blocks, "家族恩怨", "\n\n".join(parts))
    elif key == "artifacts":
        arts = facts.get("family_artifacts") or []
        _set_block(blocks, "传家重宝", "\n\n".join(arts))
    elif key == "liyi":
        # rite chronicle: lead = rite profile, chronicles = tenets / holy orders / rite history,
        # tail = the church's councils and papal bulls, or the subject's own rite head's rulings
        # when he is outside that church (facts.church_chronicle_kind); a block without material
        # is skipped whole, and a dry chronicle leaves the lead alone.
        # the clan's own canonized members, with the year the campaign dates them (v114): the rite
        # article is where a canonization belongs, so every section may name them
        _set_block(blocks, "封圣", "\n".join(facts.get("saints") or []))
        prof = list(facts.get("rite_profile") or [])
        hist = list(facts.get("rite_history") or [])
        pt = list(facts.get("personal_tenets") or [])
        hos = list(facts.get("holy_orders") or [])
        tcs = list(facts.get("rite_tenet_changes") or [])
        if _sec_key(section) == "lead":
            _set_block(blocks, "礼仪档案", "\n".join(prof) if prof else "")
        elif _sec_key(section) == "tail":
            cc = list(facts.get("church_chronicle") or [])
            _cc_label = "礼仪领袖的定夺" \
                if facts.get("church_chronicle_kind") == "rite" \
                else "大公会议与教宗诏书"
            _set_block(blocks, _cc_label, "\n".join(cc) if cc else "")
        else:
            # `rite_tenet_changes` lists changes among the rite's own core tenets; v101 moved them
            # into the church tail block, so the key is empty for a subject that block covers
            if pt:
                _set_block(blocks, "个人教义沿革", "\n".join(pt))
            if hos:
                _set_block(blocks, "修会", "\n".join(hos))
            if hist:
                _set_block(blocks, "礼仪沿革", "\n".join(hist))
            if tcs:
                _set_block(blocks, "本礼教义沿革", "\n".join(tcs))
    elif key == "secrets":
        # secrets: the protagonist's own go to the lead, kin and retainers' secrets to the chronicles.
        sec = facts.get("secrets") or {}
        sk = _sec_key(section)
        kin_lines = list(sec.get("kinsmen") or [])
        has_held = bool(sec.get("held"))
        if sk == "lead":
            lines = list(sec.get("held") or [])
            if sec.get("held_murder"):
                lines.append(_murder_index_line(facts, sec))
            if has_held and sec.get("held_unrevealed"):
                lines.append("这些隐事至今无人知晓。")
            # sexual matter goes to the subject articles only; the disease block stays, the lead showing its first two entries
            dis = list(sec.get("disease") or [])
            if dis:
                lines.append(style.FACT_WORDING["std_head"])
                lines.extend(dis[:2])
            # with no secrets of his own, the lead falls back to the first half of the kin/retainer secrets
            if not lines and kin_lines:
                lines = _split_span(kin_lines, 0)
            _set_block(blocks, "主角隐事", "\n".join(lines))
        else:
            mid_lines = list(kin_lines if has_held else _split_span(kin_lines, 1))
            mid_lines.extend(sec.get("known") or [])
            # hooks travel with this article only; no "the following hooks" heading, which reads as
            # "enumerate these" and invites invented mutual hooks
            mid_lines.extend(list(sec.get("hooks_held") or []))
            mid_lines.extend(list(sec.get("hooks_over") or []))
            # enslavement is a bond of persons, not a hook, so it is listed apart; former slaves stay listed
            en = list(sec.get("enslaved") or [])
            if en:
                mid_lines.append(style.FACT_WORDING["enslaved_head"])
                mid_lines.extend(en)
            enf = list(sec.get("enslaved_former") or [])
            if enf:
                mid_lines.append(style.FACT_WORDING["enslaved_former_head"])
                mid_lines.extend(enf)
            # Carnalitas opinions (rape / forced prostitution / former master) carry their own start_date
            cpl = list(sec.get("carnal_opinions") or [])
            if cpl:
                mid_lines.append(style.FACT_WORDING["carnal_opinions_head"])
                mid_lines.extend(cpl)
            cvl = list(sec.get("carnal_victim") or [])
            if cvl:
                mid_lines.extend(cvl)
            # forced-act material lives in the subject articles; here the disease lines are all sent
            # (the lead shows only the first two).
            dis = list(sec.get("disease") or [])
            if dis:
                mid_lines.append(style.FACT_WORDING["std_head"])
                mid_lines.extend(dis)
            _set_block(blocks, "家人近臣隐事", "\n".join(mid_lines))
            if sec.get("events"):
                blocks["隐事纪年"] = "\n".join(sec["events"])
    # final pass in block order tags the first inline mention of each name (timeline / secrets / feuds).
    _tag_blocks(facts, scope, blocks)
    if _hh_wanted:
        # The household block is pruned last, once every other block of this section exists: a
        # relative stays only when the section's own material (or its declared member list) names
        # him, so a section about rites or feuds no longer carries the whole family roster.
        _others = "\n".join(v for k, v in blocks.items() if k != "传主家室" and v)
        _members = {int(c) for c in (section.get("members") or ())
                    if isinstance(c, int) or (isinstance(c, str) and str(c).isdigit())}
        _cands = {c for r in _hh_rows for _t, c in (r.get("entries") or [])}
        _keep = _members | _mentioned_cids(facts, cache, _cands, _others)
        _home_text = "\n".join(_render_household_rows(
            _prune_household_rows(_hh_rows, _keep,
                                  whole_kin=key in ("benji", "friend", "enemy"))))
        if _home_text:
            blocks["传主家室"] = _home_text
        else:
            blocks.pop("传主家室", None)
    return blocks


def _murder_index_line(facts, sec):
    """Index line for murder secrets: points at the assassin article when there is one,
    else names the people involved (secret records only, never executions)."""
    n = sec.get("held_murder") or 0
    if _has_assassins(facts):
        return f"另有{n}桩谋杀隐事，详见《刺客列传·刀下诸魂》。"
    names = [x for x in (sec.get("held_murder_names") or []) if x]
    if names:
        return f"另有{n}桩谋杀隐事，涉及{'、'.join(names)}。"
    return f"另有{n}桩谋杀隐事。"


# ---------------------------------------------------------------------------
# prompts
# ---------------------------------------------------------------------------

def _rule_block(style_name, secret=False):
    """System rule block; text and order live in style.rule_block."""
    return style.rule_block(style_name, secret)


def _system_msg(style_name="east", extra="", secret=False):
    return style.PROMPTS["system_head"].format(
        rule_block=_rule_block(style_name, secret)) + extra


def _decade_theme_note(facts):
    """Dramatic-theme note: top 5 modules from facts.decade_module_top (ties at 5th kept),
    "this decade" or "a lifetime" label, "" when empty; office-rotation governments relabel display names only (MODULE_SLICE keys stay internal)."""
    dm = facts.get("decade_modules") or []
    if not dm:
        return ""
    names = "、".join(_theme_label(m, facts) for m, _s in dm)
    label = "本十年" if facts.get("decade") else "一生"
    return style.PROMPTS["theme_note"].format(label=label, names=names)


def _celestial_like(facts):
    """True when the protagonist's government belongs to the office-rotation kinds
    (celestial, administrative, meritocratic, steppe administrative)."""
    p = facts.get("protagonist") or {}
    return (p.get("government_key") or "") in F.Facts._CELESTIAL_LIKE_GOVS


def _theme_label(name, facts):
    if name in style.THEME_LABELS and _celestial_like(facts):
        return style.THEME_LABELS[name]
    return name


def _section_req(text, facts):
    """Board requirements are reworded under office-rotation governments (appointment / removal /
    transfer); every other government keeps the text as written. The "war and imprisonment"
    clause is kept only for the phases the material actually lists."""
    if not text:
        return text
    if _celestial_like(facts):
        for a, b in style.REQ_SWAPS:
            text = text.replace(a, b)
    if "战争与入狱" in text:
        words = [w for w, ok in (("战争", facts.get("protagonist_war")),
                                 ("入狱", facts.get("protagonist_imprisoned"))) if ok]
        if words:
            text = text.replace("战争与入狱", "与".join(words))
        else:
            text = text.replace("、战争与入狱的转折", "与家国大事的转折")
    return text


def _jiashi_variant(facts, cache):
    """Material variant for the household article: 'spouse' | 'spouse_plain' | 'concubine' | 'none'.
    Spouses (incl. former, latched in Facts.merge_spouse_latch) versus concubines decide what may be requested; 'spouse' needs the 托卵承嗣 chain (facts["villain_chains"]), an openly born bastard gives 'spouse_plain'."""
    pid = cache.get("player_id")
    if pid is None:
        return "none"
    fam = ((cache.get("characters") or {}).get(str(pid)) or {}).get("family") or {}
    if fam.get("primary_spouse") or fam.get("spouse") \
            or fam.get("former_spouses"):
        for _mod, _s, _p in (facts.get("villain_chains") or []):
            if str(_mod) == "托卵承嗣":
                return "spouse"
        return "spouse_plain"
    if fam.get("concubine") or fam.get("former_concubines"):
        return "concubine"
    return "none"


def _protagonist_archive_lines(facts, private=False, scope=None, with_death=True,
                               with_court=True, household=False, household_rows=None):
    """Protagonist profile lines, sent per article, not in the shared prefix. private adds the
    real-father line and exposure chains; with_death/with_court drop death/successor and court data.
    household returns (identity lines, household lines) instead of one list; see
    `_wants_household_block` and `_profile_lines`. `household_rows` receives the household rows as
    records, which the caller prunes per section."""
    lines = _profile_lines(facts, None, with_real_parentage=private,
                           with_private_chains=private, scope=scope,
                           with_death=with_death, with_court=with_court,
                           household_split=household, household_rows=household_rows)
    if household:
        before, home, after = lines
        return before + after, home
    return lines


def _shared_facts_block(facts, subject=None, key=None):
    """Fact prefix shared by every call: byte-identical, first in each user message, for prefix-cache hits.
    Stable identity ticket only (subject switches 【传主】 to 【主角】 for friend/enemy); key="assassins" omits the protagonist's death line, so the victim roster cannot continue into it."""
    p = facts["protagonist"]
    name = p.get("name") or "主角"
    house = _house_text(facts)
    _fi = facts.get("_facts")
    _date = _fi.date if _fi is not None else llm.fmt_cn_date
    death = facts.get("player_death")
    re_end = facts.get("reign_end")            # abdication / tonsure retirement
    if re_end and key != "assassins":
        rz = re_end.get("reason_zh") or "让位"
        life_note = f"【传位】{rz}——此为终传"
    elif re_end:
        life_note = ""
    elif death and key != "assassins":
        rz = death.get("reason_zh") or death.get("reason") or "去世"
        life_note = (f"【卒年】{_date(death.get('date'))}，{rz}"
                     "——此为终传")
    elif death:
        life_note = ""
    else:
        life_note = "【现状】在世"
    # adventurer stations: camp stages and seats for the landless-adventurer period only
    stations_txt = ""
    stations = facts.get("protagonist_stations") or []
    if stations:
        stations_txt = _render_block("【冒险者行踪】", stations)
    # nomad stations: great-camp moves only; a felt tent counts as no holding for the succession phases (facts._primary_group)
    nomad_txt = ""
    nomad_st = facts.get("nomad_stations") or []
    if nomad_st:
        nomad_txt = _render_block("【游牧行踪】", nomad_st)
    head = f"【{'主角' if subject else '传主'}】{name}\n【家族】{house}"
    out = [f"{head}\n{life_note}" if life_note else head]
    if stations_txt:
        out.append("\n\n" + stations_txt)
    if nomad_txt:
        out.append("\n\n" + nomad_txt)
    return F.sanitize_fact_text("".join(out), where="共享前缀") + ""


_CN_DIGITS = "零一二三四五六七八九"


def _cn_index(n):
    """Article ordinal in Chinese numerals: 1 → 一, 10 → 十, 21 → 二十一. Distinct from
    facts._count_zh (2 as 「两」) and facts._ordinal_zh (below 10 takes 「世」)."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return str(n)
    if n <= 0:
        return str(n)
    if n < 10:
        return _CN_DIGITS[n]
    if n < 20:
        return "十" + (_CN_DIGITS[n - 10] if n > 10 else "")
    if n < 100:
        t, r = divmod(n, 10)
        return _CN_DIGITS[t] + "十" + (_CN_DIGITS[r] if r else "")
    return str(n)


def build_intro_messages(facts, cfg, articles=None):
    """Intro prompt: shared prefix plus the article preview; the head states birth–death and the closing
    verdict marker is 「太史公曰」."""
    p = facts["protagonist"]
    name = p.get("name") or "主角"
    house = _house_text(facts)
    style_name = facts.get("bio_style") or "east"
    birth = p.get("birth") or ""
    _fi = facts.get("_facts")
    _date = _fi.date if _fi is not None else llm.fmt_cn_date
    death = facts.get("player_death")
    re_end = facts.get("reign_end")            # abdication / tonsure retirement
    if re_end:
        # an abdicated ruler is still alive, so the "life span (retirement)" form replaces a birth–death span
        span_cn = (f"生平：{birth}–{_date(re_end.get('date'))}"
                   f"（{re_end.get('word_zh') or '让位'}）" if birth else "")
    elif death:
        span_cn = f"生卒：{birth}–{_date(death.get('date'))}"
    else:
        span_cn = f"生于{birth}" if birth else ""
    sys_msg = style.PROMPTS["intro_system"].format(
        rule_block=_rule_block(style_name))
    shared = _shared_facts_block(facts)
    # the intro is the only article judging the whole life, so the public protagonist archive travels with it
    shared = _render_block("【人物档案】",
                           _protagonist_archive_lines(
                               facts, scope=F.KinScope(facts.get("player_id")))) \
        + "\n\n" + shared
    # preview lists the real article titles; numbering goes through `_cn_index` (ten or more articles)
    if articles:
        preview = "\n".join(
            f"{_cn_index(i + 1)}、《{a['title']}》——{a.get('focus') or a.get('theme') or a['key']}"
            for i, a in enumerate(articles))
        n_articles = len(articles)
    else:
        preview = style.PROMPTS["preview_fallback"].format(name=name)
        n_articles = 5
    user_msg = style.PROMPTS["intro_user"].format(
        shared=shared, theme=_decade_theme_note(facts), n_articles=n_articles,
        preview=preview, name=name, house=house, span_cn=span_cn)
    return [{"role": "system", "content": sys_msg},
            {"role": "user", "content": user_msg}]


def _lead_prompt_spec(article, facts, cache, cfg):
    """Static prompt ingredients for one article's opening section (melt/Facts-free once built)."""
    key = article["key"]
    sec = article["sections"][0]
    title = article["title"]
    style_name = facts.get("bio_style") or "east"
    blocks = _article_facts(facts, cache, key, sec)
    sys_msg = style.PROMPTS["system_head"].format(
        rule_block=_rule_block(style_name, key in style.SECRET_BOARDS))
    facts_txt = "\n\n".join(_render_block(k, v.split("\n")) for k, v in blocks.items())
    subject_note = _subject_note(article, facts)
    custom_note = ""
    if key == "benji" and (facts["protagonist"] or {}).get("custom_start"):
        # a custom-start lineage has no father/mother rows, so the note only says how to write
        custom_note = style.PROMPTS["custom_start_note"]
    events_block = _key_events_block(facts, key, sec,
                                     subject=_article_subject(facts, cache, key))
    shared = _shared_facts_block(facts, subject=article.get("subject"), key=key)
    return {
        "key": key,
        "title": title,
        "focus": article.get("focus") or article.get("theme") or "",
        "sec_title": sec["title"],
        "sec_req": sec["req"],
        "sys_msg": sys_msg,
        "shared": shared,
        "custom_note": custom_note,
        "subject_note": subject_note,
        "facts_txt": facts_txt,
        "events": f"{events_block}\n\n" if events_block else "",
        "subject_ids": [_article_subject(facts, cache, key)],
    }


def _render_lead_messages(spec, intro):
    """Assemble opening-section messages from a frozen lead spec and the generated intro."""
    # dynasty chronicles get no 【总纲】, which they would copy verbatim; their own material suffices.
    intro_block = "" if spec["key"] == "chaoju" else f"【总纲】\n{intro}\n\n"
    user_msg = style.PROMPTS["lead_user"].format(
        shared=spec["shared"],
        intro=intro, intro_block=intro_block,
        custom_note=spec["custom_note"], subject_note=spec["subject_note"],
        facts=spec["facts_txt"],
        events=spec["events"],
        title=spec["title"], focus=spec["focus"],
        sec_title=spec["sec_title"], sec_req=spec["sec_req"])
    return [{"role": "system", "content": spec["sys_msg"]},
            {"role": "user", "content": user_msg}]


def build_lead_messages(article, facts, cache, intro, cfg):
    """Opening-section prompt for one article: a byte-identical shared prefix (prefix-cache
    hits), the intro block and the article's own fact and event blocks."""
    return _render_lead_messages(_lead_prompt_spec(article, facts, cache, cfg), intro)


def _subject_note(article, facts):
    """Narrative-centre note for subject articles (friend/enemy biographies); empty when the
    article has no subject. The subject's name is fixed here once, as a leading 【传主】X."""
    subj = article.get("subject")
    if not subj:
        return ""
    return style.PROMPTS["subject_note"].format(
        subject=subj, protagonist=(facts["protagonist"] or {}).get("name") or "")


def _section_prompt_spec(article, section, facts, cache, cfg):
    """Static prompt ingredients for one mid-section (melt/Facts-free once built)."""
    key = article["key"]
    title = article["title"]
    style_name = facts.get("bio_style") or "east"
    blocks = _article_facts(facts, cache, key, section)
    sys_msg = style.PROMPTS["system_head"].format(
        rule_block=_rule_block(style_name, key in style.SECRET_BOARDS))
    facts_txt = "\n\n".join(_render_block(k, v.split("\n")) for k, v in blocks.items())
    subject_note = _subject_note(article, facts)
    # dynasty chronicle sections send no 【本板块大事】, which invites invented events; the rows' dates anchor the tail
    if key == "chaoju" and _sec_key(section) not in ("lead", None):
        events_block = ""
    else:
        events_block = _key_events_block(facts, key, section,
                                         subject=_article_subject(facts, cache, key))
    # dynasty-split sections need a shorter hand-off, else the model rewrites the whole dynasty summary
    _dg_limit, _dg_tail = (120, 90) if key == "chaoju" else (260, 180)
    shared = _shared_facts_block(facts, subject=article.get("subject"), key=key)
    return {
        "key": key,
        "sec_key": section["key"],
        "title": title,
        "focus": article.get("focus") or article.get("theme") or "",
        "sec_title": section["title"],
        "sec_req": section["req"],
        "lead_title": article["sections"][0]["title"],
        "sys_msg": sys_msg,
        "shared": shared,
        "subject_note": subject_note,
        "facts_txt": facts_txt,
        "events": f"{events_block}\n\n" if events_block else "",
        "dg_limit": _dg_limit,
        "dg_tail": _dg_tail,
        "subject_ids": (list(section.get("members") or [])
                        or [_article_subject(facts, cache, key)]),
    }


def _render_section_messages(spec, lead_text):
    """Assemble mid-section messages from a frozen section spec and the generated opening."""
    user_msg = style.PROMPTS["mid_user"].format(
        shared=spec["shared"],
        subject_note=spec["subject_note"], facts=spec["facts_txt"],
        events=spec["events"],
        title=spec["title"], focus=spec["focus"],
        sec_title=spec["sec_title"], sec_req=spec["sec_req"],
        lead_title=spec["lead_title"],
        lead_digest=_lead_digest(lead_text, limit=spec["dg_limit"], tail=spec["dg_tail"],
                                 facts_text=spec["facts_txt"]))
    return [{"role": "system", "content": spec["sys_msg"]},
            {"role": "user", "content": user_msg}]


def build_section_messages(article, section, facts, cache, lead_text, cfg):
    """Mid-section prompt: the opening section fed back as a prefix+tail digest instead of the full
    【总纲】 text, with 【本板块大事】 anchoring the tail."""
    return _render_section_messages(
        _section_prompt_spec(article, section, facts, cache, cfg), lead_text)


# ---------------------------------------------------------------------------
# text normalisation and assembly
# ---------------------------------------------------------------------------

_MAG_HEAD_RE = re.compile(r"^#{1,6}\s+")


# section-tail integrity: truncation mid-sentence leaves a lone opening bracket or unclosed `**`
_DANGLING_OPEN = "「『“【《〈（([{"


def _tail_issue(text):
    """Reason string when a section body looks truncated (lone opening bracket or unclosed
    `**`), else None. Pure function."""
    t = (text or "").rstrip()
    if not t:
        return None
    if t[-1] in _DANGLING_OPEN:
        return f"末字为开括号「{t[-1]}」"
    if t.count("**") % 2:
        return "强调符 ** 未闭合"
    return None


def _trim_dangling_tail(text):
    """Drop trailing lone opening brackets (closing symbols and body untouched); returns
    (text, changed)."""
    t = (text or "").rstrip()
    changed = False
    while t and t[-1] in _DANGLING_OPEN:
        t = t[:-1].rstrip()
        changed = True
    return t, changed


def _strip_markdown_tables(text):
    """Fallback that renders model-emitted Markdown table rows as prose sentences."""
    lines = (text or "").split("\n")
    out = []
    i = 0
    while i < len(lines):
        ln = lines[i].strip()
        if (ln.startswith("|")
                and i + 1 < len(lines)
                and re.match(r"^\s*\|[\s:\-|]+\|\s*$", lines[i + 1])):
            headers = [c.strip() for c in ln.strip("|").split("|")]
            i += 2
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                pairs = []
                for h, v in zip(headers, cells):
                    if not h or not v or v in ("-", "—", "N/A"):
                        continue
                    pairs.append(f"{h}为{v}")
                rows.append("，".join(pairs) if pairs else "、".join(cells))
                i += 1
            if rows:
                out.append("，".join(rows) + "。")
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def _kin_rev_of(fi, chars=None):
    """The reverse sibling/child index of the bound `Facts`, or None for a stub/absent instance.

    Handing the index to `F.kin_word` is what keeps these passes affordable: without it every truth
    lookup rebuilds the whole reverse index over the character table (measured 0.20-1.34 s per call
    on the 233 MB 洪氏2 cache, v108). The index is only reused when it describes the very table the
    lookup will read, so a caller with a different character view falls back to rebuilding it."""
    try:
        cache = getattr(fi, "cache", None)
        if chars is not None and isinstance(cache, dict) and cache.get("characters") is not chars:
            return None
        return fi._kin_rev_index()
    except Exception:                                        # noqa: BLE001
        return None


def _fix_person_names(text, facts, cache):
    """Restore the full name behind a "surname + kin word" string that names no known person
    (F.kin_word confirms one same-surname match); repairs what `_fix_kin_roles` cannot."""
    if not text:
        return text
    chars = (facts or {}).get("characters") or {}
    pid = cache.get("player_id") or (facts or {}).get("player_id")
    rev = _kin_rev_of((facts or {}).get("_facts"), cache.get("characters"))
    by_name, by_sur = {}, {}
    for cid_s, rec in chars.items():
        nm = (rec or {}).get("name") or ""
        if len(nm) < 3 or not re.search(r"[\u3400-\u9fff]", nm):
            continue
        try:
            cid = int(cid_s)
        except (TypeError, ValueError):
            continue
        sur = nm[:-2]
        if len(sur) < 2:
            continue
        by_name.setdefault(nm, cid)
        by_sur.setdefault(sur, {})[nm] = cid
    if not by_sur or pid is None:
        return text
    known = set(by_name)
    words = [w for w in sorted(F.kin_texts(), key=len, reverse=True)
             if len(w) >= 2]
    out = text
    for sur, cands in by_sur.items():
        for w in words:
            bad = sur + w
            if bad in known or bad not in out:
                continue
            hit = ""
            for nm in sorted(cands):
                try:
                    if F.kin_word(cache, pid, cands[nm], rev=rev) == w:
                        hit = nm
                        break
                except Exception:
                    continue
            if hit:
                out = out.replace(bad, hit)
    return _dedup_adjacent_words(out)


def _accepted_kin_words(fi, cid, subj, row_words):
    """Words the fact layer itself composes or prints for one relative **as seen from `subj`**: the
    composed kin chain (`Facts.kin_chain_words_for`: 「妻子兼妹妹X」) plus the marriage word of the row
    they are listed in (「配偶X」 is the council's consort seat, 「妻室X」 the row head). `_fix_kin_roles`
    leaves all of them alone; '' is not a word and is filtered by the caller.

    `paths=False`: this pass accepts direct words only. It runs once per relative per block, and a
    path word (「仇敌的哥哥」) carries a 「的」, so it can never be the word the pass rewrites."""
    out = set(row_words or ())
    try:
        out |= {w for w in (fi.kin_chain_words_for(cid, subj, paths=False) or ()) if w}
    except Exception:                                        # noqa: BLE001
        pass
    return out


def _kin_chain_for(fi, cid, subj):
    """`Facts.kin_chain_words_for` behind a guard: test stubs and a missing Facts instance yield [].

    `paths=False` is required for cost: `_fix_kin_roles` calls this once per (possessor, relative)
    pair of every kin word in the finished section, and the path search costs milliseconds per pair.
    A path word is never a rewrite target (it carries a 「的」, which `_KIN_MARKS` does not match)."""
    try:
        return [w for w in (fi.kin_chain_words_for(cid, subj, paths=False) or ()) if w]
    except Exception:                                        # noqa: BLE001
        return []


# A kin word with no explicit possessor belongs to the sentence's own subject; these nouns name that
# subject indirectly (「孩子的妹妹」) and resolve to the section subject rather than to the protagonist.
_POSSESSOR_SUBJECT_NOUN = ("孩子", "此人", "本人", "该人", "当事人", "对方")
# A reflexive refers to the subject of *its own sentence*, which is not always the section subject:
# in 布里基纳's section the clause 「耀国本人就娶了自己的母亲桑莎」 calls 桑莎 the protagonist's
# wife, so 自己 resolves to the first name of that clause (see `_reflexive_antecedent`).
_POSSESSOR_REFLEXIVE = ("自己", "他", "她", "其")
# A kin word and the name it attributes never cross a sentence end or a closing quote: in
# 「问了一句：“父亲还会醒吗？”洪真一说不会。」 the 「父亲」 belongs to the quoted question, while the old
# 12-character window read it as 洪真一's own attributive and rewrote it to 母亲
# (logs/v108/v108_repro_final.txt ②). A comma is deliberately not a break: 「他是耀国·缯松的第三子，妹妹是X」
# must still see the farther 「的」 and fall back to the section subject.
_CLAUSE_BREAK = ("。", "；", "！", "？", "\n", "”", "」", "』", "\"")


def _reflexive_antecedent(out, end, names_ordered, cids):
    """People a 「自己/他/她/其」 before `end` may refer to, or None.

    The subject of a Chinese clause tends to be its first named person, and that is what a reflexive
    binds to; when the clause names nobody, the nearest earlier `的`-free clause whose **own first
    word is a name** supplies the antecedent. Both rules skip `cids` — the relative the word itself
    names — because a person's own kin word cannot state itself: 「与母亲桑莎·洪堡结为好友。一个六岁
    的孩童，与自己的母亲…」 must skip 桑莎 and reach the child.

    A name is returned as the whole tuple of ids it denotes, never as one arbitrary pick: several
    people share a name (user ruling 2026-10-06 同名亲属用 cid 判断是否是同一人), so the caller must
    see all of them and rewrite only what holds for every one."""
    skip = set()
    for x in (cids or ()):
        try:
            skip.add(int(x))
        except (TypeError, ValueError):
            pass
    start = 0
    for sep in ("。", "；", "\n", "！", "？"):
        k = out.rfind(sep, 0, end)
        if k >= start:
            start = k + 1
    seg = out[start:end]
    best = None
    for nm, cand in names_ordered:
        k = seg.find(nm)
        if k < 0 or skip.intersection(cand):
            continue
        # a one-character name counts only when it opens the clause: 「德娶了自己的母亲」 yes, an
        # incidental 明/亮 inside a longer word no. Both rules below rely on the clause's first name,
        # so this changes nothing for multi-character names.
        if len(nm) == 1 and k != 0:
            continue
        # leftmost wins (the subject comes first); at one position the longer name wins
        if best is None or k < best[0] or (k == best[0] and len(nm) > best[1]):
            best = (k, len(nm), cand)
    if best is not None:
        return list(best[2])
    # no name in the clause: walk back sentence by sentence and take the leading name of the nearest
    # sentence that **opens** with one. Opening matters: 「第一桩婚配…父亲圣缯·洪堡被…勒死。他的妹妹
    # 桑莎」 names 圣缯 in the middle of a clause that is about somebody else, and following it turned
    # the protagonist's sister into her own father's daughter; 「布里基纳·洪堡生于1036年。他的妹妹是
    # 桑莎」 really does hand the topic to 布里基纳, so that sentence does supply the antecedent.
    probe = start
    for _ in range(4):
        if probe <= 0:
            break
        cut = 0
        for sep in ("。", "；", "\n", "！", "？"):
            k = out.rfind(sep, 0, probe)
            if k >= cut:
                cut = k + 1
        prev = out[cut:probe].lstrip(" \u3000「」『』“”\"'*-#")
        best = None
        for nm, cand in names_ordered:
            if not prev.startswith(nm) or skip.intersection(cand):
                continue
            if best is None or len(nm) > best[1]:
                best = (0, len(nm), cand)
        if best is not None:
            return list(best[2])
        probe = cut - 1
    return None


def _nearest_name_before(out, end, names_ordered, cids):
    """(the ids of the nearest name to the left of `end` in the same sentence, or None).

    Only ever used to *veto* a rewrite (fail open): a word the archive states for a person named
    nearer to it than the rewritten name is that person's word. In 洪彝's section the sentence
    「尼各老正站在庭中，手里攥着父亲洪地保写来的信」 reads 父亲 as the section subject's father
    (祖父) and would rewrite a correct word; 尼各老 is the nearer name and 父亲 is exactly his word.
    One-character names are left out: they match inside other words often enough that a false veto
    would lose real corrections, and a veto is only worth having when the name is unambiguous."""
    skip = set()
    for x in (cids or ()):
        try:
            skip.add(int(x))
        except (TypeError, ValueError):
            pass
    start = 0
    for sep in _CLAUSE_BREAK:
        k = out.rfind(sep, 0, end)
        if k >= start:
            start = k + 1
    seg = out[start:end]
    best = None
    for nm, cand in names_ordered:
        if len(nm) < 2 or skip.intersection(cand):
            continue
        k = seg.rfind(nm)
        if k < 0:
            continue
        if best is None or k > best[0] or (k == best[0] and len(nm) > best[1]):
            best = (k, len(nm), cand)
    return list(best[2]) if best is not None else None


def _possessor_words(cache, facts, pid, subject_ids):
    """(name → the ids it denotes, the section's own subjects) for resolving whose kin word a
    possessive states.

    Only close relatives of the protagonist (the pass's own span set) plus the protagonist and the
    section subjects can be possessors: a possessive inside a sentence about one of them is the
    realistic case, and anything outside this set resolves to None so the pass leaves the word alone
    (a wrong rewrite is worse than a missed one). The subject list is the section's own members — a
    「诸子行迹·科林布和布里基纳」 section carries two, and 桑莎 is 母亲 to both, so the accepted set is
    their union and a word true of only one of them is rejected.

    A name maps to **every** id that carries it (user ruling 2026-10-06 同名亲属用 cid 判断是否是
    同一人): one cache holds three 「耀国·洪堡」, and the old single-id map answered from whichever
    of them a `set` happened to yield first, which is what made 48 probes rewrite a correct word
    (logs/v108/v108_kin_sweep.txt B). The ids are ordered so the answer is deterministic. One-character
    names are included too (single-word names like 德/云 appear in 洪氏2); the two callers guard
    them so a one-character name only answers at a genuine name boundary."""
    chars = cache.get("characters") or {}
    fchars = (facts or {}).get("characters") or {}
    ids = set()
    subs = []
    for x in (subject_ids or ()):
        try:
            v = int(x)
        except (TypeError, ValueError):
            continue
        ids.add(v)
        if v not in subs:
            subs.append(v)
    fam = chars.get(str(pid)) or {}
    fam = (fam.get("family") or {})
    for key in ("primary_spouse", "spouse", "ever_spouses", "former_spouses",
                "concubine", "former_concubines", "father", "mother", "child", "siblings"):
        for x in (fam.get(key) or []):
            if isinstance(x, int):
                ids.add(x)
    ids.add(int(pid))
    names = {}
    for cid in sorted(ids):
        rec = chars.get(str(cid)) or {}
        for nm in (rec.get("name_full"), rec.get("name_zh"),
                   (fchars.get(str(cid)) or {}).get("name")):
            if not nm:
                continue
            cur = names.get(nm)
            if cur is None:
                names[nm] = (cid,)
            elif cid not in cur:
                names[nm] = cur + (cid,)
    return names, (subs or [int(pid)])


def _possessor_at(out, end, names_ordered, subjects, cids):
    """The people the kin word ending at `end` may belong to, or None when the possessor is
    unresolvable (then the word is left alone).

    The possessor is the noun phrase before the last 「的」 within 24 characters to the left (「孩子的」
    → the section subjects, 「耀国·缯松的」 → the protagonist, 「布里基纳·耀国松的」 → that child) and
    never crosses a sentence end or a closing quote, so a kin word inside quoted speech stays with
    its own clause instead of becoming the attribute of the name that follows the quote. With no 「的」
    on the word at all, or with a farther 「的」 that governs something else (「同母的兄弟，妹妹是…」),
    the word belongs to the section subjects.

    A name that several people carry yields all of their ids (see `_possessor_words`), and `cids`
    are the people the word itself may name, skipped by the reflexive walk."""
    win = out[max(0, end - 24):end]
    cut = 0
    for sep in _CLAUSE_BREAK:
        k = win.rfind(sep)
        if k >= cut:
            cut = k + 1
    win = win[cut:]
    j = win.rfind("的")
    if j < 0:
        return subjects
    head = win[:j]
    if win[j + 1:].strip("之") != "":
        # a farther 「的」 governs another phrase, not this word (「他是耀国·缯松的第三子，妹妹是
        # 桑莎」 states the sister of the section subject, not of 耀国·缯松) — the section subjects
        # answer for it
        return subjects
    stripped = head.strip("，。；、：　 「」『』——-·")
    for nm, cands in names_ordered:
        if not head.endswith(nm):
            continue
        # a one-character name is the whole possessor phrase here only when nothing else stands in
        # it: 「德的妹妹」 yes, 「赵云的妹妹」 no (that head is 赵云) — without this a surname
        # character would answer for any name that merely ends with it
        if len(nm) == 1 and stripped != nm:
            continue
        return list(cands)
    tail = stripped[-3:]
    for g in _POSSESSOR_REFLEXIVE:
        if tail.endswith(g):
            ant = _reflexive_antecedent(out, max(0, end - 24) + cut + j, names_ordered, cids)
            return list(ant) if ant else subjects
    for g in _POSSESSOR_SUBJECT_NOUN:
        if tail.endswith(g):
            return subjects
    return None


# The characters that may stand between a kin word and the name it attributes without breaking the
# tie: 「兼」 joins two roles in a chain, 「之/的」 are attributive particles, 「是/为/即/乃」 are the
# copula that introduces the name (「妹妹是桑莎」), the rest is punctuation or markup. A name that
# carries a title in the archive (「爱尔兰公主海伦·耀国斯多蒂尔」) has its title inside the gap too,
# so titles are recognised by the negative test below rather than by this list.
_WORD_NAME_FILLER = frozenset("兼之的是为即乃曰叫唤名、， 　*#「」『』“”")
# a coordinator directly after the word joins it to something else, so the name that follows is a
# second member of the coordination, not the word's head: 「这两个妻子与洪玉英所出诸子」 does not
# call 洪玉英 a wife (logs/v108/v108_kin_sweep.txt D, 尼各老 §纪事·门庭恩怨·洪玉英等2房)
_WORD_NAME_COORD = frozenset("与及和同跟暨")


def _fix_kin_roles(text, facts, cache, subject_ids=None):
    """Rewrite the kin word attached to a name when it disagrees with the archive (the last kin word
    in the 12 characters before the name). Pure and idempotent; truth is the cache kin graph plus the
    words the fact layer composes for that person **as seen from the possessor of that word**.

    Three guards keep it from destroying correct prose, all proven by logs/v106/v106_fixkin_probe2.txt and
    logs/v107/v107_kin_subject.txt:
      * name spans are matched longest-first and non-overlapping, so a relative whose `name_zh` is a
        bare substring of another relative's name (the father's 「耀国」 inside 「海伦·耀国斯多蒂尔」)
        cannot claim the other person's characters;
      * a word the archive itself writes for that person is never replaced, so the composed chain
        「妻子兼妹妹X」 survives (without it the pass rewrites 妹妹 into the cascade's 妻子);
      * the word's possessor decides the truth: 「孩子的妹妹是桑莎」 names the child's mother, so the
        truth for a child-section sentence comes from `kin_word(孩子=段主语, 桑莎)` (母亲), not from
        `kin_word(传主, 桑莎)` (妹妹). An unresolvable possessor leaves the word untouched.
    The user ruled 2026-10-06 that a multi-role chain in prose (「X是Y的女儿兼妹妹兼族侄女」) is
    correct rather than redundant, so a 「兼」 chain is rewritten at its own width and never shortened
    to one word.
    """
    if not text:
        return text
    pid = cache.get("player_id")
    fi = (facts or {}).get("_facts")
    if pid is None or fi is None:
        return text
    fam = ((cache.get("characters") or {}).get(str(pid)) or {}).get("family") or {}
    # Relatives, each with the marriage words of the row that lists them (MARITAL_ROW_WORDS).
    others = []
    for key in ("primary_spouse", "spouse", "ever_spouses", "former_spouses",
                "concubine", "former_concubines"):
        for x in (fam.get(key) or []):
            others.append((x, F.MARITAL_ROW_WORDS.get(key, ())))
    for x in (fam.get("father") or []) + (fam.get("mother") or []):
        others.append((x, ()))
    for x in sorted(set(fam.get("child") or []) | set(fam.get("siblings") or [])):
        others.append((x, ()))
    by_cid = {}
    for x, words in others:
        try:
            cid = int(x)
        except (TypeError, ValueError):
            continue
        by_cid.setdefault(cid, set()).update(words)
    # the protagonist himself is never a subject of this pass, but his name must not be mistaken for
    # a relative's: his spans are collected as cover only (「本为耀国松之父亲」 must stay the model's
    # text, not a rewrite site for the father's bare name)
    cover_only = []
    chars = cache.get("characters") or {}
    fchars = (facts or {}).get("characters") or {}
    # the reverse index is built once per bound Facts instance and handed to every truth lookup
    # below; without it each lookup re-walks the whole character table (see `_kin_rev_of`)
    rev_idx = _kin_rev_of(fi, chars)
    _self_rec = chars.get(str(pid)) or {}
    for nm in dict.fromkeys([_self_rec.get("name_full"), _self_rec.get("name_zh"),
                             (fchars.get(str(pid)) or {}).get("name")]):
        if nm:
            cover_only.append(nm)
    # only multi-character kin words are candidates: a single 子/父/母 also occurs inside the
    # replacement (妻子 contains 子)
    all_words = {F.kin_text(k) for k in F.KIN_WORDS}
    all_words = {w for w in all_words if w and len(w) >= 2}
    # 妻室 is the archive word for a spouse, absent from the kin table, and the former rows write
    # 前妻/前夫/前妾/前男宠 of their own, so they are added explicitly
    all_words |= {"妻室"} | set(F.MARITAL_ROW_WORDS["former_spouses"]) \
        | set(F.MARITAL_ROW_WORDS["former_concubines"])
    all_words = {w for w in all_words if len(w) >= 2}
    # a name matches as a whole word: a span glued to a compound name by 「·」 (耀国 inside
    # 「海伦·耀国斯多蒂尔」 or inside 「耀国·缯松」) belongs to that longer name, not to this relative
    _GLUE = ("·", "・", "‧")
    spans = []
    _MAX_HITS_PER_NAME = 8
    _MAX_SPANS = 400
    out = text

    def _collect(nm, cid, true_word, row_words):
        i = out.find(nm)
        n = 0
        while i != -1 and n < _MAX_HITS_PER_NAME and len(spans) < _MAX_SPANS:
            n += 1
            j = i + len(nm)
            if (i > 0 and out[i - 1] in _GLUE) or (j < len(out) and out[j] in _GLUE):
                i = out.find(nm, i + 1)
                continue
            spans.append((i, j, cid, true_word, row_words))
            i = out.find(nm, i + 1)

    for nm in cover_only:
        _collect(nm, None, None, ())
    for cid, row_words in by_cid.items():
        rec = chars.get(str(cid)) or {}
        names = [rec.get("name_full"), rec.get("name_zh"),
                 (fchars.get(str(cid)) or {}).get("name")]
        names = [n for n in dict.fromkeys(names) if n]
        if not names:
            continue
        try:
            true_word = F.kin_word(cache, pid, cid, chars=chars, rev=rev_idx)
        except Exception:                                    # noqa: BLE001
            true_word = ""
        if not true_word:
            continue
        for nm in names:
            _collect(nm, cid, true_word, row_words)
    # longest span first, leftmost on a tie: the daughter's full name claims its characters before
    # the father's two-character name can match inside them
    spans.sort(key=lambda t: (-(t[1] - t[0]), t[0]))
    # `taken` holds the characters already claimed. Two different people can carry one name (three
    # 「耀国·洪堡」 live in one 洪氏2 cache), which produces the very same span twice; cid tells them
    # apart (user ruling 2026-10-06 同名亲属用 cid 判断是否是同一人), so such a site carries every
    # one of them and is rewritten only when they all want the same word. A span covered by the
    # protagonist's own name (cid None) is dropped rather than merged: his name is not a rewrite
    # site at all.
    taken = []
    accepted = []                       # [(st, en, cids, true_word, row_words)]
    for st, en, cid, true_word, row_words in spans:
        if any(st < e and s < en for s, e in taken):
            if cid is None:
                continue
            for k, (s2, e2, cids2, tw2, rw2) in enumerate(accepted):
                if s2 == st and e2 == en and cid not in cids2:
                    accepted[k] = (s2, e2, cids2 + (cid,),
                                   tw2 if tw2 == true_word else "",
                                   rw2 if tuple(rw2 or ()) == tuple(row_words or ()) else ())
            continue
        taken.append((st, en))
        if cid is not None:
            accepted.append((st, en, (cid,), true_word, row_words))
    # right to left, so a rewrite never invalidates a span to its left
    _words_desc = sorted(all_words, key=len, reverse=True)
    names_map, section_subjects = _possessor_words(cache, facts, pid, subject_ids)
    names_ordered = sorted(names_map.items(), key=lambda kv: -len(kv[0]))
    for st, _en, cids, span_word, row_words in sorted(accepted, key=lambda t: -t[0]):
        win_start = max(0, st - 12)
        win = out[win_start:st]
        # the attributive slot does not reach across a sentence end or a closing quote
        cut = 0
        for sep in _CLAUSE_BREAK:
            k = win.rfind(sep)
            if k >= cut:
                cut = k + 1
        win = win[cut:]
        win_start += cut
        best_w, best_end = "", -1
        for w in all_words:
            j = win.rfind(w)
            if j < 0:
                continue        # word absent from the window (rfind -1 must not win)
            # the candidate reaching furthest right wins; at the same end the longest one wins, so a
            # specific word claims 「族侄女」 rather than leaving 「族」 + 「侄女」 to be repaired apart
            e = j + len(w)
            if e > best_end or (e == best_end and len(w) > len(best_w)):
                best_w, best_end = w, e
        if not best_w:
            continue
        at = win_start + best_end - len(best_w)
        # the word must be one phrase with the name it attributes: it may be glued to it (a 兼 chain,
        # an attributive 之/的, the copula of 「妹妹是桑莎」, and the title the archive keeps inside a
        # full name — 「爱尔兰公主海伦·耀国斯多蒂尔」 puts its title in this gap). Anything else
        # separates them: 「加上前妻娘娘所生的洪彝」 states 前妻 for 娘娘, not for the farther 洪彝,
        # and reading it onto him rewrote it into 儿子; 「这两个妻子与洪玉英所出诸子」 has no kin word
        # of 洪玉英's at all (logs/v108/v108_kin_sweep.txt D, 尼各老 §开篇·结缡与离异).
        gap = out[at + len(best_w):st]
        if not (all(ch in _WORD_NAME_FILLER for ch in gap)
                or (gap[:1] not in _WORD_NAME_COORD
                    and not any(w in gap for w in all_words)
                    and not any(len(nm) >= 2 and nm in gap for nm in names_map))):
            continue
        # whose kin word is this? 「孩子的妹妹」 is the child's mother, not the protagonist's sister.
        # Both halves of the question may name several people: the possessor (`poss`) and the named
        # relative (`cids`). The written word is accepted as long as the archive states it for one
        # of those pairs, and is replaced only when every pair agrees on a single word -- failing
        # that the pass cannot know whose word the prose states and leaves it alone.
        poss = _possessor_at(out, at, names_ordered, section_subjects, cids)
        if not poss:
            continue
        words, chains, acc = [], [], set()
        for p in poss:
            for cc in cids:
                ch = _kin_chain_for(fi, cc, p)
                if ch and ch not in chains:
                    chains.append(ch)
                acc |= set(ch)
                try:
                    w = F.kin_word(cache, p, cc, chars=chars, rev=rev_idx)
                except Exception:                            # noqa: BLE001
                    w = ""
                if w and w not in words:
                    words.append(w)
            if int(p) == int(pid):
                acc |= set(row_words or ())
        if not words and span_word:
            words = [span_word]
        if len(words) != 1:
            continue            # several people want different words -> not ours to rewrite
        true_poss = words[0]
        # the «兼» chain the model wrote at this slot: a multi-role chain is correct prose (user
        # 2026-10-06), so it is measured at its own width and never shortened to one word
        run_start, run_words = at, [best_w]
        while run_start >= 1 and out[run_start - 1] == "兼":
            cut = run_start - 1
            hit = ""
            for w in _words_desc:
                if cut - len(w) >= 0 and out[cut - len(w):cut] == w:
                    hit = w
                    break
            if not hit:
                break
            run_words.insert(0, hit)
            run_start -= len(hit) + 1
        if all(w in acc for w in run_words):
            continue
        # fail open: when this sentence has no 「的」 phrase of its own and a person named nearer to the
        # word than this name is, and the archive states the written word for that person too, the word
        # belongs to that person and stays (「尼各老…手里攥着父亲洪地保写来的信」 inside 洪彝's
        # section, where the only earlier 「的」 belongs to 「婴儿的」). A sentence that does own a 「的」
        # phrase with a person at its head has named its possessor (「他是耀国·缯松的第三子，妹妹是
        # 桑莎」), so the section subject answers there and this guard stays out of it.
        _pre = out[max(0, at - 24):at]
        for _sep in _CLAUSE_BREAK:
            _k = _pre.rfind(_sep)
            if _k >= 0:
                _pre = _pre[_k + 1:]
        _k = _pre.rfind("的")
        near = None
        if _k < 0 or not any(_pre[:_k].strip("，。；、：　 「」『』——-·").endswith(nm)
                             for nm in names_map):
            near = _nearest_name_before(out, at, names_ordered, cids)
        if near and sorted(near) != sorted(int(p) for p in poss):
            hit = False
            for p in near:
                for cc in cids:
                    for w in run_words:
                        try:
                            if F.kin_word(cache, p, cc, chars=chars, rev=rev_idx) == w:
                                hit = True
                                break
                        except Exception:                    # noqa: BLE001
                            pass
            if hit:
                continue
        if len(run_words) >= 2:
            repl = list(chains[0]) if len(chains) == 1 else []
            if not repl:
                continue        # no single composed chain all the candidates agree on
            while len(repl) < len(run_words):
                repl.append(true_poss)
            out = out[:run_start] + "兼".join(repl[:len(run_words)]) + out[at + len(best_w):]
        else:
            out = out[:at] + true_poss + out[at + len(best_w):]
    # rewriting must not create adjacent duplicates, so it funnels through the same gate as the finished section
    return _dedup_adjacent_words(out)



# adjacent-duplicate gate for finished sections, limited to kin terms, titles, realm names and origin
# words; only a listed word repeated directly after itself is collapsed, so legal reduplication survives.
_DEDUP_WORDS = (
    "姐姐", "妹妹", "哥哥", "弟弟", "兄长", "兄弟", "姊妹", "妻子", "丈夫",
    "母亲", "父亲", "儿子", "女儿", "祖父", "祖母", "伯父", "叔父", "姑母",
    "姨母", "舅父", "舅舅", "外甥女", "外甥", "侄女", "侄子",
    "帝国", "王国", "公国", "侯国", "伯国", "皇朝", "天朝", "王朝", "汗国",
    "苏丹国", "哈里发国", "皇帝", "皇后", "国王", "公爵", "伯爵", "侯爵",
    "男爵", "可汗", "大汗", "酋长", "节度使", "刺史", "宰相", "尚书",
    "庶出", "私生子",
)
_DEDUP_RE = re.compile("(" + "|".join(sorted(_DEDUP_WORDS, key=len, reverse=True))
                       + r")(?:\1|兼\1)")


def _dedup_adjacent_words(text):
    """Collapse a word repeated back-to-back into one, with or without the 「兼」 of a composed kin
    attributive between them (「妻子兼妻子」 is the same name twice: v104 §2.6 item 9 keeps one word
    per route, and the model repeats the row's own word often enough to need the gate). See
    `_DEDUP_WORDS` for the scope."""
    if not text:
        return text
    return _DEDUP_RE.sub(r"\1", text)


def _normalize_section(text, sec_title, article_title=""):
    """Normalise a section body: headings to "###" (adding the section title when missing),
    Markdown tables to prose, 太史公曰/史家按 commentary and duplicate headings stripped."""
    out = []
    saw = False
    seen_titles = set()
    # short form of the section title (no 开篇·/纪事·/评曰· prefix); the model often emits that same short form again
    short = re.sub(r"^(开篇|纪事|评曰)[··]?", "", sec_title).strip()
    # a title without the 开篇/纪事/评曰 prefix has no short form, so a verbatim heading would be dropped as a duplicate
    if short == sec_title:
        short = ""
    art_plain = re.sub(r"^《|》$", "", article_title or "")
    for raw in (text or "").split("\n"):
        s = raw.strip()
        if not s:
            out.append("")
            continue
        if s.startswith("#"):
            if sec_title in s:
                saw = True
            if re.search(r"太史公曰|史家按", s):
                out.append("")  # commentary heading (### 太史公曰) dropped
                continue
            s = re.sub(r"^(#{1,6})\s+", "### ", s)
            head = s.lstrip("# ").strip()
            # a heading shaped like "<dynasty> (year range)" is demoted to body text.
            if re.match(
                    r"^.+（\d{3,4}年(?:\d{1,2}月\d{0,2}日?)?\s*"
                    r"(?:[至—－-]\s*\d{3,4}年(?:\d{1,2}月\d{0,2}日?)?|至今)）$",
                    head):
                out.append("")
                continue
            if head == short or (art_plain and head == art_plain) \
                    or head in seen_titles:
                out.append("")
                continue
            seen_titles.add(head)
            out.append(s)
            continue
        stripped = s.lstrip("*# \t")
        if stripped.startswith("太史公曰") or stripped.startswith("史家按"):
            out.append("")  # blank line holds the paragraph spacing
            continue
        for marker in ("太史公曰", "史家按"):
            if marker in s:
                s = s.split(marker, 1)[0].rstrip().rstrip("，")
                break
        out.append(s)
    body = _strip_markdown_tables("\n".join(out)).strip()
    body = llm.clean_number_spaces(body)
    # deterministic halfwidth-punctuation fix; also covers opening text pasted back as a section digest
    body = llm.normalize_zh_punct(body)
    body = re.sub(r"\n{3,}", "\n\n", body)
    body = _dedup_adjacent_words(body)
    if not saw and body.strip():
        body = f"### {sec_title}\n\n{body}"
    return body


# roster-entry shape: a name (optionally bold), a comma and a full date; the label excludes punctuation
_ROSTER_ENTRY_RE = re.compile(
    r"^\s*\*{0,2}(?P<label>[^*，,。：:；;！!？?…「」『』《》〈〉“”\"'（）()\[\]【】]"
    r"{1,40}?)\*{0,2}\s*[，,]\s*\d{3,4}年\d{1,2}月\d{1,2}日")
_ARTICLE_HEAD_RE = re.compile(r"^## \d+、")


def _drop_subject_roster_lines(md, facts, articles):
    """Drop roster entries for the protagonist himself inside 《刺客列传》, whose model-appended
    death line is isomorphic to a victim entry; returns (new md, lines removed)."""
    asa = next((i for i, a in enumerate(articles, 1)
                if (a or {}).get("key") == "assassins"), None)
    if asa is None:
        return md, 0
    p = facts.get("protagonist") or {}
    label = str(p.get("label") or "")
    name = str(p.get("name") or "")
    # a two-character name is ambiguous: accept it only through the full label
    idents = [x for x in (label, name) if x and (x == label or len(x) >= 3)]
    if not label and not name:
        return md, 0
    # real victims from the roster (group kin included) stay, even when their label suffix matches the subject.
    victims = set()
    for k in (facts.get("killed") or []):
        for it in [k] + list((k or {}).get("group") or []):
            for key in ("label", "name"):
                v = str((it or {}).get(key) or "")
                if v:
                    victims.add(v)
    head = f"## {asa}、《{(articles[asa - 1] or {}).get('title') or ''}》"
    out, dropped, inside, sample = [], 0, False, ""
    for ln in md.split("\n"):
        if _ARTICLE_HEAD_RE.match(ln):
            inside = (ln.strip() == head)
            out.append(ln)
            continue
        if inside:
            m = _ROSTER_ENTRY_RE.match(ln)
            if m:
                lab = m.group("label")
                if (lab not in victims
                        and any(lab == nm or (len(nm) >= 3 and lab.endswith(nm))
                                for nm in idents)
                        and ("死" in ln or "卒" in ln or "崩" in ln)):
                    dropped += 1
                    sample = sample or ln.strip()
                    continue
        out.append(ln)
    if dropped:
        llm.log(f"【刺客列传】删除传主本人的名录条目 {dropped} 行 "
                f"(本篇名录只列死于主角之手者): {sample[:60]}")
    return "\n".join(out), dropped


# intro_user asks the model for its own title and byline while _assemble prepends the programmatic ones,
# so every finished article opens with two headings; the programmatic pair stays and the model's is stripped.
_INTRO_HEAD_RES = (
    # (1) heading line: optional quote/bold/label prefix wrapping a 《…》 title
    re.compile(r"^[>\-*+\s]*#{0,6}[>\-*+\s]*(?:标题|题目)?\s*[：:]?\s*"
               r"《[^》]{1,60}》[>\-*+\s]*$"),
    # (2) byline line: short line with '｜' plus a role/lifespan field label
    re.compile(r"^[>\-*+]{0,2}\s*\**[^\n｜|]{0,40}[｜|][^\n]{0,8}"
               r"(?:人物|生卒|生平)[：:][^\n]{0,80}$"),
    # (3) short byline starting the line with the house or person field
    re.compile(r"^[>\-*+]{0,2}\s*\**(?:家族|人物)[：:][^\n]{0,120}$"),
    # (4) prompt placeholder echoed verbatim as a bare label line; the model re-emits 【总纲】 as a
    # markdown heading often enough that the optional '#' prefix belongs here too (「## 总纲」)
    re.compile(r"^[>\-*+\s]*#{0,6}[>\-*+\s]*(?:总纲正文|总纲|正文|传记正文)\s*[：:…]*$"),
)


def _strip_intro_head(intro):
    """Strip model-written title/byline lines from the start of the intro (idempotent):
    at most 4 blank-skipping lines drop, the scan stops at the first non-matching line."""
    intro = intro or ""
    lines = intro.split("\n")
    i, dropped, sample = 0, 0, ""
    while i < len(lines) and dropped < 4:
        s = lines[i].strip()
        if not s:
            i += 1
            continue
        if not any(r.match(s) for r in _INTRO_HEAD_RES):
            break
        sample = sample or s
        dropped += 1
        i += 1
    if not dropped:
        return intro
    llm.log(f"总纲开头剥掉模型另写的标题/题记行 {dropped} 行 "
            f"(标题与题记由组装侧统一添加): {sample[:60]}")
    return "\n".join(lines[i:]).strip()


def _assemble_span(facts):
    """Byline status span for _assemble (uses Facts.date when bound, else fmt_cn_date)."""
    _fi = facts.get("_facts")
    _date = _fi.date if _fi is not None else llm.fmt_cn_date
    death = facts.get("player_death")
    re_end = facts.get("reign_end")            # abdication/retirement outranks the death record
    if re_end:
        return f"{re_end.get('reason_zh') or '让位'}，此为终传"
    if death:
        return f"死于{_date(death.get('date'))}，此为终传"
    cutoff = facts.get("as_of") or facts.get("last_date")
    return f"截至{_date(cutoff or '?')}"


def _assemble_from_parts(protagonist_name, house, span, appendix, intro, leads, sections, articles):
    """Assemble full biography Markdown from precomputed header fields and generated sections."""
    parts = [
        f"# 《{protagonist_name}传》",
        f"> 家族：{house}｜人物：{protagonist_name}｜{span}",
        "",
        # _strip_intro_head drops the model-written head, leaving the programmatic title and byline above.
        _strip_intro_head(intro),
    ]
    for i, a in enumerate(articles, 1):
        parts.append("")
        parts.append("---")
        parts.append("")
        parts.append(f"## {i}、《{a['title']}》")
        parts.append("")
        parts.append(leads[a["key"]])
        for s in a["sections"][1:]:
            parts.append("")
            parts.append(sections[(a["key"], s["key"])])
    if appendix:
        parts.append("")
        parts.append("---")
        parts.append("")
        parts.append(f"## {len(articles) + 1}、终传附录")
        parts.append("")
        parts.append(appendix)
    return "\n".join(parts)


def _assemble(facts, intro, leads, sections, articles):
    p = facts["protagonist"]
    house = _house_text(facts)
    span = _assemble_span(facts)
    death = facts.get("player_death")
    re_end = facts.get("reign_end")
    # The appendix belongs to every terminal article, whether it ends in death or in a
    # non-death exit (abdication / deposition / going landless): the genealogy and the
    # timeline come from facts and carry no death-only field.
    appendix = _appendix_text(facts) if (death or re_end) else ""
    return _assemble_from_parts(p.get("name") or "", house, span, appendix,
                                intro, leads, sections, articles)


def _appendix_text(facts):
    """Terminal-article appendix (family tree + timeline) rendered from facts, no LLM call:
    list items with year/month/day folding, protagonist/family events only, deduped by (date, event key)."""
    lines = []
    gen = facts.get("genealogy") or []
    if gen:
        # v113 (user 2026-10-07): the printed 世系 stays where it was; the drawn 家谱 lives behind the
        # reading page's 家谱 button, built by `htmlview` from `facts["genealogy_tree"]`.
        # v115 (user 2026-10-08): the 世系 lines carry their own Markdown — the 凡例, the 世系图 chain,
        # a 世次 heading and a protagonist's head are paragraphs, only the kin rows are list items —
        # so they are emitted verbatim instead of every one of them turning into a bullet.
        lines.append("### 世系")
        lines.extend(gen)
        for ln in ((facts.get("protagonist") or {}).get("house_history") or []):
            if ln:
                lines.append(ln)
    names = set()
    p = facts["protagonist"] or {}
    pname = p.get("name") or ""
    if pname:
        names.add(pname)
    # names from the subject's OWN generation of the genealogy: everything after the colon
    # (wife/concubine/children/parents/siblings). The appendix now carries every played
    # generation, so the filter reads `genealogy_subject` (the subject's own block) and never the
    # ancestors' households, which would flood the timeline with their people.
    gen_subj = facts.get("genealogy_subject")
    if not gen_subj:
        # older snapshots carry only the subject's block plus their header lines; the chain rows are
        # the only ones joining names with ─, so both layouts keep them out of the name filter
        gen_subj = [ln for ln in gen
                    if ln.strip() and not ln.startswith(("凡例：", "世系图：", "〈"))
                    and " ─ " not in ln]
    for ln in gen_subj:
        if "：" in ln:
            for nm in ln.split("：", 1)[1].replace("、", " ").split():
                if nm:
                    names.add(nm)
    # protagonist-related events, grouped by (year, month, day) → semantic key → (priority, text).
    # v122: an imprisonment is always the subject's own act (facts builds that module from the
    # memories he owns as the jailer), and the punishment sentence names only the prisoner, so the
    # name filter alone would drop those rows from the appendix.
    _SUBJECT_ACT_TYPES = frozenset({"imprisoned", "imprisoned_other", "war_capture"})
    events = [e for e in facts.get("timeline") or []
              if (e.get("type") or "") in _SUBJECT_ACT_TYPES
              or any(n and n in e["text"] for n in names)]
    by_day = {}   # (y, m, d) -> {event key: (priority, text)}; d == 0 means "month-granularity row"

    def _add(y, mo, d, body):
        key = _timeline_event_key(body)
        if key is None:
            return
        cur = by_day.setdefault((y, mo, d), {})
        prio = _timeline_event_priority(body, pname)
        old = cur.get(key)
        if old is None or prio > old[0]:
            cur[key] = (prio, body)

    # `_pair_war_events` writes the outcome's own date into the declaring row's body
    # ("…应战；962年7月6日，…战胜…。"), which under a day grid makes the row contradict its own cell.
    # Such a body becomes two dated events (方案 v121 §2.4(4)).
    def _split_embedded(y, mo, d, body):
        """[(y, mo, d, text)] — one entry, or two when the body embeds a second date."""
        i = body.find("；")
        if i < 0:
            i = body.find(";")
        if i <= 0:
            return [(y, mo, d, body)]
        tail = body[i + 1:].lstrip()
        dm = llm.cn_date_prefix(tail)
        eymd = llm.parse_cn_date_text(dm) if dm else None
        rest = tail[len(dm):] if dm else ""
        if rest.startswith(("，", ",")):
            rest = rest[1:]
        if not eymd or not rest:
            return [(y, mo, d, body)]
        head = body[:i].rstrip("。 \u3000") + "。"
        ey, emo, ed = (int(x) for x in eymd.split("."))
        return [(y, mo, d, head), (ey, emo, ed, rest)]

    for e in events:
        y, mo, d = 0, 0, 0
        try:
            # `YYYY.M` (a same-month aggregate row, see facts._merge_same_month_events) carries no day:
            # d stays 0 and the row is printed at the month level instead of being dropped.
            _parts = [int(x) for x in str(e.get("date")).split(".")[:3]]
            y = _parts[0]
            mo = _parts[1] if len(_parts) > 1 else 1
            d = _parts[2] if len(_parts) > 2 else 0
        except Exception:
            continue
        body = llm.strip_cn_date_prefix(e["text"])
        for (yy, mm, dd, part) in _split_embedded(y, mo, d, body):
            _add(yy, mm, dd, part)
    if by_day:
        lines.append("")
        lines.append("### 大事年表")
        _fi = facts.get("_facts")
        _year = _fi.raw_year if _fi is not None else llm.fmt_cn_year
        n_year, n_month = {}, {}
        for (y, mo, d), evs in by_day.items():
            n_year[y] = n_year.get(y, 0) + len(evs)
            n_month[(y, mo)] = n_month.get((y, mo), 0) + len(evs)
        last_y, last_mo = None, None
        for (y, mo, d) in sorted(by_day):
            bodies = [b for _, b in sorted(by_day[(y, mo, d)].values(),
                                           key=lambda x: -x[0])]
            # 1 Jan is a year-level date (unknown birth date / yearly snapshot): year only
            year_only = (mo == 1 and d == 1)
            if n_year[y] == 1:
                for body in bodies:
                    if year_only:
                        lines.append(f"- {_year(y)} {body}")
                    elif d == 0:
                        lines.append(f"- {_year(y)}{mo}月 {body}")
                    else:
                        lines.append(f"- {_year(y)}{mo}月{d}日 {body}")
                continue
            if y != last_y:
                lines.append(f"- {_year(y)}")
                last_y = y
                last_mo = None
            if year_only:
                for body in bodies:
                    lines.append(f"  - {body}")
                last_mo = None
                continue
            if n_month[(y, mo)] == 1:
                for body in bodies:
                    if d == 0:
                        lines.append(f"  - {mo}月 {body}")
                    else:
                        lines.append(f"  - {mo}月{d}日 {body}")
                last_mo = mo
                continue
            if mo != last_mo:
                lines.append(f"  - {mo}月")
                last_mo = mo
            for body in bodies:
                lines.append(f"    - {body}" if d == 0 else f"    - {d}日 {body}")
    return "\n".join(lines)


def _timeline_event_key(body):
    """Semantic key collapsing the several phrasings of one death or birth event into one
    key (the date participates separately); other events key on the raw text."""
    m = re.match(r"^.+?的(?:亲属|友人)(.+去世。)$", body)
    if m:
        return ("亡", m.group(1))
    m = re.match(r"^.+?的仇人(.+去世。)$", body)
    if m:
        return ("亡", m.group(1))
    m = re.match(r"^(.+?)死于(?:%s)" % llm.CN_DATE_PATTERN, body)
    if m:
        return ("亡", m.group(1) + "去世。")
    m = re.match(r"^.+?(?:得长子|得长女|添子|添女)(.+。)$", body)
    if m:
        return ("生", m.group(1))
    if re.match(r"^.+?得孪生(?:子|女)。$", body):
        return ("生", "孪生子。")
    if re.match(r"^.+?产下死婴。$", body):
        return ("生", "产下死婴。")
    if re.match(r"^.+?流产。$", body):
        return ("生", "流产。")
    if re.match(r"^.+?幼子夭折。$", body):
        return ("生", "幼子夭折。")
    if re.match(r"^.+?婴儿夭折。$", body):
        return ("生", "婴儿夭折。")
    return ("事", body)


def _timeline_event_priority(body, pname):
    """Ranking when several viewpoints of one event compete: death record (fullest) >
    death memory > rest; within a tier, text opening with the protagonist's name wins."""
    if re.search(r"死于(?:%s)" % llm.CN_DATE_PATTERN, body):
        tier = 2
    elif re.search(r"的(?:亲属|友人|仇人).+?去世。$", body):
        tier = 1
    else:
        tier = 0
    return tier * 10 + (1 if pname and body.startswith(pname) else 0)


# ---------------------------------------------------------------------------
# main flow
# ---------------------------------------------------------------------------

def _assassin_sections(n):
    """Sections of the assassins board: kills split into 1 (<30), 2 (30-59) or 3 (>=60) slices
    in death order; with 1-2 kills the lead uses the single-subject requirement (`lead_one`)."""
    if n >= 60:
        mids = ["mid1", "mid2", "mid3"]
    elif n >= 30:
        mids = ["mid1", "mid2"]
    else:
        mids = ["mid"]
    lead_req = style.SECTION_REQ["assassins"]["lead"]
    if n <= 2:
        lead_req = (style.SECTION_REQ["assassins"].get("lead_one") or lead_req)
    secs = [{"key": "lead", "title": style.SECTION_TITLES["assassins"]["lead"],
             "req": lead_req}]
    chunk = (n + len(mids) - 1) // len(mids)
    for i, k in enumerate(mids):
        lo, hi = i * chunk, min((i + 1) * chunk, n)
        secs.append({"key": k, "title": style.SECTION_TITLES["assassins"][k],
                     "req": style.SECTION_REQ["assassins"][k],
                     "slice": (lo, hi)})
    return secs


def _chrono_mid_req(base_req, idx, total, periods, last=False, family=False):
    """Board requirement for one chronicle chunk: prefixes `base_req` with the chunk's scope
    (reigns, year spans, index/total), taken from the same `dynasty_chronicle` data as the material block."""
    names = [p.get("name") or "" for p in (periods or []) if p.get("name")]
    head = "本请求只写这一节"
    if total > 1:
        head += f"（第{idx + 1}节，共{total}节）"
    head += "。"
    if family:
        head += "本板块写先世各位统治者的辈分次序与事迹：" + "、".join(names) + "。"
    else:
        spans = []
        for p in (periods or []):
            _s = str(p.get("start") or "").split(".", 1)[0]
            _e = str(p.get("end") or "").split(".", 1)[0] if p.get("end") else ""
            if _s:
                spans.append(f"{p.get('name') or ''}（{llm.fmt_raw_year(_s)}至"
                             f"{llm.fmt_raw_year(_e) if _e else '今'}）")
        head += "本板块写这几朝：" + "、".join(names) + "。"
        if spans:
            head += "年代区间：" + "、".join(spans) + "。"
    if last:
        head += "本板块是本篇的末节，写到传主在位的最后一年为止。"
    return head + "\n\n" + (base_req or "")


def _chrono_wars_in(dc, period, prev_cut=None):
    """War lines for one chronicle chunk, cut on chunk end years rather than reign spans so
    interregnum wars between reigns are not dropped; the last chunk takes the remainder."""
    wars = [w for w in ((dc or {}).get("wars") or []) if w]
    if not wars:
        return []
    ps = (period or {}).get("periods") or [period or {}]

    def _yr(s):
        """Date string to four-digit year ('868.1.1' -> '868'; empty for a missing value)."""
        return str(s or "").split(".", 1)[0]

    cut = ""
    for p in reversed(ps):
        if p.get("end"):
            cut = _yr(p.get("end"))
            break
    lo = _yr(prev_cut)
    out = []
    for w in wars:
        m = re.match(r"^(\d{3,4})年", w)
        yr = m.group(1) if m else ""
        if not yr:
            continue
        if lo and yr < lo:
            continue
        if cut and yr >= cut:
            continue
        out.append(w)
    return out


def _chrono_dedup_wars(wars):
    """Merge the two sides of one war into a single line, keyed by (campaign start date, sorted
    name pair); a side carrying an outcome is preferred, mirrored outcome phrasings counting as one."""
    _RE = re.compile(r"^(\d{3,4}年\d{1,2}月\d{1,2}日)(.+?)(?:兴兵讨|应战拒)(.+?)；")
    out, idx = [], {}
    for w in wars:
        if not w:
            continue
        m = _RE.match(w)
        if not m:
            out.append(w)
            continue
        key = (m.group(1), tuple(sorted((m.group(2), m.group(3)))))
        tail = w.split("；", 1)[1] if "；" in w else ""
        won = "战胜" in tail
        j = idx.get(key)
        if j is None:
            idx[key] = len(out)
            out.append(w)
        elif won and "战胜" not in out[j].split("；", 1)[1]:
            out[j] = w
    return out


def _same_period(a, b):
    """True when two periods are the same reign, compared by (name, start); after a JSON round
    trip `current` and its twin in `periods` are distinct objects, so an `is` check would double it."""
    if not a or not b:
        return False
    return (a.get("name"), a.get("start")) == (b.get("name"), b.get("start"))


def _chrono_keep_rows(p):
    """One reign with the rows its material gate keeps: `rows` and the three parallel arrays
    (`rows_detail` / `rows_dates` / `rows_ids`) filtered together, so a chunk is never planned around
    a row the fact block will drop.

    Returns `p` itself when nothing changes, so the caller's identity checks still work."""
    rows = list(p.get("rows") or [])
    dets = list(p.get("rows_detail") or [])
    if len(dets) < len(rows):
        return p
    keep = [i for i, d in enumerate(dets) if d]
    if len(keep) == len(rows):
        return p
    out = dict(p)
    out["rows"] = [rows[i] for i in keep]
    out["rows_detail"] = [dets[i] for i in keep]
    for k in ("rows_dates", "rows_ids"):
        arr = list(p.get(k) or [])
        out[k] = [arr[i] for i in keep] if len(arr) >= len(rows) else []
    return out


def _chrono_usable(p):
    """True when a reign can stand as its own chronicle chunk: at least 2 rulers, since one
    ruler leaves nothing beyond accession/birth/death to write and invites invention."""
    return len([r for r in (_chrono_keep_rows(p).get("rows") or []) if r]) >= 2


def _chrono_row_chunks(p, per=None):
    """Split one reign into `per`-row chunks (default F.CHRONICLE_ROWS_PER_SECTION) spread as evenly
    as possible; a whole-reign request overruns one reply, and each chunk ends at the next chunk's
    `rows_dates` accession. Even spreading keeps the last chunk from degenerating into a single row —
    that lone row used to be the biographee's own, and losing it to the material gate left the
    closing section with nothing to write."""
    p = _chrono_keep_rows(p)
    rows = [r for r in (p.get("rows") or [])]
    if not rows:
        return [p]
    per = max(1, int(per or getattr(F, "CHRONICLE_ROWS_PER_SECTION", 4)))
    if len(rows) <= per:
        return [p]
    dates = list(p.get("rows_dates") or [])
    ids = list(p.get("rows_ids") or [])
    dets = list(p.get("rows_detail") or [])
    n = -(-len(rows) // per)                    # ceil: 9 rows / 4 -> 3 chunks of 3
    base, extra = divmod(len(rows), n)
    out, i = [], 0
    for k in range(n):
        m = base + (1 if k < extra else 0)
        chunk = rows[i:i + m]
        seg = dict(p)
        seg["rows"] = chunk
        seg["rows_detail"] = dets[i:i + m] if len(dets) >= len(rows) \
            else [None] * len(chunk)
        seg["rows_dates"] = dates[i:i + m] if len(dates) >= len(rows) else []
        seg["rows_ids"] = ids[i:i + m] if len(ids) >= len(rows) else []
        if seg["rows_dates"]:
            seg["start"] = seg["rows_dates"][0]
        j = i + m
        if j < len(rows) and len(dates) >= j + 1:
            seg["end"] = dates[j]
        out.append(seg)
        i += m
    if out:
        out[-1]["end"] = p.get("end")
    return out


def _chrono_split(periods, cap=None):
    """Split reigns into <= `cap` sections (default `facts.CHRONICLE_MID_MAX`) after cutting long
    reigns by ruler count; a section joins its reign names and takes the span's start/end."""
    ps = []
    for p in (periods or []):
        if _chrono_usable(p):
            ps.extend(_chrono_row_chunks(p))
    if not ps:
        return []
    cap = max(1, int(cap if cap is not None
                     else getattr(F, "CHRONICLE_MID_MAX", 4)))
    n = max(1, min(cap, len(ps)))
    base, extra = divmod(len(ps), n)
    out, i = [], 0
    for k in range(n):
        m = base + (1 if k < extra else 0)
        chunk = ps[i:i + m]
        i += m
        if not chunk:
            continue
        out.append({
            "name": "、".join(p.get("name") or "" for p in chunk),
            "start": chunk[0].get("start"),
            "end": chunk[-1].get("end"),
            "ids": [x for p in chunk for x in (p.get("ids") or [])],
            "rows": [r for p in chunk for r in (p.get("rows") or [])],
            "rows_detail": [d for p in chunk
                            for d in (p.get("rows_detail")
                                      or [None] * len(p.get("rows") or []))],
            "periods": chunk})
    return out


def _uniq_names(seq):
    """The list without repeats, order kept (a household roster lists kin, and a wife who is also
    a daughter is named once per group, not once per mention)."""
    out, seen = [], set()
    for x in seq:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _mid_req_for_group(base_req, idx, total, group):
    """Board requirement for one household group request: prefixes `base_req` with the
    scope of this group — kind "spouse" one wife's house, kind "child" one group of children."""
    label = (group or {}).get("label") or ""
    kids = list((group or {}).get("children") or [])
    kind = (group or {}).get("kind") or "spouse"
    mates = list((group or {}).get("mates") or [])
    names = [str(x) for x in ((group or {}).get("names") or []) if x]
    # `names` is the household's kin in one flat list -- the wives first, then the children born to
    # them (facts.household_groups). Read as one run of 「、」 it put a wife and her own two husbands
    # side by side and let the model take a brother for her son (docs/方案_v104 问题 6-A), so the
    # roster now states the two groups.
    n_mates = min(len(mates), len(names))
    mate_names = _uniq_names(names[:n_mates])
    kid_names = _uniq_names(names[n_mates:])
    who = ""
    if kind == "spouse" and (mate_names or kid_names):
        bits = []
        if mate_names:
            bits.append("妻妾：" + "、".join(mate_names))
        if kid_names:
            bits.append("子女：" + "、".join(kid_names))
        who = "；".join(bits)
    if not who:
        who = "、".join(names) if names else label
    head = ""
    if kind == "child":
        head = f"本请求只写这一组子女：{who}"
        if total > 1:
            head += f"（第{idx + 1}节，共{total}节）"
        head += "。"
        if len(kids) > 1:
            head += (f"本组子女共{len(kids)}人，已随本组档案一并给出；"
                     "本板块逐人写出他们的受任、婚配、子嗣与家中的事。")
        else:
            head += ("本板块写这一名子女的成年行迹：受任何职、与何人成婚、"
                     "已育子女，以及与父母的往来。")
    else:
        head = f"本请求只写这一房：{label}"
        if total > 1:
            head += f"（第{idx + 1}节，共{total}节）"
        head += "。"
        head += f"这一房是{who}。"
        if len(mates) > 1:
            head += (f"这一房含{len(mates)}位妻妾，已随本组档案一并给出；"
                     "本板块逐人写出她们的结婚、感情与家中的事。")
        if kids:
            head += (f"这一房所出的未成年子女共{len(kids)}人，"
                     "已随本组档案一并给出；本板块写这一房的夫妻、子女与家中的事。")
        elif len(mates) <= 1:
            head += "本板块写这一房夫妻与家中的事。"
    return head + "\n\n" + (base_req or "")


# ---------------------------------------------------------------------------
# Article cap and material/importance gating
# ---------------------------------------------------------------------------
ARTICLE_MAX = 10
# Friend/enemy gate: events recorded for the subject himself; fewer than 3 leaves only padding.
SUBJECT_ART_MIN_EVENTS = 3
# Article priority (higher kept first), consulted only over the cap; picks keep their original order.
_ARTICLE_PRIO = {
    "benji": 100,      # annals
    "jiashi": 90,      # household
    "assassins": 84,   # assassins
    "lvzhi": 79,       # republic laws
    "secrets": 82,     # secrets
    "friend": 80,      # friend
    "enemy": 80,       # enemy
    "feuds": 76,       # family feuds
    "shanglu": 78,     # trade routes (CK3 1.21)
    "shihuo": 66,      # local market price trends (CK3 1.21, landed only)
    "artifacts": 74,   # artifacts
    "liyi": 72,        # rites
    "chaoju": 70,      # dynasty chronicle (final article only)
    "youxia": 68,      # knights-errant and merchant companies (landless)
    "qizu": 60,        # wife's kin
    "qunying": 50,     # court notables
}


def _subject_has_material(facts, cid):
    """True when facts.characters[<cid>].events holds at least SUBJECT_ART_MIN_EVENTS
    entries — the same pool the article body draws on; a missing profile counts as none."""
    if cid is None:
        return False
    p = (facts.get("characters") or {}).get(str(cid)) or {}
    return len(p.get("events") or []) >= SUBJECT_ART_MIN_EVENTS


def _liyi_has_material(facts):
    """Gate for the rites article: needs rite/rite_profile and >=2 rite_history entries,
    >=2 personal_tenets or a holy_order; rite_tenet_changes only feeds mid, not the gate."""
    if not (facts.get("rite") or facts.get("rite_profile")):
        return False
    return len(facts.get("rite_history") or []) >= 2 \
        or len(facts.get("personal_tenets") or []) >= 2 \
        or bool(facts.get("holy_orders"))


def _liyi_has_mid(facts):
    """True when the rites mid section has material: personal_tenets, holy_orders,
    rite_history or rite_tenet_changes (disjoint from the lead's rite_profile slice)."""
    return bool(facts.get("personal_tenets")) \
        or bool(facts.get("holy_orders")) \
        or bool(facts.get("rite_history")) \
        or bool(facts.get("rite_tenet_changes"))


def _liyi_has_tail(facts):
    """True when the third rites section has material: facts.church_chronicle, which both
    modes fill (the church's councils for its own faith, the subject's rite head's rulings
    otherwise)."""
    return bool(facts.get("church_chronicle"))


def _liyi_req(facts):
    """Rites theme/section requirements built only from blocks actually sent: lead and tail align
    to facts.rite_profile / facts.church_chronicle line prefixes; focus omits holy orders (sent by
    mid alone) and the core-tenet topic (sent by the tail's own request; every section receives
    focus, and the mid carries no core-tenet material since v101)."""
    prof = [str(x) for x in (facts.get("rite_profile") or [])]

    def _has(prefix):
        return any(x.startswith(prefix) for x in prof)

    first = "所奉礼仪的名目"
    if _has("源自"):
        first += "与源流"
    if _has("礼仪领袖"):
        first += "、礼仪领袖为谁"
    tail = []
    if _has("核心教义"):
        tail.append("核心教义逐条点名")
    _fv, _sf = _has("宗教热情"), _has("灵性满足")
    if _fv and _sf:
        tail.append("宗教热情与灵性满足按档位词写出")
    elif _fv:
        tail.append("宗教热情按档位词写出")
    elif _sf:
        tail.append("灵性满足按档位词写出")
    if _has("个人教义"):
        tail.append("个人教义写出当前所奉的条目")
    lead = "写传主所受之礼：" + first + "。" \
        + ("".join(x + "，" for x in tail[:-1]) + tail[-1] + "。" if tail else "")

    mid_bits, focus_bits = [], []
    if facts.get("rite_history"):
        mid_bits.append("受礼、改礼、立礼的年月与缘由")
        focus_bits.append("受礼、改礼、立礼")
    if facts.get("personal_tenets"):
        mid_bits.append("他本人采纳个人信条的更替年份")
        focus_bits.append("个人教义之更替")
    if facts.get("rite_tenet_changes"):
        mid_bits.append("礼仪核心教义的演变")
        focus_bits.append("本礼核心教义之更替")
    if facts.get("holy_orders"):
        mid_bits.append("他建立或庇护的修会，逐所写出立会年份、会规、"
                        "所领教堂领地与现任首领")
    src = style.SECTION_REQ.get("liyi", {})
    # ---- tail: the church's councils and papal bulls, or the rite head's rulings ----
    # Only the lines actually sent are requested, matched against facts.church_chronicle.
    cc = [str(x) for x in (facts.get("church_chronicle") or [])]
    _cc_rite = facts.get("church_chronicle_kind") == "rite"

    def _cc_hit(*needles):
        return any(n in x for x in cc for n in needles)

    tail_bits, tail_focus = [], []
    if cc:
        if any(x.startswith("教会局面") for x in cc):
            tail_bits.append("教会当下的局面")
            tail_focus.append("教会局面")
        if _cc_hit("举行大公会议"):
            tail_bits.append("大公会议的日期与主持者")
            tail_focus.append("大公会议")
        if _cc_hit("颁布教宗诏书"):
            tail_bits.append("教宗诏书的颁布者与日期")
            tail_focus.append("教宗诏书")
        if _cc_hit("教会大分裂", "对立教宗"):
            tail_bits.append("大分裂与对立教宗之立")
        if _cc_hit("异端爆发", "异端礼仪", "异端复兴", "新礼仪", "分歧礼仪"):
            tail_bits.append("异端之兴与新礼之立")
        if _cc_hit("将原先", "将「", "列为", "改为"):
            tail_bits.append("礼仪领袖定夺的教义条目、旧新之别与定夺的年月"
                             if _cc_rite else
                             "会议与诏书定夺的教义条目、旧新之别与定夺的年月")
            tail_focus.append("定夺的教义条目、旧新之别与年月" if _cc_rite
                              else "会议与诏书所定夺的教义")
        if _cc_hit("改本礼信条", "主流礼仪信条", "本礼信条更改"):
            tail_bits.append("主流礼仪信条与禁忌的更替")
            tail_focus.append("主流礼仪信条之更替")
        if _cc_hit("改本礼核心教义", "增定核心教义", "核心教义去", "主流礼仪核心教义"):
            # The tail's own request carries this topic; it stays out of `focus`, which every
            # section of the article receives, and the mid section no longer has core-tenet
            # material (v101 moved it here).
            tail_bits.append("主流礼仪核心教义的更替与定夺者")
        if _cc_hit("大公教会地位"):
            tail_bits.append("失去大公教会地位之事")
        if not tail_focus:
            tail_focus.append("定夺之事与年月" if _cc_rite else "教会局面")
    return {
        "lead": lead or (src.get("lead") or ""),
        "mid": (("写礼仪与教义的沿革、传主在教门中的作为：" + "；".join(mid_bits) + "。")
                if mid_bits else (src.get("mid") or "")),
        "tail": ((("写本朝礼仪领袖对礼仪的定夺：" if _cc_rite
                   else "写本朝教会的大公会议与教宗诏书：")
                  + "；".join(tail_bits) + "。"
                  "年月与人名一律照本篇给出的事实写出。")
                 if tail_bits else
                 ((src.get("tail_rite") or "") if _cc_rite else (src.get("tail") or ""))),
        "focus": ("写礼仪的沿革与教门中的作为：" + "、".join(focus_bits)
                  + (("；并写礼仪领袖的定夺：" if _cc_rite
                      else "；并写大公会议与教宗诏书：")
                     + "、".join(tail_focus)
                     if tail_bits else "")
                  if focus_bits else
                  (("写传主所受之礼、本朝礼仪领袖对礼仪的定夺" if _cc_rite
                    else "写传主所受之礼、本朝教会的大公会议与教宗诏书")
                   if tail_bits else "写传主所受之礼与其教门中的作为")),
    }


def _apply_article_cap(articles):
    """Drop articles beyond ARTICLE_MAX, keeping the top-scoring ones per _ARTICLE_PRIO and
    logging the rest. Picks are re-sorted by index, so the surviving order is unaltered."""
    n = len(articles)
    if n <= ARTICLE_MAX:
        return articles
    keep = sorted(range(n),
                  key=lambda i: (-_ARTICLE_PRIO.get(articles[i]["key"], 0), i))
    keep = sorted(keep[:ARTICLE_MAX])
    dropped = [articles[i]["title"] for i in range(n) if i not in set(keep)]
    llm.log(f"[篇目] 候选 {n} 篇超过上限 {ARTICLE_MAX}，"
            f"按重要性保留 {ARTICLE_MAX} 篇，略去: {'、'.join(dropped)}")
    return [articles[i] for i in keep]


def build_articles(facts, cache, cfg):
    """Assemble the article list for cfg.bio_sections, gate it on material and cap it at
    ARTICLE_MAX; friend/enemy need SUBJECT_ART_MIN_EVENTS events, rites needs _liyi_has_material."""
    pid = facts.get("player_id")
    pname = (facts["protagonist"] or {}).get("name") or "主角"
    style_name = facts.get("bio_style") or "east"
    friend, friend_fallback = _pick_friend(cache, as_of=facts.get("as_of"))
    if friend is not None and friend_fallback:
        friend = None  # no real friend: a stand-in colleague only retells the protagonist
    enemy = _enemy_for_facts(facts, cache)
    fname = ""
    ename = ""
    if friend is not None:
        fp = facts["characters"].get(str(friend)) or {}
        fname = fp.get("name") or ""
    if enemy is not None:
        ep = facts["characters"].get(str(enemy)) or {}
        ename = ep.get("name") or ""
    sec_keys = [s for s in ("lead", "mid")]  # lead/mid only; the 太史公曰 verdict comes from the outline
    # household article wording varies with the material; decided once, see _jiashi_variant
    facts["_jiashi_variant"] = _jiashi_variant(facts, cache)

    def mk_sections(key):
        titles = style.SECTION_TITLES.get(key, {})
        _var = (style.JIASHI_VARIANTS.get(facts.get("_jiashi_variant") or "")
                if key == "jiashi" else None)
        # rites requirements come per block this article really carries (see _liyi_req)
        _dyn = (facts.get("_liyi_req") or {}) if key == "liyi" else {}
        if _var:
            titles = dict(titles)
            titles["lead"] = _var["lead_title"]
            titles["mid"] = _var["mid_title"]
        defaults = {"lead": "开篇", "mid": "纪事"}
        # Household mid is written group by group from two pools (spouse, child), capped at
        # facts.JIASHI_MID_MAX = 5 sections (6 with the lead), quota split by material weight; no groups → one block.
        if key == "jiashi":
            groups = facts.get("household_groups") or []
            mid_title = titles.get("mid") or defaults["mid"]
            kid_title = "诸子行迹"
            mid_req = _section_req((_var or {}).get("mid")
                                   or style.SECTION_REQ.get(key, {}).get("mid")
                                   or "按传记笔法写作。", facts)
            kid_req = _section_req((_var or {}).get("kid")
                                   or style.SECTION_REQ.get(key, {}).get("kid")
                                   or "按传记笔法写作。", facts)
            secs = [{"key": "lead",
                     "title": titles.get("lead") or defaults["lead"],
                     "req": _section_req(
                         (_var or {}).get("lead")
                         or style.SECTION_REQ.get(key, {}).get("lead")
                         or "按传记笔法写作。", facts)}]
            if groups:
                for i, g in enumerate(groups):
                    _kind = g.get("kind") or "spouse"
                    _is_kid = _kind == "child"
                    secs.append({
                        "key": (f"kid{i + 1}" if _is_kid else f"mid{i + 1}"),
                        "title": "%s·%s" % (
                            (kid_title if _is_kid else mid_title),
                            g.get("label") or ("第%d节" % (i + 1))),
                        "req": _mid_req_for_group(
                            kid_req if _is_kid else mid_req, i, len(groups), g),
                        "members": list(g.get("ids") or []),
                        "block_title": f"家室档案·{g.get('label') or ''}",
                    })
            else:
                secs.append({"key": "mid",
                             "title": mid_title, "req": mid_req})
            return secs
        if key == "chaoju":
            # One row per ruler, split by dynasty into <= facts.CHRONICLE_MID_MAX sections, current dynasty
            # last, each its own concurrent request; a protagonist-only title becomes a family chronicle.
            _dc = (facts.get("realm") or {}).get("dynasty_chronicle") or {}
            _periods = list(_dc.get("periods") or [])
            _fam = bool(_dc.get("family"))
            _src = style.SECTION_REQ.get(key, {})
            _lead_req = _section_req((_var or {}).get("lead") or _src.get("lead")
                                     or "按传记笔法写作。", facts)
            _mid_base = _section_req((_var or {}).get("mid") or _src.get("mid")
                                     or "按传记笔法写作。", facts)
            _ttl = dict(titles)
            if _fam:
                _ttl["lead"] = _ttl.get("family_lead") or _ttl.get("lead")
            secs = [{"key": "lead",
                     "title": _ttl.get("lead") or defaults["lead"],
                     "req": _lead_req}]
            if _fam:
                secs.append({"key": "mid", "title": _ttl.get("family_mid") or "纪事",
                             "req": _mid_base, "periods": _periods})
            else:
                # dynasties split as evenly as possible, the current one reserved for the last section.
                _cur = _dc.get("current") or {}
                _all = [p for p in _periods if _chrono_usable(p)]
                if _cur.get("rows") and _cur not in _all:
                    _all.append(_cur)
                _hist = [p for p in _all
                         if not (_same_period(p, _cur))]
                _cap = max(1, int(getattr(F, "CHRONICLE_MID_MAX", 4)))
                if _cur.get("rows") and _hist:
                    _parts = _chrono_split(_hist, cap=_cap - 1)
                    # the current dynasty is chunked per person too; its last chunk takes mid_last
                    # and closes at the protagonist's final year.
                    for _cp in _chrono_row_chunks(_cur):
                        _parts.append({
                            "name": _cp.get("name"), "start": _cp.get("start"),
                            "end": _cp.get("end"), "ids": list(_cp.get("ids") or []),
                            "rows": list(_cp.get("rows") or []),
                            "rows_detail": list(_cp.get("rows_detail") or []),
                            "rows_dates": list(_cp.get("rows_dates") or []),
                            "periods": [_cp]})
                else:
                    # the current dynasty is the only one: a single mid section, with no earlier split,
                    # else that one dynasty would be written twice.
                    _parts = _chrono_split(_all, cap=_cap)
                _n = len(_parts)
                _prev_cut = None
                for _i, _p in enumerate(_parts):
                    _last = _i == _n - 1
                    _is_last = bool(_last and _n > 1 and _p is _parts[-1]
                                    and _cur.get("rows"))
                    _base = (_section_req(style.SECTION_REQ.get(key, {}).get(
                        "mid_last"), facts) if (_last and _n > 1) else _mid_base)
                    _sec = {
                        "key": "mid%d" % (_i + 1),
                        "title": _ttl.get("mid%d" % (_i + 1)) or f"纪事·王朝历代·{_i + 1}",
                        "req": _chrono_mid_req(_base, _i, _n, [_p], last=_is_last),
                        "periods": [_p], "prev_cut": _prev_cut, "is_last": _is_last}
                    secs.append(_sec)
                    _prev_cut = _p.get("end") or _prev_cut
            return secs
        if key == "lvzhi":
            _src = style.SECTION_REQ.get(key, {})
            secs = [{"key": "lead",
                     "title": titles.get("lead") or defaults["lead"],
                     "req": _section_req(_src.get("lead")
                                         or "按传记笔法写作。", facts)}]
            if (facts.get("laws") or {}).get("changes"):
                secs.append({"key": "mid",
                             "title": titles.get("mid") or defaults["mid"],
                             "req": _section_req(_src.get("mid")
                                                 or "按传记笔法写作。", facts)})
            return secs
        if key == "liyi":
            # Rites tail: the material gate lives in facts.church_chronicle; an empty mid still
            # gets a tail
            _src = style.SECTION_REQ.get(key, {})
            secs = [{"key": "lead",
                     "title": titles.get("lead") or defaults["lead"],
                     "req": _section_req(_dyn.get("lead") or _src.get("lead")
                                         or "按传记笔法写作。", facts)}]
            if _liyi_has_mid(facts):
                secs.append({"key": "mid",
                             "title": titles.get("mid") or defaults["mid"],
                             "req": _section_req(_dyn.get("mid") or _src.get("mid")
                                                 or "按传记笔法写作。", facts)})
            if _liyi_has_tail(facts):
                _rite_tail = facts.get("church_chronicle_kind") == "rite"
                _tail_title = (titles.get("tail_rite") or "纪事·礼仪领袖的定夺") \
                    if _rite_tail else (titles.get("tail") or "纪事·大公会议与教宗诏书")
                secs.append({"key": "tail",
                             "title": _tail_title,
                             "req": _section_req(_dyn.get("tail") or _src.get("tail")
                                                 or "按传记笔法写作。", facts)})
            return secs
        return [{
            "key": sk,
            "title": titles.get(sk) or defaults[sk],
            "req": _section_req(
                       _dyn.get(sk)
                       or (_var or {}).get(sk)
                       or style.SECTION_REQ.get(key, {}).get(sk)
                       or "按传记笔法写作。", facts),
        } for sk in sec_keys]
    _phase_words = "与".join(
        w for w, ok in (("战争", facts.get("protagonist_war")),
                        ("入狱", facts.get("protagonist_imprisoned"))) if ok)
    articles = [
        {"key": "benji", "title": f"本纪·{pname}", "subject": None,
         "theme": "人物生平",
         "focus": "只写公开的行迹：家世、执掌的地方"
                  + (f"、{_phase_words}" if _phase_words else "")
                  + "、家中添丁",
         "sections": mk_sections("benji")},
    ]
    if friend is not None and not _subject_has_material(facts, friend):
        llm.log(f"[篇目] 好友 {friend} 行迹不足 {SUBJECT_ART_MIN_EVENTS} 条，"
                f"《列传·{fname or '好友'}》整篇略去")
        friend = None
    if enemy is not None and not _subject_has_material(facts, enemy):
        llm.log(f"[篇目] 仇人 {enemy} 行迹不足 {SUBJECT_ART_MIN_EVENTS} 条，"
                f"《列传·{ename or '仇人'}》整篇略去")
        enemy = None
    if friend is not None:
        articles.append({"key": "friend", "title": f"列传·{fname or '好友'}",
                         "subject": fname, "theme": "好友传记（最亲近同僚的一生）",
                         "focus": "只写传主的生平，主角只在两人交游处出场",
                         "sections": mk_sections("friend")})
    if enemy is not None:
        articles.append({"key": "enemy", "title": f"列传·{ename or '仇人'}",
                         "subject": ename, "theme": "仇人传记（一生劲敌）",
                         "focus": "只写传主一生的行迹与结仇的起因，叙述客观平实",
                         "sections": mk_sections("enemy")})
    # The household article's theme/focus follow the same material branch as its requirements, else a
    # wifeless, childless protagonist still gets a title promising a wife and children, and the model invents them.
    _jv = style.JIASHI_VARIANTS.get(facts.get("_jiashi_variant") or "") or {}
    articles.extend([
        {"key": "jiashi", "title": "家室列传", "subject": None,
         "theme": _jv.get("theme") or "妻室子女的家庭画卷",
         "focus": _jv.get("focus") or "写家中的内情：结婚、感情脉络、子女来历与血脉之争",
         "sections": mk_sections("jiashi")},
    ])
    # The chronicle article is titled by the protagonist's top title and spans the dynasties since the
    # campaign start; with no obtainable title (an adventurer camp only) the whole article is skipped.
    _rlm = facts.get("realm") or {}
    _dc = _rlm.get("dynasty_chronicle") or {}
    _ttn = _rlm.get("top_title_name") or ""
    # Only the final biography triggers this article (F._is_final_bio_spec: no decade, a death date and a
    # cut-off equal to that death date); the check is repeated here per article.
    try:
        _final = bool(F._is_final_bio_spec(facts))
    except Exception:
        _final = False
    # Nomadic titles follow the following and its vassals, so a "dynasty chronicle" over them would
    # rename past reigns; the final biography under nomad_government skips the whole article.
    _nomad = ((facts.get("protagonist") or {}).get("government_key") or "") == "nomad_government"
    if _final and (_ttn or _dc) and not _nomad:
        _fam = bool(_dc.get("family"))
        _ttl = (_dc.get("name") or _ttn) if _fam else _ttn
        _t_fam = "家族历代" if _fam else "王朝的世代更替与改朝换代"
        _f_fam = ("按先世的辈分次序与他们持有的头衔，写家族的世代传承与传主的兴起"
                  if _fam else
                  "按各朝代的起止与历代统治者的继位缘由和卒讯，写改朝换代与主角的起落")
        articles.append(
            {"key": "chaoju", "title": f"{_ttl}历代记", "subject": None,
             "theme": _t_fam, "focus": _f_fam,
             "sections": mk_sections("chaoju")})
    if facts.get("house_feuds"):
        articles.insert(4, {"key": "feuds", "title": "家族恩怨录",
                            "subject": None,
                            "theme": "与主角家族关系不和的家族恩怨",
                            "focus": "写仇怨的来龙去脉：开战、胜负、夺地、对方的处境与关系档位",
                            "sections": mk_sections("feuds")})
    if facts.get("family_artifacts"):
        articles.insert(5, {"key": "artifacts", "title": "宝物志",
                            "subject": None,
                            "theme": "主角家族所藏重宝的流转历史",
                            "focus": "写每件重宝的来历与流转，借宝物写人",
                            "sections": mk_sections("artifacts")})
    killed = facts.get("killed") or []
    if _has_assassins(facts):
        articles.append({
            "key": "assassins", "title": "刺客列传·刀下诸魂",
            "subject": None, "theme": f"被主角杀死的 {len(killed)} 人的合传",
            "focus": "为每名死者立小传：其生平、与主角的交集、死时的情形",
            "sections": _assassin_sections(len(killed))})
    if (facts.get("laws") or {}).get("current"):
        articles.append({
            "key": "lvzhi", "title": "律法志·共和法度",
            "subject": None,
            "theme": "共和国现行法度与本时期的修法",
            "focus": "先列现行法度，再按时间写哪一年、哪一组由何法改为何法、谁提案",
            "sections": mk_sections("lvzhi")})
    if facts.get("protagonist", {}).get("landless") or \
            facts.get("protagonist", {}).get("merchant_company"):
        articles.append({
            "key": "youxia", "title": "游侠列传·行纪",
            "subject": None, "theme": "漂泊不定的行旅记录",
            "focus": "按行程次序写漂泊：每到一地的时间、驻扎的地方、与当地势力的交集",
            "sections": mk_sections("youxia")})
    if (facts.get("trade_routes") or {}).get("条陈"):
        articles.append({
            "key": "shanglu", "title": "商路志·舟车所至",
            "subject": None, "theme": "主角经营的商路与沿途市场",
            "focus": "逐条写商路的开设、承袭、货物、市场、商队与盈亏",
            "sections": mk_sections("shanglu")})
    if not facts.get("protagonist", {}).get("landless") and \
            (facts.get("food_goods") or {}).get("总览"):
        articles.append({
            "key": "shihuo", "title": "食货志·物价盈虚",
            "subject": None, "theme": "本地市场的货殖与物价",
            "focus": "按成交量写常易之货的价势、最大涨跌幅与走势断语",
            "sections": mk_sections("shihuo")})
    if facts.get("imperial_spouses"):
        articles.append({
            "key": "qizu", "title": "妻族传·帝胄姻亲",
            "subject": None, "theme": "妻族门第（公主头衔／中华皇帝之女·姐妹）",
            "focus": "写妻族门第与姻亲牵连（含妻室自身的经历）",
            "sections": mk_sections("qizu")})
    if facts.get("protagonist", {}).get("government") and \
            _is_admin(facts):
        articles.append({
            "key": "qunying", "title": "群英录·朝堂要员",
            "subject": None, "theme": "同朝要员的群像",
            "focus": "写同朝要员的名录与起落，以主角为参照",
            "sections": mk_sections("qunying")})
    # secrets article needs non-murder, family/retainer secrets or leverage; a murder-only run skips it
    if (facts.get("secrets") or {}).get("any"):
        articles.append({
            "key": "secrets", "title": "阴私录·隐事秘辛",
            "subject": None, "theme": "隐事与把柄（主人公不为人知的一面）",
            "focus": "写隐事的揭底：什么事、牵涉到谁、事情发生在哪一年、有谁知道",
            "sections": mk_sections("secrets")})
    # gated by _liyi_has_material: no rite, personal-tenet or holy-order evidence skips the rites article
    if _liyi_has_material(facts):
        # theme and requirements come from _liyi_req, which lists only blocks with data this run.
        _lq = _liyi_req(facts)
        facts["_liyi_req"] = _lq
        _anchor = 0
        for _i, _a in enumerate(articles):
            if _a.get("key") in ("jiashi", "feuds", "artifacts"):
                _anchor = _i + 1
        _secs = mk_sections("liyi")
        articles.insert(_anchor, {"key": "liyi", "title": "礼仪志·礼仪与教义",
                                  "subject": None,
                                  "theme": "传主所受之礼与个人教义的演变"
                                           + (("、本朝礼仪领袖对礼仪的定夺"
                                               if facts.get("church_chronicle_kind") == "rite"
                                               else "、本朝教会的大公会议与教宗诏书")
                                              if _lq.get("tail") else ""),
                                  "focus": _lq["focus"],
                                  "sections": _secs})
    elif facts.get("rite_profile"):
        llm.log("[篇目] 宗教面无实据 (无改礼、无信条更替、无修会)，"
                "《礼仪志》整篇略去 (本礼教义更替单独不作门槛, 见 `_liyi_has_material`)")
    # no church article: its material (the_christian_church) exists only in the 867 start.
    # cap: with more candidates than ARTICLE_MAX keep the top N by _ARTICLE_PRIO
    return _apply_article_cap(articles)

def _is_admin(facts):
    """True when the protagonist's government is administrative."""
    gov = (facts["protagonist"] or {}).get("government") or ""
    return gov in ("行政官制", "administrative_government")


def _names_path(cfg, cache):
    """Name-table path: prefers the per-campaign output/<family>/data/names.json over the
    global data/names.json, since character ids only mean anything inside one save."""
    folder = (cache or {}).get("output_folder") or ""
    if folder:
        p = os.path.join(cfg.get("output_dir", ""), folder, "data", "names.json")
        if os.path.isfile(p):
            return p
    return os.path.join(cfg.get("data_dir", ""), "names.json")


def reign_start(cache):
    """Accession date of the protagonist: the date on the player's own entry in
    cache["played_legacy"], used for the md header's reign field; '' when not in the chain."""
    pid = cache.get("player_id")
    if pid is None:
        return ""
    try:
        want = int(pid)
    except (TypeError, ValueError):
        return ""
    for e in cache.get("played_legacy") or []:
        if isinstance(e, dict) and e.get("cid") == want:
            return str(e.get("date") or "")
    return ""


BIO_PACKET_SCHEMA = 1


class _FrozenFactsStub:
    """Minimal Facts-compatible stub used when rendering a frozen bio packet without any melt.

    Supplies the exact two hooks post-processing (`_fix_kin_roles` / `_fix_person_names`) uses:
    `_kin_rev_index()` over the cache character table and `kin_chain_words_for(cid, subj)` from
    the frozen dictionary captured at trigger time.
    """

    def __init__(self, kin_chains, cache):
        self._kin_chains = kin_chains or {}
        self.cache = cache if isinstance(cache, dict) else {"characters": {}}
        self._kin_rev = None

    def _kin_rev_index(self):
        if self._kin_rev is None:
            self._kin_rev = F.kin_rev_index(self.cache.get("characters") or {})
        return self._kin_rev

    def kin_chain_words_for(self, cid, subj=None, paths=False):
        if subj is None:
            subj = self.cache.get("player_id")
        if subj is None or cid is None:
            return ()
        try:
            key = f"{int(subj)}:{int(cid)}"
        except (TypeError, ValueError):
            return ()
        return tuple(self._kin_chains.get(key) or ())


def _collect_frozen_kin_chains(facts, cache, articles):
    """Precompute `fi.kin_chain_words_for(cid, subj, paths=False)` for every (possessor, relative)
    pair `_fix_kin_roles` can query, so post-processing after melt deletion stays byte-identical."""
    fi = (facts or {}).get("_facts")
    pid = (cache or {}).get("player_id") or (facts or {}).get("player_id")
    if fi is None or pid is None:
        return {}, {}
    chars = (cache or {}).get("characters") or {}
    fam = (chars.get(str(pid)) or {}).get("family") or {}
    rel_ids = set()
    for key in ("primary_spouse", "spouse", "ever_spouses", "former_spouses",
                "concubine", "former_concubines", "father", "mother", "child", "siblings"):
        for x in (fam.get(key) or []):
            if isinstance(x, int):
                rel_ids.add(x)
    poss_ids = set(rel_ids) | {int(pid)}
    for a in (articles or []):
        sub = _article_subject(facts, cache, a["key"])
        if isinstance(sub, int):
            poss_ids.add(sub)
        for s in (a.get("sections") or []):
            for m in (s.get("members") or []):
                if isinstance(m, int):
                    poss_ids.add(m)
    kin_chains = {}
    for p in sorted(poss_ids):
        for cc in sorted(rel_ids):
            if p == cc:
                continue
            ch = _kin_chain_for(fi, cc, p)
            if ch:
                kin_chains[f"{p}:{cc}"] = ch
    # Slim fallback character subset (in case the live cache is absent or lacks era names)
    keep_ids = set(poss_ids) | set(rel_ids)
    # One-hop expansion so F.kin_word over the fallback subset still resolves siblings/parents/kids
    for cid in list(keep_ids):
        cf = (chars.get(str(cid)) or {}).get("family") or {}
        for key in ("father", "mother", "child", "siblings", "primary_spouse", "spouse"):
            for x in (cf.get(key) or []):
                if isinstance(x, int):
                    keep_ids.add(x)
    slim_chars = {}
    for cid in sorted(keep_ids):
        rec = chars.get(str(cid))
        if not isinstance(rec, dict):
            continue
        slim_chars[str(cid)] = {
            k: rec.get(k)
            for k in ("id", "name_zh", "name_full", "birth", "female", "family", "death")
            if k in rec
        }
    return kin_chains, slim_chars


def _emit_build_diagnostics(cfg):
    """Flush localization / trait-name / sanitize diagnostics right after F.build_facts."""
    try:
        n = F.L.write_miss_report(cfg)
        if n:
            llm.log(f"本地化未命中键 {n} 个已记入 logs/loc_miss.log")
    except Exception:
        pass
    try:
        miss = F.trait_name_miss_report()
        if miss:
            _p = os.path.join(cfg.get("log_dir") or "logs", "loc_miss.log")
            os.makedirs(os.path.dirname(_p), exist_ok=True)
            with open(_p, "a", encoding="utf-8") as _fp:
                _fp.write(f"# 特质显示名未解析 {len(miss)} 个 "
                          f"(计 {sum(miss.values())} 次)\n")
                for _k, _n in sorted(miss.items(), key=lambda kv: (-kv[1], kv[0])):
                    _fp.write(f"{_n}\t{_k}\n")
            llm.log(f"特质显示名未解析 {len(miss)} 个已记入 logs/loc_miss.log")
    except Exception:
        pass
    st = F.sanitize_stats()
    if st.get("lines"):
        llm.log(f"干净事实兜底共丢弃 {st['lines']} 行 (含裸键), 样例: "
                f"{st.get('samples', [])[:3]}")


def _build_bio_header(facts, cache, decade=None):
    """Build the machine-readable HTML comment header consumed by htmlview."""
    pp = (facts or {}).get("protagonist") or {}
    person = pp.get("name") or (facts or {}).get("player_name") or ""
    birth_raw = pp.get("birth_raw")
    birth = f"{birth_raw}年" if birth_raw else (pp.get("birth") or "")
    reign = reign_start(cache)
    if decade:
        piece = f"第{decade}个十年传记"
    elif (facts or {}).get("player_death") or (facts or {}).get("reign_end"):
        piece = "终传"                    # abdication save keeps the same piece name
    else:
        piece = "传记"
    ending = ""
    if piece == "终传":
        if (facts or {}).get("player_death"):
            ending = "卒"
        else:
            ending = ((facts or {}).get("reign_end") or {}).get("word_zh") or "让位"
    return (f"<!-- 人物: {person} | 人物ID: {(facts or {}).get('player_id')}"
            + (f" | 战役ID: {cache.get('playthrough_id')}"
               if (cache or {}).get("playthrough_id") else "")
            + (f" | 出生: {birth}" if birth else "")
            + (f" | 执政: {reign}" if reign else "")
            + f" | 篇目: {piece}"
            + (f" | 终局: {ending}" if ending else "")
            + (f" | 十年: {decade}" if decade else "")
            + " -->\n\n")


def freeze_bio_packet(cache, melt, cfg, out_path=None, decade=None, as_of=None,
                      nickname_override=None, campaign=None, meta=None,
                      era_name_overrides=None):
    """Stage 1 (Plan B): build facts, articles and every melt-dependent prompt/postprocess table
    right at trigger time, returning `(packet, facts, articles)`.

    `packet` is 100% JSON-serializable and needs no melt file to render the final biography.
    """
    names_path = _names_path(cfg, cache)
    facts = F.build_facts(cache, melt, names_path, as_of=as_of, decade=decade,
                          nickname_override=nickname_override, campaign=campaign)
    articles = build_articles(facts, cache, cfg)
    intro_messages = build_intro_messages(facts, cfg, articles)
    lead_specs = {a["key"]: _lead_prompt_spec(a, facts, cache, cfg) for a in articles}
    section_specs = {}
    for a in articles:
        for s in a["sections"][1:]:
            section_specs[f"{a['key']}::{s['key']}"] = _section_prompt_spec(
                a, s, facts, cache, cfg)
    kin_chains, slim_chars = _collect_frozen_kin_chains(facts, cache, articles)
    death = facts.get("player_death")
    re_end = facts.get("reign_end")
    appendix_text = _appendix_text(facts) if (death or re_end) else ""
    header = _build_bio_header(facts, cache, decade=decade)
    _emit_build_diagnostics(cfg)

    pp = facts.get("protagonist") or {}
    post_facts = {
        "player_id": facts.get("player_id"),
        "player_name": facts.get("player_name"),
        "protagonist": pp,
        "characters": facts.get("characters") or {},
        "killed": facts.get("killed") or [],
        "player_death": death,
        "reign_end": re_end,
        "as_of": facts.get("as_of"),
        "last_date": facts.get("last_date"),
        "bio_style": facts.get("bio_style"),
        "genealogy_tree": facts.get("genealogy_tree") or {},
    }
    articles_slim = [
        {
            "key": a["key"],
            "title": a["title"],
            "subject": a.get("subject"),
            "focus": a.get("focus"),
            "theme": a.get("theme"),
            "sections": [
                {k: s[k] for k in ("key", "title", "members") if k in s}
                for s in (a.get("sections") or [])
            ],
        }
        for a in articles
    ]
    packet = {
        "schema": BIO_PACKET_SCHEMA,
        "frozen_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "meta": dict(meta or {}),
        "player_id": cache.get("player_id"),
        "playthrough_id": cache.get("playthrough_id"),
        "output_folder": cache.get("output_folder"),
        "decade": decade,
        "as_of": as_of,
        "out_path": out_path,
        "protagonist_name": pp.get("name") or "",
        "house_text": _house_text(facts),
        "assemble_span": _assemble_span(facts),
        "appendix_text": appendix_text,
        "header": header,
        "intro_messages": intro_messages,
        "lead_specs": lead_specs,
        "section_specs": section_specs,
        "articles": articles_slim,
        "postprocess_facts": post_facts,
        "kin_chains": kin_chains,
        "era_name_overrides": dict(era_name_overrides or {}),
        "fallback_cache": {
            "player_id": cache.get("player_id"),
            "playthrough_id": cache.get("playthrough_id"),
            "sources": list(cache.get("sources") or []),
            "played_legacy": list(cache.get("played_legacy") or []),
            "characters": slim_chars,
        },
    }
    return packet, facts, articles


def save_bio_packet(packet, path):
    """Atomically write a frozen bio packet JSON file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    cl.json_dump_file(packet, tmp)
    os.replace(tmp, path)
    return path


def load_bio_packet(path):
    """Load a frozen bio packet JSON file."""
    return cl.json_load_file(path)


def _apply_era_name_overrides(cache, overrides):
    """Return a shallow cache copy whose affected characters carry the frozen era names."""
    if not overrides or not isinstance(cache, dict):
        return cache
    chars = cache.get("characters") or {}
    out_chars = dict(chars)
    changed = False
    for cid_s, ov in overrides.items():
        if not isinstance(ov, dict):
            continue
        base = out_chars.get(str(cid_s))
        if isinstance(base, dict):
            rec = dict(base)
            rec.update(ov)
            out_chars[str(cid_s)] = rec
            changed = True
    if not changed:
        return cache
    view = dict(cache)
    view["characters"] = out_chars
    return view


def render_bio_packet(packet, cache, cfg, out_path=None, _live_facts=None):
    """Stage 2 (Plan B): generate biography prose purely from a frozen packet (zero melt reads).

    Returns `(md_text, facts_dict, articles)`. When called inline by `generate_biography`,
    `_live_facts` passes the bound Facts dict so the return value stays identical to before.
    """
    if cache is None or not (cache.get("characters") or {}):
        render_cache = packet.get("fallback_cache") or {"characters": {}}
    else:
        render_cache = _apply_era_name_overrides(cache, packet.get("era_name_overrides"))

    if _live_facts is not None:
        facts = _live_facts
    else:
        facts = dict(packet.get("postprocess_facts") or {})
        facts["_facts"] = _FrozenFactsStub(packet.get("kin_chains") or {}, render_cache)

    articles = packet.get("articles") or []
    lead_specs = packet.get("lead_specs") or {}
    section_specs = packet.get("section_specs") or {}

    intro_cfg = dict(cfg)
    intro_cfg["max_tokens"] = min(cfg.get("max_tokens", 12800), 4000)
    intro = llm.call_deepseek(packet["intro_messages"], intro_cfg).strip()
    intro = llm.clean_number_spaces(intro)
    intro = llm.normalize_zh_punct(intro)
    # the intro is injected verbatim into every article lead, so kin-word slips are corrected first
    intro = _fix_kin_roles(intro, facts, render_cache, subject_ids=[facts.get("player_id")])
    intro = _fix_person_names(intro, facts, render_cache)

    sec_cfg = dict(cfg)
    sec_cfg["max_tokens"] = min(cfg.get("max_tokens", 12800), 8000)

    def _draft_section(msg, sec_title, article_title, subject_ids=None):
        """Draft one section body, then check it with _tail_issue: a dangling bracket or
        unclosed emphasis means upstream truncation, so regenerate once, else trim the tail."""
        def _one(text):
            body = _fix_kin_roles(
                _normalize_section(text, sec_title, article_title), facts, render_cache,
                subject_ids=subject_ids)
            body = _fix_person_names(body, facts, render_cache)
            return body, _tail_issue(body)

        body, issue = _one(llm.call_deepseek(msg, sec_cfg).strip())
        if not issue:
            return body
        llm.log(f"板块《{sec_title}》末尾不完整 ({issue}) — 重生成一次")
        body2, issue2 = _one(llm.call_deepseek(msg, sec_cfg).strip())
        if not issue2:
            return body2
        llm.log(f"板块《{sec_title}》重生成后仍不完整 ({issue2}) — 裁尾部残迹, 该板块请复核")
        b1, _ = _trim_dangling_tail(body)
        b2, _ = _trim_dangling_tail(body2)
        return b2 if len(b2) >= len(b1) else b1

    def _gen_lead(article):
        try:
            spec = lead_specs[article["key"]]
            msg = _render_lead_messages(spec, intro)
            body = _draft_section(msg, spec["sec_title"], spec["title"],
                                  subject_ids=spec.get("subject_ids"))
            body = re.sub(r"(?<!\n)\n(?!\n)", "\n\n", body)
            return article["key"], body
        except Exception as e:
            llm.log(f"首段《{article['title']}》生成失败: {e}")
            return (article["key"],
                    f"### {article['sections'][0]['title']}\n\n(本板块生成失败)")

    leads = {}
    if articles:
        with ThreadPoolExecutor(max_workers=len(articles)) as ex:
            futures = [ex.submit(_gen_lead, a) for a in articles]
            for fut in futures:
                k, body = fut.result()
                leads[k] = body

    def _gen_section(article, section):
        try:
            spec = section_specs[f"{article['key']}::{section['key']}"]
            msg = _render_section_messages(spec, leads[article["key"]])
            body = _draft_section(msg, spec["sec_title"], spec["title"],
                                  subject_ids=spec.get("subject_ids"))
            return article["key"], section["key"], body
        except Exception as e:
            llm.log(f"板块《{section['title']}》生成失败: {e}")
            return (article["key"], section["key"],
                    f"### {section['title']}\n\n(本板块生成失败)")

    sections = {}
    jobs = [(a, s) for a in articles for s in a["sections"][1:]]
    if jobs:
        with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
            futures = [ex.submit(_gen_section, a, s) for a, s in jobs]
            for fut in futures:
                ak, sk, body = fut.result()
                sections[(ak, sk)] = body

    md = _assemble_from_parts(
        packet.get("protagonist_name") or "",
        packet.get("house_text") or "",
        packet.get("assemble_span") or "",
        packet.get("appendix_text") or "",
        intro, leads, sections, articles,
    )
    # post-process fallback (idempotent): drop the protagonist's own roster line from the assassins article
    md, _n_dropped = _drop_subject_roster_lines(md, facts, articles)
    # final punctuation pass over the body only; the machine-readable header keeps its half-width colons
    md = llm.normalize_zh_punct(md)
    # squeeze adjacent duplicate words again over assembly seams; whitelist in _dedup_adjacent_words
    md = _dedup_adjacent_words(md)

    target_out = out_path if out_path is not None else packet.get("out_path")
    header = packet.get("header") or ""
    if target_out:
        os.makedirs(os.path.dirname(target_out), exist_ok=True)
        with open(target_out, "w", encoding="utf-8") as fp:
            fp.write(header + md.rstrip() + "\n")
        llm.log(f"传记已生成: {target_out}")
        _write_genealogy_tree(facts, target_out)
    return md, facts, articles


def generate_biography(cache, melt, cfg, out_path=None, decade=None, as_of=None,
                       nickname_override=None, campaign=None):
    """Generate the biography Markdown, write it to out_path, return (md_text, facts, articles).
    decade/as_of pick the data cutoff at a decade end; nickname_override {cid: nickname}; campaign {player_id: cache}."""
    packet, facts, articles = freeze_bio_packet(
        cache, melt, cfg, out_path=out_path, decade=decade, as_of=as_of,
        nickname_override=nickname_override, campaign=campaign)
    md, _f, _a = render_bio_packet(packet, cache, cfg, out_path=out_path, _live_facts=facts)
    return md, facts, articles


def _write_genealogy_tree(facts, out_path):
    """Sidecar family tree for the reading page: output/<家族>/data/genealogy.json.

    `htmlview` has no facts access, so the tree data (Su-Xun style beads, the transmission edges)
    ships beside the article. A rebuild of an earlier 终传 must not cut the tree back, so the file
    is only replaced by a tree that reaches at least as far (v113)."""
    tree = facts.get("genealogy_tree") or {}
    if not tree.get("nodes"):
        return
    path = os.path.join(os.path.dirname(out_path), "data", "genealogy.json")
    try:
        if os.path.exists(path):
            old = json.load(open(path, encoding="utf-8"))
            if len(old.get("chain") or []) > len(tree.get("chain") or []):
                return
    except Exception:
        pass
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(tree, fp, ensure_ascii=False)
        llm.log(f"家谱数据已生成: {path}")
    except Exception as e:
        llm.log(f"家谱数据写入失败: {e}")
