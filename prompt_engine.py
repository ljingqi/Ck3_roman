# -*- coding: utf-8 -*-
"""Data-driven conditional prompt engine for biography and epilogue generation.

Extracts deterministic context signals from already-assembled section fact blocks
and composes tailored, positive editorial briefs (genre voice, narrative focus,
polity vocabulary and elastic length guidance) across all 18 writing units.
"""
import re

import llm
import style

_BUREAUCRATIC_GOVS = frozenset({
    "celestial_government",
    "administrative_government",
    "meritocratic_government",
    "steppe_admin_government",
})
_NOMAD_GOVS = frozenset({"nomad_government", "herder_government"})
_TRIBAL_GOVS = frozenset({"tribal_government", "wanua_government", "mandala_government"})

_MURDER_REASONS = frozenset({
    "death_murder", "death_murder_known", "death_assassination",
    "death_poison", "death_snake", "death_plotting", "death_court_intrigue",
    "death_mysterious",
})
_BATTLE_REASONS = frozenset({"death_battle", "death_duel", "death_wounds"})
_EXEC_REASONS = frozenset({
    "death_execution", "death_dungeon", "death_imprisonment", "death_punishment",
})

_CHILD_AGE_RE = re.compile(r"享年\s*([0-9]|1[0-5])\s*岁")
_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)%")


def _join_cn(items, sep="、", last_sep=None):
    """Join non-empty Chinese phrases smoothly without duplicate entries."""
    clean = []
    for x in items or ():
        s = (x or "").strip()
        if s and s not in clean:
            clean.append(s)
    if not clean:
        return ""
    if len(clean) == 1:
        return clean[0]
    if last_sep and len(clean) >= 2:
        return sep.join(clean[:-1]) + last_sep + clean[-1]
    return sep.join(clean)


def _any_in(text, *needles):
    """True when any needle occurs inside text."""
    if not text:
        return False
    return any(n in text for n in needles)


def gov_archetype(facts):
    """Classify the protagonist's polity into one of the seven style archetypes."""
    p = (facts or {}).get("protagonist") or {}
    gk = str(p.get("government_key") or "").strip()
    if gk in _BUREAUCRATIC_GOVS:
        return "bureaucratic"
    if p.get("merchant_company") and p.get("landless"):
        return "merchant_camp"
    if p.get("landless") or gk == "landless_adventurer_government":
        return "adventurer"
    if gk == "republic_government":
        return "republic"
    if gk in _NOMAD_GOVS:
        return "nomad"
    if gk in _TRIBAL_GOVS:
        return "tribal"
    return "feudal"


def scope_mode(facts):
    """Return 'decade', 'final_reign_end' or 'final_death' for this biography."""
    if (facts or {}).get("decade"):
        return "decade"
    if (facts or {}).get("reign_end"):
        return "final_reign_end"
    if (facts or {}).get("player_death"):
        return "final_death"
    return "decade"


def ending_tone(facts):
    """Classify the protagonist's closing fate for tonal framing."""
    mode = scope_mode(facts)
    if mode == "decade":
        return "ongoing"
    if mode == "final_reign_end":
        return "retired"
    pd = (facts or {}).get("player_death") or {}
    rz = str(pd.get("reason_zh") or "")
    rk = str(pd.get("reason") or "")
    if "暴民" in rz:
        return "mob"
    if rk in _MURDER_REASONS or _any_in(rz, "谋杀", "下毒", "毒杀", "刺杀", "暗害", "密谋"):
        return "murdered"
    if rk in _BATTLE_REASONS or _any_in(rz, "战死", "战斗中被杀", "决斗", "伤重"):
        return "battle"
    if rk in _EXEC_REASONS or _any_in(rz, "处决", "斩首", "烧死", "囚毙", "狱中", "刑罚"):
        return "executed"
    return "natural"


def density_tier(facts_txt, blocks=None, is_lead=False):
    """Estimate material richness from the rendered section blocks -> (tier, guide)."""
    txt = (facts_txt or "").strip()
    lines = [
        ln.strip() for ln in txt.splitlines()
        if ln.strip() and not (ln.strip().startswith("【") and ln.strip().endswith("】"))
    ]
    n_chars = sum(len(ln) for ln in lines)
    n_lines = len(lines)
    if n_chars < 500 or n_lines <= 4:
        tier = "lean"
    elif n_chars > 2600 or n_lines >= 42:
        tier = "rich"
    else:
        tier = "standard"
    slot = "lead" if is_lead else "mid"
    return tier, style.LENGTH_GUIDES[tier][slot]


def genre_for_board(key, signals=None):
    """Map an article key and its signals to one of the five genre voices."""
    sig = signals or {}
    if key in ("secrets", "assassins"):
        return "secret_history"
    if key in ("chaoju", "qunying"):
        return "annals"
    if key in ("jiashi", "qizu", "feuds"):
        return "domestic"
    if key == "youxia":
        return "treatise" if sig.get("is_merchant_company") else "chronicle_person"
    if key in ("lvzhi", "shanglu", "shihuo", "artifacts", "liyi"):
        return "treatise"
    return "chronicle_person"


_NARRATIVE_BOARDS = frozenset({
    "benji", "friend", "enemy", "jiashi", "qizu", "feuds", "assassins", "secrets",
})
_TEXTURE_LEAD_BOARDS = frozenset({"benji", "jiashi", "shihuo", "shanglu", "youxia"})
_MED_REGION_CUES = (
    "马格里布", "北非", "阿尔及尔", "塔赫尔特", "卡利亚里", "突尼斯", "的黎波里",
    "埃及", "亚历山大", "意大利", "威尼斯", "热那亚", "比萨", "阿马尔菲", "西西里",
    "撒丁", "希腊", "地中海", "伊斯兰", "艾巴德", "逊尼", "什叶", "阿拉伯", "柏柏尔",
    "安达卢斯", "科尔多瓦", "叙利亚", "黎凡特",
)
_YEAR_RE = re.compile(r"(\d{3,4})\s*年")


def register_for_board(key, signals=None):
    """Map an article key to one of two system registers ('narrative' or 'treatise_annals')."""
    sig = signals or {}
    if key == "youxia":
        return "treatise_annals" if sig.get("is_merchant_company") else "narrative"
    if key in _NARRATIVE_BOARDS:
        return "narrative"
    return "treatise_annals"


def compose_system_prompt(bio_style, key, signals=None):
    """Compose the register-aware system prompt (only two stable prefixes per biography)."""
    reg = register_for_board(key, signals)
    return style.PROMPTS["system_head"].format(
        rule_block=style.rule_block(bio_style, register=reg))


def world_texture_hint(facts, key, sec_key):
    """Return a single physical/spatial texture sentence for 5 opening boards, else ''."""
    if sec_key != "lead" or key not in _TEXTURE_LEAD_BOARDS:
        return ""
    gov = gov_archetype(facts)
    if gov == "republic":
        p = (facts or {}).get("protagonist") or {}
        realm = (facts or {}).get("realm") or {}
        probe = " ".join(str(x or "") for x in (
            p.get("culture"), p.get("faith"), p.get("birth_place"),
            p.get("capital"), realm.get("name"), realm.get("capital"),
            (facts or {}).get("food_goods", {}).get("总览") if isinstance((facts or {}).get("food_goods"), dict) else "",
        ))
        tkey = "republic_med" if _any_in(probe, *_MED_REGION_CUES) else "republic_default"
    else:
        tkey = gov
    return style.WORLD_TEXTURES.get(tkey) or ""


def extract_character_tensions(facts, blocks, key, sec_key, signals=None):
    """Deterministically extract up to 2 high-contrast human tension cues from existing facts."""
    facts = facts or {}
    blocks = blocks or {}
    sig = signals or {}
    p = facts.get("protagonist") or {}
    all_text = "\n".join(v for v in blocks.values() if v)
    traits_txt = " ".join(str(x or "") for x in (
        p.get("traits"), p.get("trait_history"), p.get("name"), p.get("nickname"),
    ))
    killed_txt = " ".join(
        str(k.get("text") or k.get("line") or k.get("relation") or k.get("reason") or "")
        for k in (facts.get("killed") or []) if isinstance(k, dict)
    )
    sec_obj = facts.get("secrets") or {}
    sec_held = " ".join(str(x) for x in (sec_obj.get("held") or [])) if isinstance(sec_obj, dict) else ""

    picked = []

    def add(tkey):
        phrase = style.TENSION_PHRASES.get(tkey)
        if phrase and phrase not in picked:
            picked.append(phrase)

    # 1. Reputation vs secret deeds
    if key in ("benji", "secrets", "assassins"):
        has_virtue = _any_in(traits_txt, "公正", "诚实", "虔诚", "谦卑", "忠贞", "义人", "仁慈")
        has_dark = _any_in(traits_txt + " " + sec_held + " " + all_text,
                           "通奸", "谋杀", "私生", "烧死", "折磨", "残暴", "酷刑", "处决", "强暴")
        if has_virtue and has_dark:
            add("reputation_vs_deed")

    # 2. Physical frailty vs restless vigor
    if key in ("benji", "youxia"):
        has_frail = _any_in(traits_txt + " " + all_text,
                            "骨质脆弱", "病弱", "残疾", "体弱", "瞎", "独臂", "独腿", "年迈", "痛风")
        has_vigor = _any_in(traits_txt + " " + all_text,
                            "猎人", "战士", "劫掠者", "亲征", "漫游者", "旅行者", "骑士", "远行")
        if has_frail and has_vigor:
            add("frailty_vs_vigor")

    # 3. Slain in-laws under the same roof (highest-drama household tension)
    if key == "jiashi":
        has_slain_inlaw = (
            _any_in(all_text, "岳父", "岳母", "妻兄", "妻弟", "亲家")
            and _any_in(all_text + " " + killed_txt, "烧死", "处决", "谋杀", "斩首", "被杀")
        ) or (
            _any_in(killed_txt, "岳父", "岳母", "妻兄", "妻弟", "亲家", "妻族")
            and sig.get("n_mates", 0) >= 1
        )
        if has_slain_inlaw:
            add("slain_inlaws_under_roof")

    # 4. Language barrier in intimate relationships
    if key in ("jiashi", "friend", "enemy") and "无共通语" in all_text:
        add("lang_barrier_intimacy")

    # 5. Repeated feud-and-reconcile cycle
    if key in ("jiashi", "enemy", "feuds"):
        feud_hits = sum(all_text.count(w) for w in ("结仇", "结怨", "反目"))
        rec_hits = sum(all_text.count(w) for w in ("化解仇怨", "重归于好", "和好"))
        if feud_hits >= 1 and rec_hits >= 1:
            add("feud_reconcile_cycle")

    # 6. Large household spotlighting (replaces trait-resume roll call)
    if key == "jiashi":
        n_kids = sig.get("n_kids", 0)
        n_mates = sig.get("n_mates", 0)
        if n_kids >= 5 or n_mates >= 3 or (n_kids + n_mates) >= 6:
            add("large_household_spotlight")

    # 7. Young or elderly accession on benji.lead
    if key == "benji" and sec_key == "lead":
        bm = _YEAR_RE.search(str(p.get("birth") or ""))
        succ_lines = " ".join(str(x) for x in (p.get("succession") or []))
        sm = _YEAR_RE.search(succ_lines)
        if bm and sm:
            age = int(sm.group(1)) - int(bm.group(1))
            if 0 <= age <= 15:
                add("young_accession")
            elif age >= 55:
                add("elderly_accession")

    return picked[:2]


def _slice_modules(facts, key, sec_key, exclude_murder=True):
    """Collect the set of timeline module names actually present in this section."""
    mods = set()
    try:
        import facts as F
        evs = F.slice_events((facts or {}).get("timeline") or [], key, sec_key,
                             exclude=exclude_murder)
        for e in evs:
            m = e.get("module")
            if m:
                mods.add(m)
    except Exception:
        pass
    return mods


def _extract_liyi_signals(facts, blocks):
    """Extract fine-grained rite, tenet, holy-order and church signals."""
    prof = [str(x) for x in ((facts or {}).get("rite_profile") or [])]

    def _has_prof(prefix):
        return any(x.startswith(prefix) for x in prof)

    cc = [str(x) for x in ((facts or {}).get("church_chronicle") or [])]
    cc_rite = (facts or {}).get("church_chronicle_kind") == "rite"

    def _cc_hit(*needles):
        return any(n in x for x in cc for n in needles)

    return {
        "has_saints": bool((blocks or {}).get("封圣") or (facts or {}).get("saints")),
        "prof_origin": _has_prof("源自"),
        "prof_head": _has_prof("礼仪领袖"),
        "prof_core": _has_prof("核心教义"),
        "prof_fervor": _has_prof("宗教热情"),
        "prof_sat": _has_prof("灵性满足"),
        "prof_personal": _has_prof("个人教义"),
        "has_rite_history": bool((facts or {}).get("rite_history")),
        "has_personal_tenets": bool((facts or {}).get("personal_tenets")),
        "has_rite_tenet_changes": bool((facts or {}).get("rite_tenet_changes")),
        "has_holy_orders": bool((facts or {}).get("holy_orders")),
        "cc_rite": cc_rite,
        "cc_has_data": bool(cc),
        "cc_situation": any(x.startswith("教会局面") for x in cc),
        "cc_council": _cc_hit("举行大公会议"),
        "cc_bull": _cc_hit("颁布教宗诏书"),
        "cc_schism": _cc_hit("教会大分裂", "对立教宗"),
        "cc_heresy": _cc_hit("异端爆发", "异端礼仪", "异端复兴", "新礼仪", "分歧礼仪"),
        "cc_ruling": _cc_hit("将原先", "将「", "列为", "改为"),
        "cc_tenet_shift": _cc_hit("改本礼信条", "主流礼仪信条", "本礼信条更改"),
        "cc_core_shift": _cc_hit("改本礼核心教义", "增定核心教义", "核心教义去", "主流礼仪核心教义"),
        "cc_ecumenical_loss": _cc_hit("大公教会地位"),
    }


def extract_signals(facts, cache, key, section, blocks, facts_txt="", subject_cid=None):
    """Extract typed, deterministic prompt signals from facts and final section blocks."""
    facts = facts or {}
    blocks = blocks or {}
    section = section or {}
    sec_key = section.get("key") or "lead"
    is_lead = sec_key == "lead"
    p = facts.get("protagonist") or {}
    gov = gov_archetype(facts)
    all_text = "\n".join(v for v in blocks.values() if v)
    tier, length_guide = density_tier(facts_txt or all_text, blocks=blocks, is_lead=is_lead)
    has_assassins = len(facts.get("killed") or []) >= 1

    sig = {
        "key": key,
        "sec_key": sec_key,
        "is_lead": is_lead,
        "gov": gov,
        "gov_words": style.GOV_ARCHETYPES[gov],
        "scope": scope_mode(facts),
        "ending": ending_tone(facts),
        "custom_start": bool(p.get("custom_start")),
        "has_motto": bool(facts.get("house_motto") or p.get("motto")),
        "tier": tier,
        "length_guide": length_guide,
        "block_keys": set(blocks.keys()),
        "protagonist_name": p.get("name") or "传主",
    }

    if key == "benji":
        mods = _slice_modules(facts, "benji", sec_key, exclude_murder=has_assassins)
        sig.update({
            "mods": mods,
            "has_parents": bool(p.get("father") or p.get("mother")),
            "has_succession": bool(p.get("succession") or facts.get("succession")),
            "has_house_founding": "家格宗支" in mods or _any_in(all_text, "别立", "另立", "改称"),
            "has_education": "教化求学" in mods or _any_in(all_text, "求学", "教育", "结业"),
            "has_exam": "科考功名" in mods or _any_in(all_text, "乡试", "会试", "殿试", "科举"),
            "has_faith_change": "信仰皈依" in mods or _any_in(all_text, "改宗", "改奉", "改信"),
            "has_early_loss": "丧亲之恸" in mods,
            "has_rise": "起家发迹" in mods or _any_in(all_text, "即位", "受封", "受任", "继位", "夺取", "篡夺"),
            "has_fall": "失位让土" in mods or _any_in(all_text, "失位", "卸任", "去职", "让出", "褫夺"),
            "has_war": bool(facts.get("protagonist_war")) or bool(
                mods & {"开战兴兵", "战和胜负", "战死负伤"}),
            "has_prison": bool(facts.get("protagonist_imprisoned")) or bool(
                mods & {"囚禁入狱", "获释出狱"}),
            "has_cruelty": bool(mods & {"刑虐残暴", "受辱含冤"}),
            "has_coronation": bool(mods & {"拥戴加冕", "加冕索求", "加冕对抗"}),
            "has_feud": bool(mods & {"结仇结怨", "死敌之仇", "化仇解怨"}),
            "has_exile": "流放逐出" in mods,
            "has_birth": "添丁进口" in mods,
            "has_child_loss": "夭折" in mods,
            "has_murder_link": "说明" in blocks and "谋杀" in (blocks.get("说明") or ""),
        })

    elif key in ("friend", "enemy"):
        sp = (facts.get("characters") or {}).get(str(subject_cid)) or {} if subject_cid is not None else {}
        reason_blk = blocks.get("结友缘由") or blocks.get("结仇缘由") or ""
        sig.update({
            "subject_name": sp.get("name") or "",
            "has_reason": bool(reason_blk),
            "is_fallback": key == "friend" and ("说明" in blocks),
            "has_lang_barrier": "无共通语" in all_text,
            "is_nemesis": "死敌" in reason_blk or "死敌" in all_text,
            "is_kin": _any_in(all_text, "兄", "弟", "姐", "妹", "叔", "伯", "姑", "舅", "姨",
                              "堂", "表", "侄", "甥", "父", "母", "子", "女"),
            "is_spouse": _any_in(reason_blk, "妻", "夫", "妾", "婚姻"),
            "has_office": _any_in(all_text, "受封", "受任", "继位", "执政", "历任", "即位", "篡夺"),
            "has_war": _any_in(all_text, "开战", "兴兵", "战胜", "战败", "俘获", "出战"),
            "has_prison": _any_in(all_text, "囚禁", "被囚", "拘押", "获释", "越狱"),
            "has_marriage": _any_in(all_text, "成婚", "婚", "离异", "丧偶"),
            "has_affair": _any_in(all_text, "相恋", "私通", "灵魂伴侣", "情事"),
            "has_forced_sex": "强迫之事" in blocks,
            "has_feud": _any_in(all_text, "结仇", "结怨", "死敌"),
            "has_reconcile": "化解仇怨" in all_text,
            "has_breakup": _any_in(all_text, "断绝交谊", "绝交", "分手"),
            "has_murder": _any_in(all_text, "谋杀", "处决", "下毒"),
            "is_dead": bool((sp.get("death") or "").strip()) or _any_in(all_text, "死于", "去世", "而亡", "被杀"),
        })

    elif key == "jiashi":
        variant = facts.get("_jiashi_variant") or "spouse_plain"
        grp = section.get("group") or {}
        kind = grp.get("kind") or ("child" if sec_key.startswith("kid") else "spouse")
        mates = list(grp.get("mates") or [])
        kids = list(grp.get("children") or [])
        names = [str(x) for x in (grp.get("names") or []) if x]
        n_mates = min(len(mates), len(names))
        mate_names = list(dict.fromkeys(names[:n_mates]))
        kid_names = list(dict.fromkeys(names[n_mates:]))
        spouse_lines = [ln for ln in all_text.splitlines() if _any_in(ln, "妻室", "前妻", "正妻", "侧室", "成婚")]
        sig.update({
            "variant": variant,
            "group_kind": kind,
            "group_label": grp.get("label") or "",
            "group_idx": section.get("group_idx", 0),
            "group_total": section.get("group_total", 1),
            "mate_names": mate_names,
            "kid_names": kid_names,
            "all_names": list(dict.fromkeys(names)),
            "n_mates": len(mates),
            "n_kids": len(kids),
            "has_saints": "封圣" in blocks,
            "has_lang_barrier": "无共通语" in all_text,
            "has_divorce": _any_in(all_text, "离异", "休弃", "前妻", "前夫"),
            "has_widowhood": _any_in(all_text, "丧偶", "前妻") or (
                is_lead and _any_in("\n".join(spouse_lines), "死于", "去世", "而亡")),
            "has_remarry": len(mates) >= 2 or (is_lead and all_text.count("成婚") >= 2),
            "has_notable_inlaws": bool(facts.get("imperial_spouses")) or _any_in(
                all_text, "皇帝", "国王", "苏丹", "亲王", "公爵", "执政官", "大纳伊卜", "埃米尔", "贵人"),
            "has_consort_affairs": "妻室情事脉络" in blocks,
            "has_forced_concubine": "强纳为妾" in blocks,
            "has_concubine_divorce": "妾室原有婚配" in blocks,
            "has_cuckoo": variant == "spouse" or "实父" in all_text,
            "has_child_loss": _any_in(all_text, "夭折", "难产", "流产", "体弱而亡"),
            "has_domestic_feud": _any_in(all_text, "结仇", "结怨", "死敌"),
            "has_office": _any_in(all_text, "受封", "受任", "继位", "历任", "伯爵", "公爵", "国王", "总管", "纳伊卜"),
            "has_seat_chain": _any_in(all_text, "前任", "承位", "接连死", "死在任上", "原主"),
            "has_marriage": _any_in(all_text, "成婚", "妻室", "夫婿", "正妻", "侧室"),
            "has_grandkids": _any_in(all_text, "添子", "添女", "得长子", "得长女", "儿子：", "女儿："),
        })

    elif key == "chaoju":
        dc = ((facts.get("realm") or {}).get("dynasty_chronicle") or {})
        periods = section.get("periods") or []
        names = [p0.get("name") or "" for p0 in periods if p0.get("name")]
        spans = []
        for p0 in periods:
            s_yr = str(p0.get("start") or "").split(".", 1)[0]
            e_yr = str(p0.get("end") or "").split(".", 1)[0] if p0.get("end") else ""
            if s_yr:
                spans.append(
                    f"{p0.get('name') or ''}（{llm.fmt_raw_year(s_yr)}至"
                    f"{llm.fmt_raw_year(e_yr) if e_yr else '今'}）"
                )
        rows_txt = blocks.get("王朝历代·纪事") or blocks.get("王朝历代") or ""
        n_rulers = len([ln for ln in rows_txt.splitlines() if "｜" in ln])
        sig.update({
            "is_family": bool(dc.get("family")),
            "has_wars": "本朝战事" in blocks,
            "has_interregnum": "空位" in all_text,
            "has_tenure": ("本朝治所与任期" in blocks) or ("主角本朝任期" in all_text),
            "has_dynasty_change": len(dc.get("periods") or []) >= 2,
            "period_names": names,
            "period_spans": spans,
            "chunk_idx": section.get("chunk_idx", 0),
            "chunk_total": section.get("chunk_total", 1),
            "is_last": bool(section.get("is_last")),
            "n_rulers": n_rulers,
        })

    elif key == "assassins":
        killed = facts.get("killed") or []
        sl = section.get("slice")
        picked = killed[sl[0]:sl[1]] if sl else killed
        n_sec = sum(1 + len(k.get("group") or []) for k in picked)
        n_all = sum(1 + len(k.get("group") or []) for k in killed)
        soul_txt = blocks.get("刀下诸魂") or all_text
        modes = []
        if _any_in(soul_txt, "烧死", "火刑", "斩首", "处决", "绞死", "剥皮", "溺毙", "磔"):
            modes.append("exec")
        if _any_in(soul_txt, "谋杀", "下毒", "毒杀", "刺杀", "暗杀", "密谋"):
            modes.append("murder")
        if _any_in(soul_txt, "狱中", "囚毙", "折磨"):
            modes.append("prison")
        if _any_in(soul_txt, "吃掉", "吞噬"):
            modes.append("devour")
        sig.update({
            "n_victims": n_sec,
            "n_total_killed": n_all,
            "has_family_purges": bool(facts.get("family_purges")),
            "kill_modes": modes,
            "has_kin_victims": _any_in(soul_txt, "岳父", "岳母", "兄", "弟", "姐", "妹", "叔", "侄",
                                       "姨", "舅", "堂", "表", "子", "女", "妻", "夫", "亲家"),
            "has_child_victims": bool(_CHILD_AGE_RE.search(soul_txt)),
        })

    elif key == "lvzhi":
        lw = facts.get("laws") or {}
        changes = lw.get("changes") or []
        sig.update({
            "has_changes": bool(changes),
            "n_changes": len(changes),
            "has_proposer": "提议下" in all_text,
            "has_regime_shift": _any_in(all_text, "国体", "选举制", "议会权威", "任期", "议会结构"),
        })

    elif key == "youxia":
        stops = facts.get("wandering") or []
        sig.update({
            "is_merchant_company": bool(p.get("merchant_company")),
            "n_stops": len(stops),
            "has_settled": not bool(p.get("landless")),
        })

    elif key == "shanglu":
        tr = facts.get("trade_routes") or {}
        items = tr.get("条陈") or []
        sig.update({
            "n_routes": len(items),
            "has_inherited": "承袭" in all_text,
            "has_delegated": _any_in(all_text, "委托", "分配"),
            "has_modifications": _any_in(all_text, "改为", "改走", "改运", "改货"),
            "has_closed": _any_in(all_text, "停运", "终止", "废止", "已停"),
        })

    elif key == "shihuo":
        fg = facts.get("food_goods") or {}
        items = fg.get("条陈") or []
        pcts = [float(m) for m in _PCT_RE.findall(all_text)]
        sig.update({
            "n_goods": len(items),
            "has_sharp_swing": any(v >= 15.0 for v in pcts),
            "is_mid_rest": "开篇已写" in all_text,
        })

    elif key == "feuds":
        feuds = facts.get("house_feuds") or []
        sig.update({
            "n_feuds": len(feuds),
            "has_war": _any_in(all_text, "开战", "兴兵", "宣战", "战胜", "战败", "攻取", "夺取"),
            "has_murder": _any_in(all_text, "谋杀", "处决", "下毒", "刺杀", "斩首", "烧死"),
            "has_prison": _any_in(all_text, "囚禁", "俘获", "拘押"),
            "has_marriage_rift": _any_in(all_text, "成婚", "离异", "私通", "通奸"),
        })

    elif key == "artifacts":
        arts = facts.get("family_artifacts") or []
        sig.update({
            "n_artifacts": len(arts),
            "has_lineage": _any_in(all_text, "流转", "夺自", "赠予", "传承", "原属", "易主", "掠夺", "承袭"),
        })

    elif key == "secrets":
        sec = facts.get("secrets") or {}
        sig.update({
            "has_own_secrets": bool(sec.get("held")),
            "all_unrevealed": "至今无人知晓" in all_text,
            "has_murder_index": "谋杀隐事" in all_text,
            "has_kinsmen": bool(sec.get("kinsmen")),
            "has_known": bool(sec.get("known")),
            "has_hooks": "牵制" in all_text,
            "has_enslaved": "没为奴隶" in all_text,
            "has_carnal": _any_in(all_text, "强暴", "人身侵害", "旧主奴"),
            "has_disease": _any_in(all_text, "染上", "传染给"),
            "has_events": "隐事纪年" in blocks,
        })

    elif key == "liyi":
        sig.update(_extract_liyi_signals(facts, blocks))

    elif key == "qizu":
        imp = facts.get("imperial_spouses") or []
        sig.update({
            "n_imperial": len(imp),
            "has_east_imperial": _any_in(all_text, "中华", "天子", "皇朝"),
            "has_events": "经历：" in all_text,
        })

    elif key == "qunying":
        mods = _slice_modules(facts, "qunying", sec_key, exclude_murder=has_assassins)
        sig.update({
            "n_luminaries": len(facts.get("luminaries") or []),
            "has_rise": bool(mods & {"起家发迹", "失位让土"}),
            "has_war": bool(mods & {"开战兴兵", "战和胜负"}),
            "has_prison": bool(mods & {"囚禁入狱", "获释出狱"}),
            "has_feud": bool(mods & {"结仇结怨", "死敌之仇"}),
            "has_coronation": bool(mods & {"拥戴加冕", "加冕索求", "加冕对抗"}),
            "has_exile": "流放逐出" in mods,
        })

    sig["tensions"] = extract_character_tensions(facts, blocks, key, sec_key, signals=sig)
    sig["world_texture"] = world_texture_hint(facts, key, sec_key)
    return sig


# ---------------------------------------------------------------------------
# Per-board natural brief composers (100% positive, zero engineering jargon)
# ---------------------------------------------------------------------------

def _ending_clause(sig):
    """Natural closing-fate cue for final biographies."""
    sc = sig.get("scope")
    if sc == "decade":
        return style.ENDING_CLAUSES["decade"]
    if sc == "final_reign_end":
        return style.ENDING_CLAUSES["final_reign_end"]
    tone = sig.get("ending")
    return style.ENDING_CLAUSES.get(tone, style.ENDING_CLAUSES["natural"])


def _compose_benji(sec_key, sig):
    gw = sig["gov_words"]
    if sec_key == "lead":
        bits = []
        if sig.get("custom_start") or not sig.get("has_parents"):
            bits.append(f"从起于何时何地、如何于{gw['stage']}立足写起")
        else:
            bits.append("从出身门第、父母血脉与早年生长之地写起")
        if sig.get("has_house_founding"):
            bits.append("带出家格与宗支的沿革")
        if sig.get("has_succession"):
            bits.append("写明承继前任与走上前台的契机")
        if sig.get("has_education") or sig.get("has_exam"):
            bits.append("写清求学磨砺与科考功名" if sig.get("has_exam") else "写清早年教化与历练")
        if sig.get("has_faith_change"):
            bits.append("点出文化与信仰的流变")
        else:
            bits.append("交代文化、信仰与性情底色")
        if sig.get("has_early_loss"):
            bits.append("穿插早年丧亲的震动")
        return "立起传主一生的基调：" + _join_cn(bits, "，") + "。"

    threads = []
    if sig.get("has_rise") or sig.get("has_fall"):
        if sig.get("has_rise") and sig.get("has_fall"):
            threads.append(gw["rise_fall"])
        elif sig.get("has_rise"):
            threads.append(gw["rise"])
        else:
            threads.append(gw["fall"])
    if sig.get("has_war"):
        threads.append("对外征伐与战和胜负")
    if sig.get("has_prison"):
        threads.append("入狱沉浮与脱身转折")
    if sig.get("has_coronation"):
        threads.append("加冕大典上的角力与风波")
    if sig.get("has_cruelty"):
        threads.append("酷烈刑虐与恩怨交锋")
    if sig.get("has_feud"):
        threads.append("朝野结怨与宿敌周旋")
    if sig.get("has_exile"):
        threads.append("流放与远徙")
    if sig.get("has_birth") and sig.get("has_child_loss"):
        threads.append("家门添丁与丧子之痛")
    elif sig.get("has_birth"):
        threads.append("家门添丁")
    elif sig.get("has_child_loss"):
        threads.append("子嗣早殇的打击")
    if not threads:
        threads.append(gw["arena"])

    lead_in = (
        f"依时间顺势铺展传主这十年的{gw['career']}"
        if sig.get("scope") == "decade"
        else f"依时间顺势铺展传主一生的{gw['career']}"
    )
    out = f"{lead_in}：重点落在{_join_cn(threads, '、')}，写出他在{gw['arena']}中的手腕与起落。"
    if sig.get("has_murder_link"):
        out += "所涉谋杀一笔带过，留待《刺客列传》详叙。"
    out += _ending_clause(sig)
    return out


def _compose_friend(sec_key, sig):
    if sec_key == "lead":
        bits = ["写传主的出身家世、性情气象"]
        if sig.get("is_fallback"):
            bits.append("交代两人同朝共事的渊源")
        elif sig.get("has_reason"):
            bits.append("写透两人结为挚友的契机与那一刻的情境")
        else:
            bits.append("交代两人同在哪个时代与地方相识交游")
        if sig.get("is_kin"):
            bits.append("点出亲缘之外平辈相交的分寸")
        if sig.get("has_lang_barrier"):
            bits.append("自然带出言语隔膜之下的往来方式")
        return _join_cn(bits, "，") + "。"

    threads = []
    if sig.get("has_office"):
        threads.append("仕途与执掌一方的起落")
    if sig.get("has_war"):
        threads.append("战阵风云")
    if sig.get("has_prison"):
        threads.append("被囚与脱身的波折")
    if sig.get("has_marriage") or sig.get("has_affair"):
        threads.append("婚恋与私情")
    if sig.get("has_forced_sex"):
        threads.append("隐秘的人身纠葛")
    if sig.get("has_feud"):
        threads.append("外间恩怨")
    if sig.get("has_breakup"):
        threads.append("交游中的疏离与聚散")
    else:
        threads.append("与主角交游中的扶危与聚散")
    tail = "直至传主离世，写出故人凋零后的冷清。" if sig.get("is_dead") else "写出两人交情至今的格局。"
    return f"以传主本人为叙事中心，顺势写出其{_join_cn(threads, '、')}，{tail}"


def _compose_enemy(sec_key, sig):
    if sec_key == "lead":
        if sig.get("is_spouse"):
            tone = "写出昔日枕边人生隙反目的微妙冷暖"
        elif sig.get("is_kin"):
            tone = "写出骨肉或亲族之间由近转疏的寒意"
        elif sig.get("is_nemesis"):
            tone = "写出势同水火的死敌气场"
        else:
            tone = "写出立场相左、针锋相对的对手面貌"
        why = "写透结怨的起因与爆发的那一刻" if sig.get("has_reason") else "交代两人结怨的来龙去脉"
        return f"先立仇家本人的身世与性情，再{why}，{tone}，落笔客观沉着。"

    threads = []
    if sig.get("has_office"):
        threads.append("权位起落")
    if sig.get("has_war"):
        threads.append("兵戎交锋")
    if sig.get("has_prison"):
        threads.append("囚禁折辱")
    if sig.get("has_marriage") or sig.get("has_affair"):
        threads.append("婚姻与情事")
    if sig.get("has_forced_sex"):
        threads.append("隐秘的侵害纠葛")
    if sig.get("has_murder"):
        threads.append("暗害与杀伐")
    if sig.get("has_feud"):
        threads.append("多方宿怨的发酵与爆发")
    if sig.get("has_reconcile"):
        threads.append("仇怨的短暂转圜或消解")
    if not threads:
        threads.append("一生行迹与结怨后的走向")
    tail = "最后落到其人结局，写出冤家路尽的冷峻。" if sig.get("is_dead") else "写出这段仇怨至今悬而未决的张力。"
    return f"以客观平实的笔法写传主一生的{_join_cn(threads, '、')}，写清结怨的时间、缘由与爆发节点，{tail}"


def _compose_jiashi(sec_key, sig):
    var = sig.get("variant")
    if sec_key == "lead":
        if var == "none":
            out = "写传主的父母同胞、亲族往来与日常家计，见出他立足人世的门庭底色。"
        elif var == "concubine":
            out = "写传主收纳妾室的始末、妾室的来历与原有婚配，以及家中亲族属下的日常往来。"
        else:
            bits = ["写传主婚配的来龙去脉"]
            arc = ["结缡"]
            if sig.get("has_divorce"):
                arc.append("离异")
            if sig.get("has_widowhood"):
                arc.append("丧偶")
            if sig.get("has_remarry"):
                arc.append("续弦或多房并行")
            bits.append("串联" + "、".join(arc) + "的节点与家室格局")
            if sig.get("has_notable_inlaws"):
                bits.append("一并展开妻族显赫的门第与姻亲分量")
            if sig.get("has_lang_barrier"):
                bits.append("自然写到夫妻言语不通之下的相处光景")
            out = _join_cn(bits, "，") + "。"
        if sig.get("has_saints"):
            out += "族中封圣的荣耀顺笔带入家风。"
        return out

    kind = sig.get("group_kind")
    idx = sig.get("group_idx", 0)
    total = sig.get("group_total", 1)
    step = f"（全篇家室纪事第{idx + 1}/{total}节）" if total > 1 else ""

    if kind == "child":
        who = _join_cn(sig.get("kid_names") or sig.get("all_names"), "、") or sig.get("group_label") or "本节诸子"
        n_kids = sig.get("n_kids", 1)
        head = f"本节专写{who}的成年行迹{step}" + ("，逐人展开" if n_kids > 1 else "") + "："
        bits = []
        if sig.get("has_office"):
            bits.append("何时受任或袭位、所领职衔与任上作为")
        if sig.get("has_seat_chain"):
            bits.append("承位前任的辗转来历与任上结局")
        if sig.get("has_marriage"):
            bits.append("婚配对象与姻亲门第")
        if sig.get("has_grandkids"):
            bits.append("所育子嗣")
        bits.append("与父母兄弟之间的亲疏往来")
        return head + _join_cn(bits, "、") + "。"

    # Spouse / household group
    label = sig.get("group_label") or ""
    is_sib_group = ("同胞" in label) or ("手足" in label)
    mate_names = sig.get("mate_names") or []
    kid_names = sig.get("kid_names") or []
    scope_bits = []
    if mate_names:
        m_txt = (_join_cn(mate_names[:4], "、") + f"等{len(mate_names)}人"
                 if len(mate_names) > 5 else _join_cn(mate_names, "、"))
        scope_bits.append("妻妾" + m_txt)
    if kid_names:
        k_txt = (_join_cn(kid_names[:4], "、") + f"等{len(kid_names)}人"
                 if len(kid_names) > 5 else _join_cn(kid_names, "、"))
        scope_bits.append("幼年子女" + k_txt)
    if is_sib_group:
        head = f"本节专写{label}诸人{step}："
    elif label:
        lab_noun = label if label.endswith("房") else f"{label}一房"
        if scope_bits:
            head = f"本节专写{lab_noun}{step}，涵盖{_join_cn(scope_bits, '与')}："
        else:
            head = f"本节专写{lab_noun}{step}："
    else:
        head = f"本节写门庭诸人{step}："

    bits = []
    if is_sib_group:
        bits.append("兄弟姊妹各自的性情、际遇、婚嫁与门庭往来")
    elif var == "none":
        bits.append("亲戚与属下的聚散往来、家业变动")
    else:
        bits.append("夫妻与妻妾的聚散离合、生养悲欢")
    if sig.get("has_consort_affairs"):
        bits.append("妻室的私情脉络与由此生出的暗裂")
    if sig.get("has_forced_concubine"):
        bits.append("强纳为妾的经过" + ("及其拆散原配的因果" if sig.get("has_concubine_divorce") else ""))
    if sig.get("has_cuckoo"):
        bits.append("血脉存疑与隐秘父子关系带来的暗流")
    if sig.get("has_child_loss"):
        bits.append("子女夭折或难产的丧痛")
    if sig.get("has_domestic_feud"):
        bits.append("门庭内部的口角与宿怨")
    if sig.get("has_lang_barrier"):
        bits.append("言语不通之下的隔膜与默契")
    out = head + _join_cn(bits, "、") + ("。" if is_sib_group else "；成年子女的独立仕途留归《诸子行迹》各节。")
    if sig.get("has_saints"):
        out += "族中封圣之事顺笔映衬门风。"
    return out


def _compose_chaoju(sec_key, sig):
    if sig.get("is_family"):
        if sec_key == "lead":
            return "总览家族先世起于何时何地、哪几位曾执掌一方，理清传主这一支由远及近的辈分脉络。"
        names = _join_cn(sig.get("period_names"), "、")
        who = f"涵盖{names}诸世，" if names else ""
        return f"由远及近叙写先世各位掌权者的继位与头衔沿革，{who}简笔疏密相间，自然接续至传主本人。"

    if sec_key == "lead":
        bits = ["总览历朝起讫与国号沿革" if sig.get("has_dynasty_change") else "总览本国历代起讫与承继脉络"]
        if sig.get("has_interregnum"):
            bits.append("点明空位期的起止与动荡")
        bits.append("交代诸主即位缘由、在位年数与卒讯")
        if sig.get("has_tenure"):
            bits.append("写清本朝治所格局与传主在其中的任期位置")
        return _join_cn(bits, "，") + "。"

    idx = sig.get("chunk_idx", 0)
    total = sig.get("chunk_total", 1)
    step = f"（第{idx + 1}/{total}节）" if total > 1 else ""
    names = _join_cn(sig.get("period_names"), "、")
    spans = _join_cn(sig.get("period_spans"), "、")
    if spans:
        head = f"本节{step}专写{spans}"
    elif names:
        head = f"本节{step}专写{names}"
    else:
        head = f"本节{step}写此时段历代"
    bits = ["依次写清诸位统治者的继位缘由、在位长短与结局，事迹较少的先君数语带过，重心落在关键易主与世运起伏"]
    if sig.get("has_wars"):
        bits.append("把本节所涉战事的兴兵、应战与胜负织入对应君主的任内")
    if sig.get("is_last"):
        bits.append("接上本朝治所格局与传主任期，沉着收束于本朝末年")
    else:
        bits.append("收束于本节末位统治者任终之时")
    return head + "：" + _join_cn(bits, "，") + "。"


def _compose_assassins(sec_key, sig):
    n_sec = sig.get("n_victims", 0)
    modes = sig.get("kill_modes") or []
    mode_desc = []
    if "exec" in modes:
        mode_desc.append("公开行刑与火刀肃清")
    if "murder" in modes:
        mode_desc.append("暗中谋害与毒杀")
    if "prison" in modes:
        mode_desc.append("缧绁囚毙")
    if "devour" in modes:
        mode_desc.append("酷烈骇人的吞噬死法")
    mode_txt = f"（涵盖{_join_cn(mode_desc, '、')}）" if mode_desc else ""

    if sec_key == "lead":
        if n_sec <= 2:
            out = f"为死于传主之手者立冷峻小传{mode_txt}：写清其身份、恩怨由来与殒命时的具体情形。"
        else:
            out = f"总写死于传主之手的{n_sec}人群像{mode_txt}：勾勒身份格局、恩怨来路与肃清节奏，以沉着冷峻之笔定调。"
        if sig.get("has_family_purges"):
            out += "将牵连整族的清洗脉络作为主线串起。"
        if sig.get("has_kin_victims"):
            out += "点出其中手刃亲眷或姻亲时的冷酷分量。"
        if sig.get("has_child_victims"):
            out += "涉及幼童殒命之处，克制落笔而见世道残酷。"
        return out

    era_map = {"mid1": "早年所诛", "mid2": "中年所诛", "mid3": "暮年所诛"}
    era = era_map.get(sec_key, "本节所涉")
    out = (
        f"按死亡先后为{era}诸人立传{mode_txt}：串联各人生前的家世亲缘、婚恋与传主的交集，"
        "再落到具体死法与殒命之日，详者展写、略者合笔，见出铁腕背后的政治账目。"
    )
    if sig.get("has_family_purges"):
        out += "同族相继罹难者前后呼应写出。"
    return out


def _compose_lvzhi(sec_key, sig):
    if sec_key == "lead":
        return (
            "按类别归拢共和国现行法度，写清议会、选举、军制、刑罚、封臣与财贸各端的权力重心，"
            "以法条骨架折射治理气象，组合法名与关键数目准确嵌入行文。"
        )
    bits = ["按时间先后叙写历次修法的来龙去脉"]
    if sig.get("has_regime_shift"):
        bits.append("突出国体、议会或选举改制背后权力收放的深层转向")
    if sig.get("has_proposer"):
        bits.append("自然带出提案人与推动者")
    bits.append("写出法度如何随城邦盛衰与治者心术步步演进")
    return _join_cn(bits, "，") + "。"


def _compose_youxia(sec_key, sig):
    if sig.get("is_merchant_company"):
        if sec_key == "lead":
            out = "写传主立号成商的缘起、早年设栈与穿梭商埠的轨迹，见出商号立足乱世的门道。"
        else:
            out = "依行纪次序叙写商团辗转各埠的时间、驻地、货殖往来与各方势力的周旋。"
        if sig.get("has_settled"):
            out += "点出由无地商号迈向实土基业的转折。"
        return out

    if sec_key == "lead":
        out = "写传主漂泊生涯的起点：起于何时何地、如何聚众成营，勾勒早年远游求存的底色。"
    else:
        out = "依行纪次序叙写一路辗转所至之地、驻营情状以及与沿途势力的交集与碰撞。"
    if sig.get("has_settled"):
        out += "写出由流亡漂泊最终落脚开基的转折。"
    return out


def _compose_shanglu(sec_key, sig):
    if sec_key == "lead":
        bits = ["总写传主辟立与经营商路的缘起、版图规模、起讫年份与主要市场"]
        if sig.get("has_inherited"):
            bits.append("点出承袭旧路与新辟线路的衔接")
        bits.append("并以领头线路带出货殖气象")
        return _join_cn(bits, "，") + "。"

    bits = ["依序叙写各条商路的开设年份、所运货物、经行市场与沿途重镇、商队管事的称职与否、货流买卖与月入盈亏"]
    if sig.get("has_inherited"):
        bits.append("交代旧路承袭的渊源")
    if sig.get("has_delegated"):
        bits.append("写明委托或分配路线的安排")
    if sig.get("has_modifications"):
        bits.append("写出中途改货或调整路线的时机与考量")
    if sig.get("has_closed"):
        bits.append("交代商路停运或易手的去向")
    else:
        bits.append("交代线路持续经营的近况")
    return _join_cn(bits, "，") + "，把商道数字织进家族财脉与世道起伏之中。"


def _compose_shihuo(sec_key, sig):
    if sec_key == "lead":
        return (
            "以本地市场之名起笔，勾勒这一时段港口或市廛的货殖总貌与交易品类，"
            "再借领头大宗货物的起讫价位与起伏，折射地方民生与治下财赋。"
        )
    bits = [
        "承接开篇已写之货，依成交轻重叙写其余常易货物的起讫年份与成交价、区间高低点与最大涨跌幅"
        if sig.get("is_mid_rest")
        else "依成交轻重叙写各宗常易货物的起讫年份与成交价、区间高低点与最大涨跌幅"
    ]
    if sig.get("has_sharp_swing"):
        bits.append("对大起大落的品类着重写出价势剧震背后的市面张力")
    bits.append("以自然凝练的断语点明各货长期走势，保持精确数目而化账目为世相")
    return _join_cn(bits, "，") + "。"


def _compose_feuds(sec_key, sig):
    causes = []
    if sig.get("has_war"):
        causes.append("兵戎宣战、战阵胜负与领地易主")
    if sig.get("has_prison"):
        causes.append("俘虏与囚禁")
    if sig.get("has_murder"):
        causes.append("暗杀与处决的血仇")
    if sig.get("has_marriage_rift"):
        causes.append("联姻与私情生出的裂痕")
    cause_txt = _join_cn(causes, "、") or "世代往来中积下的怨隙"

    if sec_key == "lead":
        scope = "这一家深仇" if sig.get("n_feuds", 0) <= 1 else f"交恶的{sig.get('n_feuds')}个家族"
        return f"总写传主一族与{scope}结怨的渊薮、当下关系档位与仇怨格局，先理清由{cause_txt}酿成的大势。"
    return f"按时间先后铺展各家恩怨的起承转合，将{cause_txt}连成完整因果链，写出怨隙如何步步牵动两族处境。"


def _compose_artifacts(sec_key, sig):
    n = sig.get("n_artifacts", 0)
    if sec_key == "lead":
        if n <= 1:
            return "聚焦传主所藏这件重宝的名目、形制、稀有度与分量，借器物映照主人身份与门第底蕴。"
        return "总览传主家藏诸宝的名目、形制与珍贵程度，择重勾勒其气象，借器物见家族气度。"
    if sig.get("has_lineage"):
        return "叙写各件宝物的打造、易主与流转始末，在器物几经转手之间见出人事冷暖与世局变迁。"
    return "细叙各件宝物的来历、归属与陪伴传主的岁月，借物写人，见出器物背后的生活印记。"


def _compose_secrets(sec_key, sig):
    if sec_key == "lead":
        if sig.get("has_own_secrets"):
            out = "写传主深藏于暗处的隐事：写清涉事之人、发生年份与具体隐情。"
            if sig.get("all_unrevealed"):
                out += "这些隐事至今无人知晓，写出暗自藏锋、密而不宣的幽微气氛。"
            else:
                out += "交代消息如何为人所知，以及知情者的身份。"
        else:
            out = "从门庭与近臣暗藏的隐事切入：写清涉事之人、发生年份与知情脉络。"
        if sig.get("has_murder_index"):
            out += "所涉谋杀隐事略作照应，详节归入《刺客列传》。"
        if sig.get("has_disease"):
            out += "隐秘疫病的流传顺笔写清。"
        return out

    bits = []
    if sig.get("has_kinsmen") or sig.get("has_known"):
        bits.append("家人与近臣的隐秘及知情脉络")
    if sig.get("has_hooks"):
        bits.append("强弱把柄的归属、起止与暗中牵制")
    if sig.get("has_enslaved"):
        bits.append("蓄奴与旧奴转手的暗面")
    if sig.get("has_carnal"):
        bits.append("人身侵害与旧主奴纠葛")
    if sig.get("has_disease"):
        bits.append("隐疾传染的来路")
    if sig.get("has_events"):
        bits.append("隐事暴露或发酵的关键年份")
    if not bits:
        bits.append("门中隐秘与暗中往来")
    return f"逐件写清{_join_cn(bits, '、')}，交代年份与知情者身份，以低沉克制的笔法冷冷并置明暗反差。"


def _compose_liyi(sec_key, sig):
    if sec_key == "lead":
        head = ["所奉礼仪的名目"]
        if sig.get("prof_origin"):
            head.append("源流")
        if sig.get("prof_head"):
            head.append("礼仪领袖")
        tail = []
        if sig.get("prof_core"):
            tail.append("逐条写清核心教义并映照传主行事")
        if sig.get("prof_fervor") and sig.get("prof_sat"):
            tail.append("依档位词写出宗教热情与灵性满足的心境")
        elif sig.get("prof_fervor"):
            tail.append("依档位词写出宗教热情")
        elif sig.get("prof_sat"):
            tail.append("依档位词写出灵性满足的心境")
        if sig.get("prof_personal"):
            tail.append("交代当下所奉的个人教义条目")
        if sig.get("has_saints"):
            tail.append("顺笔写及族中封圣的荣光")
        out = f"写传主所受之礼，交代{_join_cn(head, '、')}。"
        if tail:
            out += _join_cn(tail, "，") + "。"
        return out

    if sec_key == "mid":
        bits = []
        if sig.get("has_rite_history"):
            bits.append("受礼、改礼或立礼的年月与缘由")
        if sig.get("has_personal_tenets"):
            bits.append("个人教义的采纳与更替年份")
        if sig.get("has_rite_tenet_changes"):
            bits.append("本礼核心教义的演变")
        if sig.get("has_holy_orders"):
            bits.append("建立或庇护的修会（立会年份、会规、教堂领地与现任首领）")
        if sig.get("has_saints"):
            bits.append("族中封圣之事")
        if not bits:
            return style.SECTION_REQ["liyi"]["mid"]
        return f"按时间叙写礼仪与教义的沿革及传主在教门中的作为：围绕{_join_cn(bits, '、')}铺展，写出信仰转向与人世处境的呼应。"

    # tail
    cc_rite = sig.get("cc_rite")
    bits = []
    if sig.get("cc_situation"):
        bits.append("教会当下的局面")
    if sig.get("cc_council"):
        bits.append("大公会议的日期与主持者")
    if sig.get("cc_bull"):
        bits.append("教宗诏书的颁布者与日期")
    if sig.get("cc_schism"):
        bits.append("教会大分裂与对立教宗之立")
    if sig.get("cc_heresy"):
        bits.append("异端之兴与新礼之立")
    if sig.get("cc_ruling"):
        bits.append(
            "礼仪领袖定夺的教义条目、旧新之别与年月"
            if cc_rite
            else "会议与诏书定夺的教义条目、旧新之别与年月"
        )
    if sig.get("cc_tenet_shift"):
        bits.append("主流礼仪信条与禁忌的更替")
    if sig.get("cc_core_shift"):
        bits.append("主流礼仪核心教义的更替与定夺者")
    if sig.get("cc_ecumenical_loss"):
        bits.append("大公教会地位的失落")
    if not bits:
        return style.SECTION_REQ["liyi"]["tail_rite" if cc_rite else "tail"]
    lead_in = (
        "叙写本朝礼仪领袖对教义礼法的历次定夺"
        if cc_rite
        else "叙写本朝教会的大公会议与教宗诏书"
    )
    return f"{lead_in}：围绕{_join_cn(bits, '、')}展开，写清年月、人名与教权起伏之间的时代回响。"


def _compose_qizu(sec_key, sig):
    royal = "中华帝室与皇族" if sig.get("has_east_imperial") else "王室显贵"
    if sec_key == "lead":
        return f"写妻室中{royal}姻亲的门第来历与父兄显赫，勾勒这门联姻背后的政治与家族分量。"
    tail = "并展开妻室自身的生平经历与处境" if sig.get("has_events") else "写出姻亲荣枯对主角门庭的牵动"
    return f"写妻族与传主家室之间的休戚牵连、姻亲荣耀与门第兴衰，{tail}。"


def _compose_qunying(sec_key, sig):
    gw = sig["gov_words"]
    if sec_key == "lead":
        return f"立足{gw['stage']}格局，勾勒同朝要员的名录、出身与身份气象，点出朝堂上的各方势力。"
    bits = []
    if sig.get("has_rise"):
        bits.append(f"要员的{gw['rise_fall']}")
    if sig.get("has_war"):
        bits.append("对外用兵与胜负")
    if sig.get("has_prison"):
        bits.append("下狱与复起")
    if sig.get("has_feud"):
        bits.append("朝堂结怨与党争")
    if sig.get("has_coronation"):
        bits.append("大典与加冕风波")
    if sig.get("has_exile"):
        bits.append("流放去国")
    if not bits:
        bits.append("朝局动向与要员浮沉")
    return f"依朝局先后叙写{_join_cn(bits, '、')}，以传主为参照勾勒一代群英的进退荣辱。"


_COMPOSERS = {
    "benji": _compose_benji,
    "friend": _compose_friend,
    "enemy": _compose_enemy,
    "jiashi": _compose_jiashi,
    "chaoju": _compose_chaoju,
    "assassins": _compose_assassins,
    "lvzhi": _compose_lvzhi,
    "youxia": _compose_youxia,
    "shanglu": _compose_shanglu,
    "shihuo": _compose_shihuo,
    "feuds": _compose_feuds,
    "artifacts": _compose_artifacts,
    "secrets": _compose_secrets,
    "liyi": _compose_liyi,
    "qizu": _compose_qizu,
    "qunying": _compose_qunying,
}


def compose_section_brief(key, sec_key, signals):
    """Compose the editorial brief dict for one section from its extracted signals."""
    sig = signals or {}
    genre = genre_for_board(key, sig)
    genre_voice = style.GENRE_VOICES[genre]
    composer = _COMPOSERS.get(key)
    brief = composer(sec_key, sig) if composer else ""
    if not brief:
        src = style.SECTION_REQ.get(key) or {}
        brief = src.get(sec_key) or src.get("mid" if sec_key != "lead" else "lead") or "依传记笔法从容叙写。"
    extra = []
    for t in (sig.get("tensions") or ()):
        if t and t not in brief:
            extra.append(t)
    tex = sig.get("world_texture") or ""
    if tex and tex not in brief:
        extra.append(tex)
    if extra:
        brief = brief.rstrip() + "".join(extra)
    return {
        "genre": genre,
        "genre_voice": genre_voice,
        "brief": brief,
        "tier": sig.get("tier") or "standard",
        "length_guide": sig.get("length_guide") or style.LENGTH_GUIDES["standard"]["lead" if sec_key == "lead" else "mid"],
        "register": register_for_board(key, sig),
    }


def liyi_preview_focus(facts):
    """Build the concise table-of-contents preview line and legacy req dict for 《礼仪志》."""
    sig = _extract_liyi_signals(facts, {})
    cc_rite = sig["cc_rite"]
    focus_bits = []
    if sig["has_rite_history"]:
        focus_bits.append("受礼与改礼沿革")
    if sig["has_personal_tenets"]:
        focus_bits.append("个人教义更替")
    if sig["has_rite_tenet_changes"]:
        focus_bits.append("本礼核心教义演变")
    tail_focus = []
    if sig["cc_has_data"]:
        if sig["cc_situation"]:
            tail_focus.append("教会局面")
        if sig["cc_council"]:
            tail_focus.append("大公会议")
        if sig["cc_bull"]:
            tail_focus.append("教宗诏书")
        if sig["cc_ruling"]:
            tail_focus.append("教义定夺")
        if sig["cc_tenet_shift"]:
            tail_focus.append("礼仪信条更替")
        if not tail_focus:
            tail_focus.append("礼仪领袖定夺" if cc_rite else "教会大势")
    if focus_bits:
        focus = "所奉礼仪与教门作为：" + "、".join(focus_bits)
        if tail_focus:
            focus += ("；兼及礼仪领袖定夺：" if cc_rite else "；兼及教会风云：") + "、".join(tail_focus)
    elif tail_focus:
        focus = "所奉礼仪与" + ("礼仪领袖定夺" if cc_rite else "大公会议、教宗诏书")
    else:
        focus = "所奉礼仪与教门作为"
    return {
        "lead": _compose_liyi("lead", sig),
        "mid": _compose_liyi("mid", sig),
        "tail": _compose_liyi("tail", sig),
        "focus": focus,
    }


def compose_intro_brief(facts, articles=None):
    """Compose the dynamic editorial brief for the biography's opening overview (总纲)."""
    gw = style.GOV_ARCHETYPES[gov_archetype(facts)]
    mode = scope_mode(facts)
    ending = ending_tone(facts)
    n_art = len(articles or [])
    if mode == "decade":
        arc = f"以行进中的十年视角，概括传主在这一阶段于{gw['stage']}上的处境、抉择与变局，留出前路未竟的悬念"
    elif mode == "final_reign_end":
        arc = f"勾勒传主执掌{gw['stage']}以来的起落与交权退场，写明其家族与身份，交代退位后的余波"
    else:
        end_hint = {
            "mob": "以乱众围杀的骤变作结",
            "murdered": "以暗害遇弑作结",
            "battle": "以沙场陨落作结",
            "executed": "以刑戮终局作结",
        }.get(ending, "以一生落幕作结")
        arc = f"勾勒传主一生在{gw['stage']}上的起落与主线，点明其家族与身份，{end_hint}"
    lead_out = f"顺势带出后文{n_art}篇的阅读脉络" if n_art else "顺势带出后文诸篇"
    closing = style.INTRO_CLOSINGS["decade" if mode == "decade" else "final"]
    return f"{arc}，{lead_out}。{closing}"


def compose_epilogue_part1_brief(ch, rep):
    """Compose the dynamic editorial brief for campaign epilogue part 1 (历代总述)."""
    n = len((ch or {}).get("rows") or [])
    if n <= 1:
        return style.EPILOGUE_PART1["brief_single"]
    if n == 2:
        return style.EPILOGUE_PART1["brief_two"]
    return style.EPILOGUE_PART1["brief_multi"].format(n=n)


def compose_epilogue_part1_length(ch):
    """Return elastic length guidance for epilogue part 1 based on generation count."""
    n = len((ch or {}).get("rows") or [])
    if n <= 2:
        return style.EPILOGUE_PART1["len_short"]
    if n <= 5:
        return style.EPILOGUE_PART1["len_mid"]
    return style.EPILOGUE_PART1["len_long"]


def compose_epilogue_part2_parts(part_no, part_total, n_rulers, n_houses, is_empty=False):
    """Compose (opening, scope_note, closing) cues for one epilogue part-2 chunk."""
    ep2 = style.EPILOGUE_PART2
    if is_empty:
        return (ep2["empty_open"], ep2["empty_scope"], "")
    opening = ep2["first_open"] if part_no <= 1 else ep2["cont_open"]
    if n_houses <= 1 and n_rulers >= 3:
        scope_note = ep2["single_house"]
    elif n_houses >= 2:
        scope_note = ep2["multi_house"]
    else:
        scope_note = ep2["few_rulers"]
    closing = ep2["last_close"] if part_no >= part_total else ep2["mid_close"]
    return opening, scope_note, closing
