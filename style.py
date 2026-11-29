# -*- coding: utf-8 -*-
"""Model-facing prompt text for the biography generator: the single source of truth
for everything the model reads; biography.py and facts.py depend on it.
"""

# Standing rules for new prompt text: state what to do and keep negative phrasing
# out (see .agents/skills/no-negative-prompts); keep every deterministic concern in
# code and leave only creative writing to the prompt (prompt-last).

# ---------------------------------------------------------------------------
# 1. Prose profiles (east / west literary traditions)
# ---------------------------------------------------------------------------
# Both profiles use modern standard Chinese; they differ in biographical
# tradition, narrative texture and analytical lens.
STYLE_PROFILES = {
    "east": {
        "jizhuanti": (
            "你是一位深谙中国史传传统的现代传记作家，承太史公与历代良史的叙事骨力，"
            "以凝练清健的现代汉语书面语写作。你的笔法重白描、重筋骨、重事与事之间的冷峻对照："
            "以一两处克制的举动、停顿或转折显出人物气象，言有尽而意犹长。"
        ),
    },
    "west": {
        "jizhuanti": (
            "你是一位深谙西方人文传记传统的现代传记作家，承普鲁塔克与茨威格一脉的洞察力，"
            "以从容饱满的现代汉语书面语写作。你的笔法重性格剖解、世态纹理与命运反讽："
            "在顺逆起落之间细描人物的欲望、犹疑与抉择，叙事与评议自然交织。"
        ),
    },
}
DEFAULT_STYLE = "east"

# ---------------------------------------------------------------------------
# 2. Writing craft principles (system rule block)
# ---------------------------------------------------------------------------
RULES = {
    # Deterministic concerns stay in code: names, titles, dates and numbers are
    # rendered by the facts layer, and anything the program can enforce stays out
    # of the prompt.
    "craft_grounding": (
        "「以事为骨」：文中人物的名号、亲缘、时地、官爵、死因与数目一律依循给定的生平事迹，"
        "年代与数目沿用阿拉伯数字（如974年、6.42）；"
        "神情、场景与心绪从人物既有的性情、身份与处境中自然生发，"
        "行文紧贴既有人事，于凝练克制处见分量。"
    ),
    "craft_pacing": (
        "「笔法有疏密」：关键转折与冲突展成有血有肉的具体场面，"
        "寻常经过一笔带过，同类细事合笔收束；"
        "句式长短错落，段意随事势自然流转，化编年流水为起伏有致的篇章。"
    ),
    "craft_voice": (
        "「评断入叙事」：人物的品行、格局与命运反讽融在事实的排比与对照之中，"
        "让读者在人世兴衰里自行体味；"
        "全文保持一贯的现代汉语书面语，措辞干净克制，收尾余韵悠长。"
    ),
    "craft_continuity": (
        "「文脉贯通」：全篇以本节所写的人物或主题为叙事重心，"
        "承前启后而各展新意，直切正文展开叙写。"
    ),
}

# Unified system rule order across every article, keeping the system prompt
# byte-identical for prefix-cache hits.
_RULE_ORDER = ("craft_grounding", "craft_pacing", "craft_voice", "craft_continuity")
# Kept empty for backwards compatibility; secret-writing guidance lives in the
# secret_history genre voice so all boards share one system prompt.
SECRET_BOARDS = ()


def rule_block(style=DEFAULT_STYLE, secret=False):
    """Return the system rule block text for one prose style."""
    prof = STYLE_PROFILES.get(style) or STYLE_PROFILES[DEFAULT_STYLE]
    parts = [prof["jizhuanti"], ""] + [RULES[k] for k in _RULE_ORDER]
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 2b. Five genre voices (injected into user editorial briefs)
# ---------------------------------------------------------------------------
GENRE_VOICES = {
    "chronicle_person": (
        "采人物纪传笔法：以人的性情、处境与抉择为主轴，"
        "将关键变故写成鲜活场面，在行动与对照中立起人物筋骨。"
    ),
    "domestic": (
        "采家族世态笔法：写清血脉姻亲的格局与门第冷暖，"
        "于宅院聚散、世代纠葛中见人情厚薄与门户荣枯。"
    ),
    "annals": (
        "采编年史笔：行文沉着简练，重在勾勒权力更迭、朝局消长与世代兴替的大势，"
        "笔墨克制，以冷峻见沧桑。"
    ),
    "treatise": (
        "采史书专志笔法：沿《史记》八书、《汉书》十志的传统，"
        "以制度见权力、以商路与物价见世道、以器物与礼法见人心，"
        "将条目与数目化作有温度的时代切面。"
    ),
    "secret_history": (
        "采秘史笔法：笔致冷峭幽微，写清每桩隐事的涉事之人、发生年份与知情脉络，"
        "点到即止而暗流自现。"
    ),
}

# ---------------------------------------------------------------------------
# 2c. Seven polity archetypes (replaces binary bureaucratic/feudal wording)
# ---------------------------------------------------------------------------
GOV_ARCHETYPES = {
    "bureaucratic": {
        "stage": "仕途与朝堂",
        "rise": "受任与迁转",
        "fall": "卸任与去职",
        "rise_fall": "受任迁转与卸任去职",
        "arena": "官场浮沉与同僚往来",
        "career": "仕途起落",
    },
    "republic": {
        "stage": "城邦与议会",
        "rise": "执政与得位",
        "fall": "去位与失势",
        "rise_fall": "执政得位与权势消长",
        "arena": "城邦治理、商港角力与议会周旋",
        "career": "执政生涯",
    },
    "feudal": {
        "stage": "封疆与领地",
        "rise": "袭爵与开疆",
        "fall": "失地与退守",
        "rise_fall": "袭爵开疆与封土得失",
        "arena": "封臣统御与领地经营",
        "career": "治领生涯",
    },
    "nomad": {
        "stage": "草原与汗庭",
        "rise": "立帐与号令部众",
        "fall": "失势与迁徙",
        "rise_fall": "立帐兴势与草原迁徙",
        "arena": "大帐游牧、部众归附与草原争雄",
        "career": "草原生涯",
    },
    "tribal": {
        "stage": "部族与疆场",
        "rise": "立酋与聚众",
        "fall": "失位与退缩",
        "rise_fall": "立酋聚众与部族兴衰",
        "arena": "部族威望、征伐与归附",
        "career": "部族生涯",
    },
    "merchant_camp": {
        "stage": "商号与商埠",
        "rise": "立号设栈与扩业",
        "fall": "收束与转徙",
        "rise_fall": "商号兴起与经营转徙",
        "arena": "商路经营、放贷理财与合伙人往来",
        "career": "商海生涯",
    },
    "adventurer": {
        "stage": "营地与远途",
        "rise": "立营聚众与起势",
        "fall": "流徙与散聚",
        "rise_fall": "立营聚众与辗转起落",
        "arena": "漂泊营生、接契行事与伺机图谋",
        "career": "游侠生涯",
    },
}

# ---------------------------------------------------------------------------
# 2d. Elastic length guidance keyed by material density tier
# ---------------------------------------------------------------------------
LENGTH_GUIDES = {
    "lean": {
        "lead": "正文约450–750字。实料精悍，笔墨力求洗练紧致，写足既有筋骨，简略处顺势留白。",
        "mid": "正文约600–950字。实料精悍，笔墨力求洗练紧致，写足既有筋骨，简略处顺势留白。",
    },
    "standard": {
        "lead": "正文约750–1150字。详略得当，重笔落在关键转折与人物冲突上，常事一笔带过。",
        "mid": "正文约1100–1600字。详略得当，重笔落在关键转折与人物冲突上，常事一笔带过。",
    },
    "rich": {
        "lead": "正文约1000–1450字。实料丰赡，按主线择重铺展，同类细事合写收束，使脉络清朗而主次分明。",
        "mid": "正文约1450–2100字。实料丰赡，按主线择重铺展，同类细事合写收束，使脉络清朗而主次分明。",
    },
}

# ---------------------------------------------------------------------------
# 3/4. Board titles and fallback per-board requirements
# ---------------------------------------------------------------------------
SECTION_TITLES = {
    "benji":   {"lead": "开篇·家世与出身", "mid": "纪事·一生大事", "tail": None},
    "friend":  {"lead": "开篇·家世与交游", "mid": "纪事·一生际遇", "tail": None},
    "enemy":   {"lead": "开篇·仇家身世",   "mid": "纪事·一生行迹", "tail": None},
    "jiashi":  {"lead": "开篇·结缡与离异", "mid": "纪事·门庭恩怨", "tail": None},
    "chaoju":  {"lead": "开篇·王朝历代",
                "mid1": "纪事·王朝历代·上",
                "mid2": "纪事·王朝历代·中",
                "mid3": "纪事·王朝历代·下",
                "mid4": "纪事·王朝历代·续篇",
                "family_lead": "开篇·家族先世",
                "family_mid": "纪事·家族历代",
                "tail": None},
    "assassins": {"lead": "开篇·刀下之魂",
                  "mid": "纪事·诸魂行迹",
                  "mid1": "纪事·诸魂行迹·上",
                  "mid2": "纪事·诸魂行迹·中",
                  "mid3": "纪事·诸魂行迹·下",
                  "tail": None},
    "lvzhi":   {"lead": "开篇·共和之制",   "mid": "纪事·法度沿革", "tail": None},
    "youxia":  {"lead": "开篇·萍踪浪迹",   "mid": "纪事·辗转行迹", "tail": None},
    "qizu":    {"lead": "开篇·帝胄姻亲",   "mid": "纪事·门第荣枯", "tail": None},
    "qunying": {"lead": "开篇·朝堂群英",   "mid": "纪事·要员浮沉", "tail": None},
    "shanglu": {"lead": "开篇·商路初辟",   "mid": "纪事·舟车所至", "tail": None},
    "shihuo":  {"lead": "开篇·市廛春秋",   "mid": "纪事·物价盈虚", "tail": None},
    "feuds":   {"lead": "开篇·世仇渊薮",   "mid": "纪事·恩怨始末", "tail": None},
    "artifacts": {"lead": "开篇·传家重宝", "mid": "纪事·流转始末", "tail": None},
    "secrets": {"lead": "开篇·隐事之始",   "mid": "纪事·阴私秘辛", "tail": None},
    "liyi":    {"lead": "开篇·所奉礼仪", "mid": "纪事·礼仪与教义沿革",
                "tail": "纪事·大公会议与教宗诏书",
                "tail_rite": "纪事·礼仪领袖的定夺"},
}

# Household titles and preview themes keyed by family-material branch.
# Detailed per-section briefs are composed dynamically by prompt_engine.py.
JIASHI_VARIANTS = {
    "spouse": {
        "lead_title": "开篇·结缡与离异",
        "mid_title": "纪事·门庭恩怨",
        "theme": "妻室子女与血脉隐情",
        "focus": "婚配始末、门庭冷暖、子女行迹与血脉波澜",
        "lead": "写传主的婚配始末与妻室门第，勾勒家室格局与夫妻情分。",
        "mid": "写本房妻妾的聚散离合、家门情事与门庭冷暖。",
        "kid": "写本节诸子的成年立身、受任婚配、子嗣家业与亲族往来。",
    },
    "spouse_plain": {
        "lead_title": "开篇·结缡与门庭",
        "mid_title": "纪事·门庭人事",
        "theme": "妻室子女的门庭画卷",
        "focus": "婚配始末、门庭冷暖与子女行迹",
        "lead": "写传主的婚配始末与妻室门第，勾勒家室格局与夫妻情分。",
        "mid": "写本房妻室的日常聚散、生养悲欢与家门人事。",
        "kid": "写本节诸子的成年立身、受任婚配、子嗣家业与亲族往来。",
    },
    "concubine": {
        "lead_title": "开篇·纳妾与门庭",
        "mid_title": "纪事·门庭人事",
        "theme": "门庭诸人与妾室人事",
        "focus": "纳妾始末、妾室来历与家中亲属往来",
        "lead": "写传主收纳妾室的始末、妾室来历与家中亲族往来，见出日常门庭底色。",
        "mid": "写门庭诸人的聚散与家中人事，写出各人的性情与处境。",
    },
    "none": {
        "lead_title": "开篇·门庭与家计",
        "mid_title": "纪事·门中人事",
        "theme": "门庭与家计",
        "focus": "父母同胞、亲属往来与家业变动",
        "lead": "写传主的父母同胞、亲族往来与日常家计，见出他立足人世的底色。",
        "mid": "写门中亲属与属下的聚散往来、家业兴替。",
    },
}

# Fallback board briefs; prompt_engine.compose_section_brief builds the live
# brief from each section's actual blocks and signals.
SECTION_REQ = {
    "benji": {
        "lead": "从出身、门风、性情与早年际遇落笔，为人物立起底色与气象。",
        "mid": "依时间顺势铺展人生大事与命运转折，将关键节点写成有张力的具体场面。",
        "tail": None,
    },
    "friend": {
        "lead": "写传主的出身气度，以及他与主角结交的渊源与同世际会。",
        "mid": "以传主为中心叙写其一生起落，写出两人交游中的相知与聚散。",
        "tail": None,
    },
    "enemy": {
        "lead": "写仇家的身世性情与结怨由来，以客观沉着之笔立起对手形象。",
        "mid": "以传主为中心叙写其一生行迹，写清仇怨的起因、爆发与后续走向。",
        "tail": None,
    },
    "jiashi": {
        "lead": "写传主的婚配始末与妻室门第，勾勒家室格局与人情冷暖。",
        "mid": "写本房妻室的聚散离合、生养悲欢与门庭人事。",
        "kid": "写本节诸子的成年立身、受任婚配、子嗣家业与亲族往来。",
        "tail": None,
    },
    "chaoju": {
        "lead": "总览历朝起讫、国号沿革与君主兴替，点出治所格局与传主所处的时代位置。",
        "mid": "按世代沉着叙写这一时段诸位统治者的继位、治绩、得失与结局，简略先君数语带过，重心落在关键易主与世局转折。",
        "mid_last": "叙写本朝诸主的承继与兴替，接上治所格局与传主任期，收束于本朝末年。",
        "family_lead": "总览家族先世起于何时何地、历代执掌一方的脉络与辈分次序。",
        "family_mid": "由远及近叙写先世诸人的立业与传承，顺势接续至传主本人。",
        "tail": None,
    },
    "assassins": {
        "lead": "总写死于传主之手诸人的身份、恩怨格局与行刑气象，以冷峻克制之笔定调。",
        "lead_one": "写死于传主之手者的身世、恩怨由来与殒命情形，笔致沉着冷峻。",
        "mid": "按死亡先后为诸人立小传，串联其身世亲缘、与传主的交集以及最终死法。",
        "mid1": "按死亡先后写早年所诛诸人，串联其身世亲缘、与传主的交集以及最终死法。",
        "mid2": "按死亡先后写中年所诛诸人，串联其身世亲缘、与传主的交集以及最终死法。",
        "mid3": "按死亡先后写暮年所诛诸人，串联其身世亲缘、与传主的交集以及最终死法。",
        "tail": None,
    },
    "lvzhi": {
        "lead": "归类勾勒共和国现行法度的骨架与权力重心，以制度折射治理格局。",
        "mid": "按时间脉络叙写历次修法，写出法度演进背后的权势消长与时局回应。",
        "tail": None,
    },
    "youxia": {
        "lead": "写传主起家立营的缘起与早年辗转行迹，见出漂泊岁月里的立足之道。",
        "mid": "依行纪次序叙写一路辗转所至之地、驻留情状以及与各方势力的交集。",
        "tail": None,
    },
    "qizu": {
        "lead": "写皇室与显贵妻族的门第渊源，勾勒这门姻亲背后的政治与家族分量。",
        "mid": "写妻族与传主门庭的牵连、姻亲荣枯以及妻室自身的命运起伏。",
        "tail": None,
    },
    "qunying": {
        "lead": "勾勒同朝要员的群像与出身格局，点出朝堂上的各方势力。",
        "mid": "依朝局脉络叙写要员们的进退沉浮与恩怨交锋。",
        "tail": None,
    },
    "shanglu": {
        "lead": "总写传主辟立与经营商路的缘起、版图与货脉总貌。",
        "mid": "依序叙写各条商路的来历、经行市场、货物买卖、商队管事、盈亏与去向，以货殖见世道。",
        "tail": None,
    },
    "shihuo": {
        "lead": "以本地市场起笔，总览货殖大势与领头大宗货物的价势起伏。",
        "mid": "依成交轻重叙写其余常易之货的起讫价位、高低波幅与走势大局，借物价盈虚映照市井与时局。",
        "tail": None,
    },
    "feuds": {
        "lead": "总写与传主一族交恶诸家的渊薮、结怨缘由与恩怨格局。",
        "mid": "按时间脉络铺展各家恩怨的起承转合，写出每一次冲突如何牵动两族兴衰。",
        "tail": None,
    },
    "artifacts": {
        "lead": "总写传主家藏重宝的名目、形制与气象，借器物见门第底蕴。",
        "mid": "叙写各件重宝的来历、易主与流转始末，在物是人非中见世事沧桑。",
        "tail": None,
    },
    "secrets": {
        "lead": "写传主深藏于暗处的隐事：涉事之人、发生年份、知情脉络与暗流伏笔。",
        "mid": "写家人与近臣的隐秘、把柄牵制与暗中往来，写清年份与知情者的身份。",
        "tail": None,
    },
    "liyi": {
        "lead": "写传主所奉礼仪的名目、教义内核与心性归属，见出信仰与行事的呼应。",
        "mid": "叙写传主信仰与教义的沿革以及教门中的作为，写出信仰转向与人世处境的关联。",
        "tail": "叙写本朝教会的大公会议、教宗诏书与教义定夺，写出教权动荡与时局的回响。",
        "tail_rite": "叙写本朝礼仪领袖对教义信条的历次定夺、新旧之别与年月脉络。",
    },
}

# ---------------------------------------------------------------------------
# 5. Legacy module wording maps (kept for backwards compatibility)
# ---------------------------------------------------------------------------
THEME_LABELS = {"起家发迹": "受任与升迁", "失位让土": "卸任与去职"}
REQ_SWAPS = (("即位与失去领地", "受任与卸任"), ("即位", "受任"),
             ("失去领地", "卸任"), ("让出领地", "去职"))

# ---------------------------------------------------------------------------
# 6. Editorial request wrappers with named slots
# ---------------------------------------------------------------------------
PROMPTS = {
    "system_head": "{rule_block}",
    "intro_system": (
        "{rule_block}\n\n"
        "此次执笔撰写全传「总纲」：以史家俯瞰之笔勾勒传主气象与命运主脉，"
        "自然引出后文诸篇，结尾留一段克制而有余韵的总评。"
    ),
    "intro_user": (
        "{shared}\n\n"
        "{theme}全传共{n_articles}篇，篇目如下：\n{preview}\n\n"
        "【约稿说明】\n"
        "本篇为《{name}传》总纲（家族：{house}｜{span_cn}）。\n"
        "写法：{intro_brief}\n"
        "篇幅：正文约350–550字，分两至三段，以空行自然分段。\n"
        "直接从正文第一句写起，使用现代汉语书面语。"
    ),
    "preview_fallback": (
        "一、《本纪·{name}》——人物生平\n"
        "二、《列传·好友》——挚友同僚的一生\n"
        "三、《列传·仇人》——劲敌对手的行迹\n"
        "四、《家室列传》——门庭与家室画卷\n"
        "五、《历代记》——王朝兴替与本朝人事"
    ),
    "subject_note": (
        "【叙事中心】本篇传主为{subject}，全文始终以{subject}为主角展开；"
        "{protagonist}仅在两人交游、共事或冲突的场合出场。\n\n"
    ),
    "custom_start_note": (
        "【起家底色】传主白手起家，开篇从他起于何时何地、如何立身发迹写起，"
        "配偶与子女随婚配和家室人事自然出场。\n\n"
    ),
    "lead_user": (
        "{shared}\n\n"
        "{intro_block}"
        "{custom_note}{subject_note}【本节事迹】\n{facts}\n\n"
        "{events}【约稿说明】\n"
        "本节为《{title}》的《{sec_title}》。\n"
        "笔调：{genre_voice}\n"
        "写法：{sec_req}\n"
        "篇幅：{length_guide}\n"
        "直接从正文第一句写起，以空行自然分段，使用现代汉语书面语。"
    ),
    "mid_user": (
        "{shared}\n\n"
        "{subject_note}【本节事迹】\n{facts}\n\n"
        "{events}【前节承接】\n"
        "上节《{lead_title}》已交代如下脉络：\n{lead_digest}\n"
        "本节由此顺势向前推进，专注展开新的事件、人物与波折，句式与意象另起新章。\n\n"
        "【约稿说明】\n"
        "本节为《{title}》的《{sec_title}》。\n"
        "笔调：{genre_voice}\n"
        "写法：{sec_req}\n"
        "篇幅：{length_guide}\n"
        "直接从正文第一句写起，以空行自然分段，使用现代汉语书面语。"
    ),
    "theme_note": (
        "【本传气韵】{label}的命运主脉系于：{names}。\n\n"
    ),
    # Campaign epilogue: one shared system prompt across both parts so the second
    # request hits the prefix cache, matching the campaign's prose style.
    "epilogue_system": (
        "{rule_block}\n\n"
        "此次执笔撰写全族封档的《封档总评》，共分两部分：\n"
        "第一部分《历代总述》按世代先后综述历代传主的一生，写清各代起于何时何地、"
        "据有何地、以何事终，以及世代之间的承继、转折与家运兴衰；\n"
        "第二部分《当世同宗诸统治者》勾勒当世分据四方的同宗诸人，写清各人名号、"
        "所属房支、与末代传主的亲属称谓以及性情为人。\n"
        "两部分皆以现代汉语书面语的史笔行文，用具体的年代、地名与人名支撑判断。"
    ),
    "epilogue_part1_user": (
        "{shared}\n\n"
        "【历代《本纪》首篇】（共{n}代，按世代先后排列）\n{chapters}\n\n"
        "【约稿说明】\n"
        "篇目：第一部分《历代总述》\n"
        "笔调：采通史总论笔法：大开大合，既写清每一代起于何时何地、据有何地、以何事终，"
        "更写出几代人之间的承继脉络、家风流变与命运起落，末段沉着收束全族气象。\n"
        "写法：{brief}\n"
        "篇幅：正文约2400–3400字，以空行自然分段。\n"
        "直接落笔成文，使用现代汉语书面语。"
    ),
    "epilogue_part2_user": (
        "{shared}\n\n"
        "【本段范围】第二部分第{part_no}/{part_total}段｜{families}｜有地统治者{n}位\n"
        "【当世名册】（每行一位统治者：亲属称谓与名号、所属房支、性情为人）\n{roster}\n\n"
        "【约稿说明】\n"
        "篇目：第二部分《当世同宗诸统治者》第{part_no}段\n"
        "笔调：采群像志笔法：以现代汉语书面语错落叙写，依房支与位序展开，"
        "显要者着墨勾勒神态与处境，余者简笔勾连而各见眉目，全数涵盖名册诸人；"
        "各人名号、所属房支及与{protagonist}的亲属称谓一律依名册所列书写。\n"
        "写法：{opening}{scope_note}{closing}\n"
        "篇幅：正文约{lo}–{hi}字，以空行自然分段。\n"
        "直接落笔成文，使用现代汉语书面语。"
    ),
}

# ---------------------------------------------------------------------------
# 7. Fact-layer wording (read by facts.py)
# ---------------------------------------------------------------------------
FACT_WORDING = {
    # Memory sentences, stats and merge verbs live in the top-level tables above
    # (MEMORY_TEMPLATES etc.); this dict holds the loose phrase templates only.
    # Assassin board lead line (the full name is named once per article).
    "assassin_lead": "刀下之魂共{n}人，皆死于{killer}之手。",
    # Imprisonment-duration quantifiers.
    "prison_same_day": "当日",
    "prison_days": "{n}日",
    "prison_months": "{n}个月",
    "prison_years": "{y}年",
    "prison_years_months": "{y}年{m}个月",
    # Every tail clause below names its own subject. The head is "{jailer}囚禁{victim}", so a
    # subject-less passive ("1个月后遭阉割而获释") attaches to the head's subject — the protagonist —
    # and a reader can take the jailer for the sufferer (the 1232 洪希晏/朮赤 line was read that
    # way). Jailer-side acts therefore read 「被其…」 (the `prison_died_devoured` pattern), the
    # prisoner's own acts and states carry {victim}, and the release family names the prisoner too.
    "prison_released": "，{span}后{victim}获释",
    "prison_release_on": "，{date}{victim}获释",
    "prison_released_same_day": "，当日{victim}获释",
    # No release recorded: {bound} comes from facts (the decade archive's cutoff
    # date, or the last archive for the final biography). The program states the
    # whole clause so the model has no blank to fill in.
    "prison_still_held": "，至{bound}{victim}仍在押",
    # Battlefield capture writes house_arrest (combat_events.txt), so a term whose fresh
    # grade proves it reads 软禁 instead of the wrong 牢里.
    "prison_still_held_house": "，至{bound}{victim}仍被软禁",
    # Other branch of the release split: escape (escaped_from_prison_memory).
    "prison_escaped": "，{span}后{victim}越狱逃脱",
    "prison_escape_on": "，{date}{victim}越狱脱身",
    "prison_escape_same_day": "，当日{victim}越狱脱身",
    "prison_jailed": "{jailer}囚禁{victim}",
    "prison_held": "{victim}被囚",
    # Only capture modes with hard evidence get their own wording: siege and battle
    # capture are indistinguishable in the save (both use the bare `imprison`, and
    # `melt["sieges"]` keeps only ongoing sieges), so the undecidable case keeps the bare
    # wording with no mode stated, leaving the model no room to invent a capture scene.
    "prison_captured_battle": "{jailer}于战阵俘获{victim}",
    # The winner is the jailer's courtier, not the jailer: name the man who actually took
    # the prisoner, so the model cannot turn the ruler into the one who did it.
    "prison_captured_battle_under": "{jailer}麾下{winner}于战阵俘获{victim}",
    "prison_captured_diarch": "{jailer}以摄政之权拘押{victim}",
    "prison_batch_seized": "{jailer}拘押{victim}",
    # A minor prisoner rules out capture in battle: the defeat pool holds only the
    # losing side's main commander and its knights, all adult combatants. The wording
    # states the detention and the age at the time, and nothing more.
    "prison_note_age": "{victim}，时年{n}岁",
    # Positive raid evidence: the jailer's `landed_data.last_raid` falls on the
    # imprisonment date — the only save field that pins down a capture by raiding.
    "prison_raid_captured": "{jailer}劫掠中掳走{victim}",
    # Program fallback for the cause of a love affair (game reason key unavailable):
    # both held by the same jailer under house_arrest, the relationship starting
    # inside their shared detention window. States only determinable facts.
    "lovers_same_prison": "{name}与{other}同在{jailer}的软禁中相恋",
    "lovers_same_prison_no_jailer": "{name}与{other}同在软禁中相恋",
    # Same-day imprison+release on the day the prisoner's war ends means capture at the
    # war's end, not a catch-and-release.
    "prison_war_end": "{jailer}战胜{victim}，俘之",
    # Castration/blinding always falls on the release day (21 of 21 saves), so the
    # punishment becomes the release reason inside the imprisonment sentence instead
    # of a line of its own. The prisoner is the subject of the whole clause: every
    # jailer in this material is the protagonist or the biography's subject, so the
    # sentence names no jailer, and a reader can no longer attach the punishment to
    # the wrong person (the old subject-less "，22日后被其阉割而获释" was read as the
    # protagonist himself being castrated). {sp} is the elapsed span ("当日" or
    # "22日后"); {torture} is "折磨与" only when the record holds a separate torture
    # on that day, and empty otherwise.
    "prison_torture_prefix": "折磨与",
    "prison_punish_castrated": "，{victim}被囚禁后遭到{torture}阉割，并在{sp}释放",
    "prison_punish_blinded": "，{victim}被囚禁后遭到{torture}剜目，并在{sp}释放",
    "prison_punish_beardless":
        "，{victim}被囚禁时尚在成年前，遭到{torture}阉割，终身无须，并在{sp}释放",
    "prison_punish_generic": "，{victim}被囚禁后遭到{torture}用刑，并在{sp}释放",
    # Prison terms closed by death: a death record with no release and no escape is
    # written as an execution or a death in prison.
    "prison_died_executed": "，{sp}被其处决",
    "prison_died_in_prison": "，{sp}{victim}死于狱中",
    # Prison terms closed by being eaten: the cannibalism mod records eating as
    # `death_execution`, and the bone object it leaves (`devour_bone_visual`, see
    # `Facts._devour_bones`) is the only proof. The sentence's pronoun is the jailer it
    # names at its start, matching the name roster's wording.
    "prison_died_devoured": "，{sp}被其吃掉",
    # Hook sentence: strong vs ordinary hook (game [strong_hook] / [hook]). {name}
    # comes from facts in quoted form and is empty when localization misses; {since}
    # is a start year or an expiry date. Single targets are written one per line,
    # several of one kind are merged.
    "hook_held_strong": "{actor}握有对{target}的强牵制{name}{since}。",
    "hook_held_weak": "{actor}握有对{target}的牵制{name}{since}。",
    "hook_over_actor_strong": "{holder}握有对{actor}的强牵制{name}{since}。",
    "hook_over_actor_weak": "{holder}握有对{actor}的牵制{name}{since}。",
    # Merged line for many targets or holders: one pattern per direction, the first
    # three names plus the total count carried inside the sentence, not in brackets.
    "hook_group_held": "{actor}握有对{names}共{n}人的{strength}牵制{name}。",
    "hook_group_over": "{names}共{n}人握有对{actor}的{strength}牵制{name}。",
    "hook_strong_word": "强",
    "hook_since": "，自{year}起",
    "hook_expires": "，{date}届满",
    # Hook whitelist criterion: only hooks with a concrete event behind them reach
    # the fact layer, while generic favors and identity hooks do not. The test runs
    # in cache_lib at ingest and again in facts on read (so the current whitelist always
    # applies) and never appears in the prompt (prompt-last).
    "hook_keep_exact": frozenset({
        # Blackmail: always backed by a secret (weak blackmail has its own key).
        "weak_blackmail_hook", "weak_blackmail_hook_no_secret",
        "weak_prostitute_blackmail_hook", "strong_prostitute_blackmail_hook",
        # Fabrication / crime / trial by combat: each has a concrete cause.
        "fabrication_hook", "minor_crime_accomplice_hook",
        "sumptuary_crime_hook", "trial_by_combat_hook",
        # Blood brotherhood / sisterhood: a concrete sworn act.
        "blood_brother_hook", "blood_sister_hook",
        # Mod-content hooks (Carnalitas slavery, interracial_takeover slaves,
        # `ganlewodelaopo_hook`).
        "carn_slave_hook", "bno_slave_hook", "bno_cum_slave_hook",
        "ganlewodelaopo_hook",
    }),
    # Type-key fragments of the generic-favor family; any key containing one is
    # dropped: favor, obligation, indebted, supporter, loyalty, threat,
    # manipulation, house head / filial piety (identity-owned), claim, contract.
    "hook_keep_drop_fragments": (
        "favor", "obligation", "indebted", "supporter", "loyalty",
        "threat", "manipulation", "suspicious", "house_head", "filial_piety",
        "oath_claimant", "contact_list", "influence", "hostage", "follower_oath",
    ),
    # Engine script keywords and test hooks that the `hook_types` parser picks up as
    # "hook types"; the whitelist already excludes them, so this set only feeds
    # `hook_type_name_ok` when judging whether a display name is meaningful.
    "hook_keep_ignore": frozenset({
        "on_used", "send_interface_toast", "if", "limit", "NOT", "target", "OR",
        "stress_impact", "test_hook", "strong_test_hook", "perpetual_test_hook",
        "add_test_hook",
    }),
    # Enslavement (Carnalitas): the save's "released" memory is exactly the enslavement
    # step, so the release reason reads as enslavement rather than release. Enslavement
    # carries no date; the year is the first archive a per-archive diff sees it in (diff
    # and prison term may be one archive apart, hence no "same day"). {year} comes from
    # `Facts._year_only` and already contains the year word.
    "prison_enslaved": "，{victim}没为奴隶",
    "enslaved_line": "{slave}没为{actor}的奴隶。",
    "enslaved_line_on": "{date}，{slave}没为{actor}的奴隶。",
    "enslaved_line_since": "{slave}自{year}起没为{actor}的奴隶。",
    "enslaved_group": "{year}起，{actor}的奴隶有{names}{extra}。",
    "enslaved_group_extra": "等{n}人",
    "enslaved_head": "主角的奴隶如下：",
    # Closing line for "was once the protagonist's slave"; three branches with definite
    # criteria (`cache_lib._diff_enslavements` end_owner / freed / neither): _sold =
    # resold with the buyer named, _freed = released, _lost = the rest (death or data
    # break), which stops at the enslavement clause and adds no "no longer recorded" note,
    # since the model copies such absence statements. {since} is a sentence-initial
    # adverbial or an empty string.
    "enslaved_former_sold":
        "{since}{slave}没为{actor}的奴隶，至{year}转归{buyer}。",
    "enslaved_former_freed":
        "{since}{slave}没为{actor}的奴隶，至{year}获释。",
    "enslaved_former_lost":
        "{since}{slave}没为{actor}的奴隶。",
    "enslaved_former_head": "主角昔日的奴隶如下：",
    # Closing line for the `carn_recently_raped` character modifier (it stays for
    # five years); corroborates the sex memories — the memory says who, the modifier
    # says it still counts as recent.
    "carnal_recently_raped": "主角近来遭人强暴，此事五年之内仍算近事。",
    "carnal_opinions_head": "人身侵害与旧主奴关系如下：",
    # Venereal disease (lovers' pox / great pox) spread: with a known source "{src} gave
    # the disease to {tgt}", otherwise the target simply caught it. Names come from the
    # localization table (trait_lovers_pox, trait_great_pox).
    "std_line": "{src}把{disease}传染给了{tgt}。",
    "std_line_anon": "{tgt}染上{disease}。",
    "std_head": "疾病传染如下：",
    # Forced concubinage: the save's only concubinage record with an exact date
    # (`opinions.active_opinions`, forced_me_concubine_marriage_opinion.start_date). The
    # same script block sets `release_from_prison = yes`, so "released from prison the
    # same day" is program-assertable.
    "concubine_forced": "{date}，{actor}强纳{name}为妾。",
    "concubine_forced_paroled": "{date}，{actor}强纳{name}为妾，同日自狱中释出。",
    # Forcing a married person into concubinage makes the game add
    # `forced_spouse_concubine_marriage_opinion` and run `divorce = scope:recipient` on
    # the original spouse; this line states who that was, so the model does not invent a
    # wife to divorce.
    "concubine_divorced":
        "{date}，{name}原为{ex}之妻，因{actor}纳之为妾而离异。",
    # Spouse records merge the same-month bedchamber and love memories into one line.
    "affair_pair_spouse": "{y}{m}月，{a}与{b}夫妻情笃。",
    # Affair arc: one sentence per lover. The arc already names the partner, so the
    # segments do not repeat it.
    "affair_entry": "{date}私通",
    "affair_lovers": "{date}相恋",
    "affair_soulmates": "{date}结为灵魂伴侣",
    "affair_broke_up": "{date}分手",
    "affair_lover_died": "{date}去世",
    "affair_repeat": "其后{years}屡续私通",
    "affair_joined_court": "自{date}在主角廷中",
    "court_knight": "{actor}廷中{word}",
    "court_member": "{actor}廷臣",
    # Court offices granted to the protagonist (employee = the protagonist): used both
    # in the subject dossier and in the court board. The loss date is an inferred
    # "no later than" year taken from snapshot diffs, as the trait history does.
    "office_head": "朝廷职位：",
    "office_held": "任{employer}之{word}",
    "office_held_since": "自{date}起任{employer}之{word}",
    "office_held_multi": "{n}度受任{employer}之{word}，分别在{dates}",
    "office_lost_late": "；至晚自{year}起已卸任",
    "office_change_gain": "{date}：受{employer}之{gverb}为{word}",
    "office_change_lose": "{date}：已卸任{word}",
    # "Reign ended but not dead" closing line (abdication / tonsure / step-down), decided
    # by `pipeline._cross_check_reign_ends` from the `played_character.legacy` succession
    # chain. It appears in the subject dossier and the shared prefix's succession line
    # (FACT_WORDING["reign_end_note"]) and is mutually exclusive with the death line.
    "reign_end_line": "{date}，{word}",
    "reign_end_line_successor": "{date}，{word}，传位于{succ}。",
    "reign_end_tonsured": "剃发退位",
    "reign_end_abdicated": "退隐让位",
    "reign_end_landless": "去位，转徙无领地",
    "reign_end_unknown": "让位",
    "reign_end_note": "【传位】",
}


# Title-grant verbs keyed by the granting polity (appointment / enfeoffment / grant),
# used when a title memory names who appointed or granted it; an unknown polity falls
# back to the appointment verb.
TITLE_GRANT_VERBS = {
    "celestial": "任命",
    "administrative": "任命",
    "meritocratic": "任命",
    "steppe_admin": "任命",
    "feudal": "册封",
    "clan": "授予",
    "tribal": "授予",
    "nomad": "授予",
    "herder": "授予",
    "wanua": "授予",
    "mandala": "授予",
}
TITLE_GRANT_VERB_FALLBACK = "任命"
# Resignation verbs: a voluntary step-down uses the resign word, revoked / usurped
# titles use the seize words.
TITLE_RESIGN_VERB = "辞去"
TITLE_REVOKE_VERB = "褫夺"
TITLE_USURP_VERB = "篡夺"

# ---------------------------------------------------------------------------
# 8. Fact-layer wording tables (referenced by facts.py)
# ---------------------------------------------------------------------------
# Death-cause, title and execution wording used by the fact layer is collected
# here; facts.py imports it by alias. Game-key → word lookup tables stay in
# facts/localization (data mapping).

DEATH_REASON_ZH = {
    "death_execution": "处决", "death_murder": "谋杀", "death_duel": "决斗",
    "death_accident": "意外", "death_stress": "忧惧而亡", "death_wounds": "伤重不治",
    "death_punishment": "刑罚", "death_poison": "毒杀", "death_snake": "蛇噬",
    "death_dungeon": "囚毙", "death_fight": "斗殴", "death_old_age": "寿终",
    "death_natural_causes": "寿终", "death_heart_attack": "心疾",
    "death_broken_bones": "骨碎", "death_drinking_passive": "酗酒",
    "death_disappearance": "失踪而亡", "death_plotting": "密谋致死",
    "death_battle": "战死", "death_imprisonment": "囚毙",
    "death_bubonic_plague": "黑死病", "death_physique_bad_2": "体弱不支",
}


# Game-UI-flavored or broken death-cause text is refined here and takes precedence over
# the localization value, which reads like an in-game notification (the `blind` reason,
# for instance). Frail/illness deaths whose localization is an unresolved
# `[GetTrait(...)]` template are refined as well.
FLAVOR_DEATH_ZH = {
    "blind": "因绊倒坠落而亡",
    "death_fall": "因坠落而亡",
    "death_wounded_1": "伤重不治",
    "death_wounded_2": "伤重不治",
    "death_wounded_3": "伤重不治",
    "death_maimed": "重伤不治",
    "death_head_ripped_off": "身首异处",
    "death_apoplexy": "中风而亡",
    "death_drinking_passive": "酗酒而亡",
    # Successful unexposed murder: the game shows it as a mysterious death, so it is
    # worded as a secret murder to set it apart from the exposed "murdered by X" form;
    # the agent is embedded by _death_clause.
    "death_mysterious": "被秘密谋杀",
    # Frailty / illness (localization is a template or missing).
    "death_depressed": "忧郁而亡",
    "death_ill": "染疾而亡",
    "death_consumption": "染肺痨而亡",
    "death_smallpox": "染天花而亡",
    "death_measles": "染麻疹而亡",
    # The game's own row is a runtime trait template (死于[GetTrait('cancer')…]), which the
    # death-reason layer drops, so the disease word is written out: the player sees 癌症.
    "death_cancer": "患癌症而亡",
    "death_sickly": "体弱而亡",
    "death_typhus": "染斑疹伤寒而亡",
    "death_pneumonic": "染肺疾而亡",
    "death_incapable": "瘫痪而亡",
    "death_lunatic": "疯癫而亡",
    "death_leper": "染麻风而亡",
    "death_dysentery": "染痢疾而亡",
    "death_camp_fever": "染疫而亡",
    "death_choked": "窒息而亡",
    "death_great_pox": "染花柳而亡",
    "death_malnourishment": "饥馁而亡",
    "death_starved": "饿死",
    "death_weak": "衰竭而亡",
    "death_gout_ridden": "痛风而亡",
    "death_bubonic_plague": "染黑死病而亡",
    "death_dungeon_passive": "囚毙",
    "death_physique_bad_1": "体弱不支",
    "death_physique_bad_2": "体弱不支",
    "death_physique_bad_3": "体弱不支",
    # Long game-UI sentences → short natural ones.
    "death_broken_bones": "摔折筋骨而亡",
    "death_stress": "忧惧而亡",
    "death_punishment": "处决",
    "death_eradicated": "连同全族被处决",
    "death_hunted_by_wild_beast": "为野兽所噬而亡",
}


# Casus Belli key → historiography-style phrase.
#
# The game writes a `war_memory_cb_*` key for only part of its CB set (hardcoded whitelist,
# `game/common/scripted_effects/03_bp1_scripted_effects.txt`; Chinese in
# `localization/simp_chinese/memories_l_simp_chinese.yml`); the rest fall back to a plain war
# word, discarded here. The fact layer instead reads the real CB key from the cached
# `war_history`, latched from the save while the war ran: the keys below are
# `casus_belli_types` keys, and a missing key omits the reason clause rather than guessing.
WAR_CB_ZH = {
    # ---- By God Alone (pam_*) ----
    "pam_challenge_hof_cb": "扶立对立教宗",     # when the attacker is the antipope himself facts._war_start_clause swaps in its own phrase
    "pam_antiking_cb": "废黜对立教宗",
    "pam_humiliation_cb": "折辱之战",
    "pam_investiture_conflict_cb": "叙任权之争",
    # ---- Mandate of Heaven / China (tgp_*) ----
    "claim_the_mandate_cb": "争夺天命",
    "chinese_reunification_cb": "统一天下",
    "chinese_consolidation_cb": "一统之战",
    "china_seize_county_cb": "夺取州县",
    "china_seize_duchy_cb": "夺取州郡",
    "china_hegemon_seize_county_cb": "霸主夺地",
    "china_hegemon_seize_duchy_cb": "霸主夺郡",
    "grand_campaign_kingdom_invasion_cb": "大征伐",
    "silk_road_vassalization_cb": "丝路臣服",
    "ceremonial_claimant_faction_war": "拥立之争",
    "imperial_policy_faction_war": "朝政之争",
    "restore_ceremonial_liege_faction_war": "复礼之争",
    "eradicate_house_cb": "灭族之战",
    "mandala_plunder_cb": "掠地之战",
    "mandala_raze_capital_structure_cb": "焚都之战",
    "admin_barbarian_conquest_cb": "征讨蛮夷",
    # ---- Japan / rest of East Asia ----
    "raiktor_claim_cb": "夺位之战",
    "raiktor_conquest_cb": "征服之战",
    "mythical_ancestor_war": "先祖之仇",
    "azariqa_rebellion_cb": "阿扎里加叛乱",
    "fp3_zanj_rebellion_war": "桑给叛乱",
    "greek_anarchy_cb": "希腊之乱",
    "ep3_hasan_assassin_war": "讨伐阿萨辛",
    # ---- Generic / administrative / nomadic / fp3 ----
    "expansion_cb": "拓土之战",
    "duchy_expansion_cb": "拓郡之战",
    "naval_expansion_cb": "海疆拓土",
    "naval_duchy_expansion_cb": "海疆拓郡",
    "influence_war_cb": "权势之战",
    "imperial_expedition_cb": "帝国远征",
    "dissolve_empire_war": "解体帝国",
    "pax_romana_invasion_war": "罗马和平之征",
    "humiliation_cb": "折辱之战",
    "migration_cb": "举族迁徙",
    "nomadic_war": "游牧之战",
    "mpo_nomad_duchy_invasion_cb": "游牧夺郡",
    "mpo_great_war_of_defiance_cb": "抗命之战",
    "ep3_laamp_peasant_war": "镇压民变",
    "ep3_laamp_apprehend_adventurer_cb": "讨伐冒险者",
    "ep3_laamp_raid_contract_cb": "劫掠之约",
    "ep3_pillaging_foray": "劫掠出征",
    "ep3_roman_empire_border_war": "边境之战",
    "legendary_adventure": "传奇远征",
    "leg_demand_fealty_cb": "索求臣服",
    "fp3_free_house_member_cb": "解救族人",
    "fp3_install_loyalist_cb": "扶立忠臣",
    "fp3_unify_house_cb": "统一宗族",
    "fp3_seljuk_invasion_cb": "塞尔柱入侵",
    "fp3_turkic_invasion_cb": "突厥入侵",
    "crusading_claim_cb": "十字军索取",
    "ireland_laudabiliter_conquest_cb": "敕许征服",
}


# Title gain verbs taken from the memory's `vars.reason`. One table covers feudal
# inheritance / grant / conquest and administrative appointment / transfer alike;
# an unknown reason falls back to the generic ascension / cession words.
TITLE_GAIN_VERBS = {
    # `created` means this person founded the title themselves; the game's own text is
    # `ascended_throne_memory_desc_intro_created` (and `game_concept_created`).
    # Split into three kinds, see TITLE_GAIN_CREATED_VERBS.
    "created": "创建",
    "appointment": "受任",
    "appointment_succession": "受任",
    "inheritance": "承袭",
    "granted": "受封",
    "revoked": "夺得",
    "usurped": "篡得",
    "conquest": "攻取",
    "conquest_claim": "凭宣称夺取",
    "conquest_populist": "借民粹叛乱夺取",
    "conquest_holy_war": "圣战征服",
    "migration": "迁得",
    "swear_fealty": "归附得",
    "faction_demand": "篡夺",
    "independency": "自立",
    "abdication": "继承",
    "leased_out": "租得",
    "negotiated": "议得",
    "stepped_down": "接任",
    "destroyed": "重建",
}


# `created` split three ways, entry point `Facts.created_verb_kind`: `first` = no previous
# holder, `restored` = previous holder of the same house, `founded` = another house at
# hegemon level.
TITLE_GAIN_CREATED_VERBS = {
    "first": "创建",
    "restored": "重建",
    "founded": "开创",   # another house re-founding a hegemon (h_china claiming the mandate)
}


# Conquest reasons read as war deeds rather than as plain seizures, so they phrase the clause
# 从{loser}处{verb} instead of the 自{loser}手中{verb} used by revoked/usurped/conquest. The wording
# follows the game's own title history keys (`title_view_l_simp_chinese.yml:97-100`):
# conquest_history "征服", conquest_holy_war_history "被圣战征服", conquest_claim_history
# "被宣称者征服", conquest_populist "被民粹叛军征服". `rival` is the lead-in heading that clause:
# only a holy war names the creed of the ruler it was fought against, because that creed is what
# makes the war a holy war.
TITLE_GAIN_CAUSE = {
    "conquest_holy_war": ("圣战征服", "他的对手、"),
    "conquest_claim": ("凭宣称夺取", ""),
    "conquest_populist": ("借民粹叛乱夺取", ""),
}


TITLE_LOSS_VERBS = {
    "stepped_down": "卸任",
    "appointment": "调任",
    "appointment_succession": "调任",
    "revoked": "被褫夺",
    "usurped": "被篡",
    "conquest": "失守",
    "conquest_claim": "失守",
    "conquest_populist": "失守",
    "conquest_holy_war": "失守",
    "granted": "转授他人",
    "inheritance": "交出",
    "migration": "迁离",
    "abdication": "退位",
    "faction_demand": "让出",
    "swear_fealty": "归附",
    "destroyed": "毁弃",
}


# Memory type → Chinese ({name} = memory owner, {other} = participant, {title} = title).
MEMORY_TEMPLATES = {
    "became_rivals": "{name}与{other}结仇。",
    "became_grudge": "{name}与{other}结怨。",
    "became_nemesis": "{name}与{other}结为死敌。",
    "stopped_being_rivals": "{name}与{other}化解仇怨。",
    "rival_died": "{name}的仇人{other}去世。",
    "friend_died": "{name}的友人{other}去世。",
    "relative_died": "{name}的亲属{other}去世。",
    "spouse_died": "{name}丧偶，{other}去世。",
    "married": "{name}与{other}成婚。",
    "broke_up_lovers": "{name}与{other}分手。",
    "became_lovers": "{name}与{other}相恋。",
    "had_sex": "{name}与{other}有私情。",
    # Sex between spouses is not written as an illicit affair: within a marriage nothing
    # is illicit.
    "had_sex_spouse": "{name}与{other}同房。",
    # Consensual sex outside marriage (the Carnalitas consensual family); spouses
    # still use `had_sex_spouse`.
    "had_sex_consensual": "{name}与{other}相与。",
    "became_friends": "{name}与{other}结为好友。",
    "became_soulmates": "{name}与{other}结为灵魂伴侣。",
    "became_blood_brother": "{name}与{other}结为血盟兄弟。",
    "imprisoned_other": "{name}囚禁{other}。",
    # The imprisonment memory carries the imprisoner in its participants slot; with no
    # counterpart slot it falls back to the `_no_other` version (facts._mem_sentence).
    "imprisoned": "{name}为{other}所囚。",
    "imprisoned_no_other": "{name}被囚。",
    "released_from_prison_memory": "{name}获释。",
    # Escape memory (participants = the imprisoner).
    "escaped_from_prison_memory": "{name}从{other}的监禁中逃脱。",
    "escaped_from_prison_memory_no_other": "{name}越狱脱身。",
    "lost_title_memory": "{name}让出{title}。",
    "ascended_throne_memory": "{name}获得{title}。",
    "child_born": "{name}添子{other}。",
    "first_born": "{name}得长子{other}。",
    # The premature/stillbirth memories carry the **mother** in participants. The consort
    # word follows the holder's sex and relation (wife/husband; concubines have their own
    # table, facts._consort_word), and when the mother holds the memory herself the
    # `_no_other` version avoids a self-referential "A's wife A".
    "child_premature": "{name}的{rel}{other}流产。",
    "child_premature_no_other": "{name}流产。",
    "child_stillborn": "{name}的{rel}{other}产下死婴。",
    "child_stillborn_no_other": "{name}产下死婴。",
    "twins_born": "{name}得孪生子。",
    # Births are split by the child's sex.
    "child_born_female": "{name}添女{other}。",
    "first_born_female": "{name}得长女{other}。",
    "twins_born_female": "{name}得孪生女。",
    "twins_born_mixed": "{name}得龙凤胎。",
    "passed_child_exam_memory": "{name}童子试及第。",
    "failed_child_exam_memory": "{name}童子试落第。",
    "passed_provincial_exam_memory": "{name}乡试及第。",
    "failed_provincial_exam_memory": "{name}乡试落第。",
    "passed_metropolitan_exam_memory": "{name}会试及第。",
    "passed_palace_exam_memory": "{name}殿试及第。",
    "tortured_memory": "{name}受刑。",
    "torturer_memory": "{name}施刑于人。",
    # Battle outcomes use neutral historiographic words, because game-UI phrasing gets
    # copied verbatim by the model. The offensive/defensive distinction is kept.
    "battle_won_memory": "{name}取胜。",
    "battle_lost_memory": "{name}失利。",
    "offensive_war": "{name}主动开战。",
    "defensive_war": "{name}被迫应战。",
    "war_won": "{name}赢得战争。",
    "war_lost": "{name}战败。",
    "joined_allys_war": "{name}助盟友作战。",
    "witnessed_death_battle": "{name}目击战死。",
    "became_incapable_due_to_battle_concussion": "{name}战伤致残。",
    "completed_hajj_memory": "{name}朝觐归来。",
    "hostage_created_hostage": "{name}为人质。",
    "hostage_created_warden": "{name}看守人质。",
    "hostage_created_home_court": "{name}交出人质。",
    "picked_serenity_aspect_memory": "{name}皈依安详之道。",
    "picked_creation_aspect_memory": "{name}皈依创世之道。",
    "ward_education_completed": "{name}学业有成。",
    "childhood_education_guardian": "{name}被{other}教育。",
    "childhood_education_no_guardian": "{name}独自求学。",
    "completed_rites_of_passage": "{name}完成成人礼。",
    "completed_adult_education": "{name}完成深造。",
    "became_acclaimed": "{name}获拥戴。",
    # Coronation: `witnessed_*` takes the crowned person as its participant, and the
    # title in `held_*` is filled by facts from the primary title on the coronation day
    # (game text `held_a_coronation_memory_desc`).
    "witnessed_a_coronation_memory": "{name}见证{other}的加冕。",
    "witnessed_a_coronation_memory_no_other": "{name}见证加冕。",
    "held_a_coronation_memory": "{name}受{other}加冕为{title}。",
    "held_a_coronation_memory_no_other": "{name}受加冕为{title}。",
    # The remaining coronation-family keys, all positive historiographic templates.
    # The `_no_other` pairs cover a missing participant slot through the
    # `_mem_sentence_body` fallback.
    "crowned_by_hof_memory": "{name}受{other}祝圣，加冕为{title}。",
    "crowned_by_hof_memory_no_other": "{name}受祝圣而加冕为{title}。",
    "coronation_highlighted_memory": "{name}在{other}的加冕礼上领舞。",
    "coronation_highlighted_memory_no_other": "{name}在加冕礼上领舞。",
    "coronation_cultural_acceptance_memory":
        "{name}在{other}的加冕礼上为族人发声，两族由此相知。",
    "coronation_cultural_acceptance_memory_no_other":
        "{name}在加冕礼上为族人发声。",
    "coronation_legitimacy_memory": "{name}出席{other}的加冕礼，获其正统之认。",
    "coronation_legitimacy_memory_no_other": "{name}出席加冕礼，获正统之认。",
    "coronation_friend_memory": "{name}在{other}的加冕礼上许以友谊。",
    "coronation_friend_memory_no_other": "{name}在加冕礼上许以友谊。",
    "coronation_alliance_memory": "{name}在{other}的加冕礼上缔结同盟。",
    "coronation_alliance_memory_no_other": "{name}在加冕礼上缔结同盟。",
    "coronation_hook_memory": "{name}在{other}的加冕礼上得其一诺。",
    "coronation_hook_memory_no_other": "{name}在加冕礼上得其一诺。",
    "coronation_vassal_levies_memory": "{name}在{other}的加冕礼上求得军役之减。",
    "coronation_vassal_levies_memory_no_other": "{name}在加冕礼上求得军役之减。",
    "coronation_vassal_taxes_memory": "{name}在{other}的加冕礼上求得赋税之减。",
    "coronation_vassal_taxes_memory_no_other": "{name}在加冕礼上求得赋税之减。",
    "coronation_claim_memory": "{name}在{other}的加冕礼上获授主张头衔之名。",
    "coronation_claim_memory_no_other": "{name}在加冕礼上获授主张头衔之名。",
    "coronation_faction_discontent_memory": "{name}在{other}的加冕礼上以派系相抗。",
    "coronation_faction_discontent_memory_no_other": "{name}在加冕礼上以派系相抗。",
    "coronation_faction_members_memory": "{name}在{other}的加冕礼上聚党相抗。",
    "coronation_faction_members_memory_no_other": "{name}在加冕礼上聚党相抗。",
    "coronation_magnificence_loss_memory": "{name}在{other}的加冕礼上折其威仪。",
    "coronation_magnificence_loss_memory_no_other": "{name}在加冕礼上折其威仪。",
    "coronation_coup_memory": "{name}的加冕礼为{other}所变。",
    "coronation_coup_memory_no_other": "{name}的加冕礼中途生变。",
    "conquest_oath_memory": "{name}在加冕礼上立下拓土之誓。",
    "reconquest_oath_memory": "{name}在加冕礼上立下复土之誓。",
    "injured_in_crowd_crush_at_coronation_memory":
        "{name}在{other}的加冕礼上遭人群践踏而伤。",
    "injured_in_crowd_crush_at_coronation_memory_no_other":
        "{name}在加冕礼上遭人群践踏而伤。",
    "got_the_city_drunk_memory": "{name}在{other}的加冕宴上使满城尽醉。",
    "got_the_city_drunk_memory_no_other": "{name}在加冕宴上使满城尽醉。",
    "defeated_detractor_in_drinking_contest_memory":
        "{name}在加冕宴的斗酒中胜过{other}。",
    "defeated_detractor_in_drinking_contest_memory_no_other":
        "{name}在加冕宴的斗酒中取胜。",
    "was_caught_cheating_in_drinking_contest_memory":
        "{name}在加冕宴的斗酒中作弊，为{other}发现。",
    "was_caught_cheating_in_drinking_contest_memory_no_other":
        "{name}在加冕宴的斗酒中作弊。",
    # Exile / expulsion from the house: three forms written by one event branch
    # (common/events/dlc/mpo/mpo_nomad_events_1.txt, event .1020).
    "exiled_kin_memory": "{name}放逐其亲属{other}，逐之出族。",
    "exiled_by_kin_memory": "{name}为亲属{other}所放逐，去族而居。",
    "defected_from_kin_memory": "{name}率部众离{other}自立，别为一族。",
    "grand_wedding_completed_guest": "{name}出席大婚。",
    "ignored_assault_memory": "{name}的旅团遇袭，{other}未加援手。",
    "ignored_assault_memory_no_other": "{name}的旅团遇袭。",
    # Successful murder, from the protagonist's view; the mysterious flavour comes
    # from the victim's death record.
    "successful_murder": "{name}谋杀{other}。",
    "saved_from_assault_memory": "{name}自袭击中救下{other}。",
    "stopped_being_friends": "{name}与{other}断绝交谊。",
    "lover_died": "{name}的情人{other}去世。",
    "soulmate_died": "{name}的灵魂伴侣{other}去世。",
    "best_friend_died": "{name}的挚友{other}去世。",
    "nemesis_died": "{name}的死敌{other}去世。",
    "developed_crush": "{name}喜欢上了{other}。",
    "had_a_threesome_memory": "{name}与{other}、{other2}同宿。",
}


# ---------------------------------------------------------------------------
# Game relation-reason wording (data/localization.json `relation_templates`)
# ---------------------------------------------------------------------------
# The reason templates are the game's OWN UI strings, written as terse program phrasing:
# 「[CHARACTER]按照其社会规范勾引了至亲[TARGET]。」 「在结婚之后，[CHARACTER]勾引了[TARGET]。」
# 「[CHARACTER]和[TARGET]发生了令人分心的关系。」 Read as a chronicle sentence they say the
# opposite of what they mean (the doctrine ALLOWS the match), so the keys whose game wording does
# not read as prose are re-worded here.
#
# The markup is the game's own (`[<ROLE>.GetShortUIName|U]`), so rendering still goes through
# `facts._sub_relation_loc`: role mapping, name order, `|U`, possessive handling all unchanged.
# Every template keeps the subject in the first role tag — `_sub_relation_loc(want_subject=True)`
# reads the sentence subject from that position.
#
# 「社会规范」 is the game's term for a faith doctrine (whether near-kin unions are allowed); the
# user's ruling (v125) words it as 「习惯」, and since the sentence is about the doctrine of the
# character's own faith it reads 「本教」 rather than 「其」.
REASON_REWRITE = {
    # Marriage is a state, not a time clause: 「在结婚之后，A勾引了B」 described a wedded couple as
    # an affair. `_corresponding` is the same event seen from the other side (the game stores one
    # key per side of the memory), so both are re-worded; their first tag differs by design.
    "lover_spouse":
        "[CHARACTER.GetShortUIName|U]与[TARGET_CHARACTER.GetShortUIName]再叙情好。",
    "lover_spouse_corresponding":
        "[TARGET_CHARACTER.GetShortUIName|U]与[CHARACTER.GetShortUIName]再叙情好。",
    # Doctrine allows the match (明教圣婚): say what the game means — the faith's custom permits it.
    "lover_close_family_legal":
        "[CHARACTER.GetShortUIName|U]依本教习惯，与至亲[TARGET_CHARACTER.GetShortUIName]结为情人。",
    "lover_close_family_legal_corresponding":
        "[TARGET_CHARACTER.GetShortUIName|U]依本教习惯，与至亲[CHARACTER.GetShortUIName]结为情人。",
    # Doctrine forbids it: one plain word instead of 「违反社会规范」.
    "lover_close_family":
        "[CHARACTER.GetShortUIName|U]有违本教习惯，与至亲[TARGET_CHARACTER.GetShortUIName]私通。",
    "lover_close_family_corresponding":
        "[TARGET_CHARACTER.GetShortUIName|U]有违本教习惯，与至亲[CHARACTER.GetShortUIName]私通。",
    # 「发生了令人分心的关系」 names no act at all.
    "lover_distracting_sex":
        "[CHARACTER.GetShortUIName|U]与[TARGET_CHARACTER.GetShortUIName]一度缠绵，分了心神。",
}


# ---------------------------------------------------------------------------
# Carnalitas sex-memory family (had_sex_*) wording
# ---------------------------------------------------------------------------
# Type keys are generated by the mod from sex × role × position × ejaculation target ×
# consent (common/scripted_effects/carn_had_sex_memory_effect.txt, 24 keys), so the fact
# layer takes "who did what to whom, in what position, with what degree of consent".
#
# Only the forced and half-willing families are recorded (`_noncon` / `_dubcon`);
# `_consensual` goes through `MEMORY_TEMPLATES` instead, i.e. consensual sex does not reach
# the fact layer, except for the disease case noted below.
#
# Direction: `giving_player` in the type name is the actor and `receiving_player` the victim,
# regardless of sex; `_mem_sentence` resolves the holder's side via `_actor_of_sex_mem()` and
# then picks the pattern here. Position words come from the mod keys (one act word per
# vaginal/anal/oral key); a woman acting in the forced tier gets the reverse-rape pattern,
# and the ejaculation target (cum_inside/outside) never reaches the fact layer.
SEX_MEM_WORDING = {
    # Actor's view: {name} = holder (actor), {other} = victim.
    "actor_noncon": {
        "vaginal": "{name}强迫{other}性交。",
        "anal": "{name}强迫{other}肛交。",
        "oral": "{name}强迫{other}口交。",
        "base": "{name}强迫{other}性交。",
    },
    # The game flag `dubcon` means the other party is reluctant without being forced
    # (the mod's own Chinese text means "half-willing"); the scale stays consensual
    # (bedchamber / consensual partner) < half-willing < forced (`noncon`).
    "actor_dubcon": {
        "vaginal": "{name}半推半就，与{other}性交。",
        "anal": "{name}半推半就，与{other}肛交。",
        "oral": "{name}半推半就，与{other}口交。",
        "base": "{name}半推半就，与{other}性交。",
    },
    # Victim's view: {name} = holder (victim), {other} = actor.
    "victim_noncon": {
        "vaginal": "{name}被{other}强迫性交。",
        "anal": "{name}被{other}强迫肛交。",
        "oral": "{name}被{other}强迫口交。",
        "base": "{name}被{other}强迫性交。",
    },
    "victim_dubcon": {
        "vaginal": "{name}半推半就，与{other}性交。",
        "anal": "{name}半推半就，与{other}肛交。",
        "oral": "{name}半推半就，与{other}口交。",
        "base": "{name}半推半就，与{other}性交。",
    },
    # Reverse-rape forced tier for a female actor (her sex is decided from the save,
    # see facts._sex_mem_sentence).
    "actor_reverse_noncon": {
        "vaginal": "{name}逆强奸{other}，行阴道性交。",
        "anal": "{name}逆强奸{other}，行肛交。",
        "base": "{name}逆强奸{other}。",
    },
    # Merged lines for repeated acts by one actor or against one victim.
    "group_actor": "{name}对{names}共{n}次行强迫之事。",
    "group_victim": "{name}为{names}共{n}次所强迫。",
}

# The one consensual case that is recorded: when a venereal disease is transmitted, a
# sentence naming who infected whom follows the act. The wording carries no direction —
# the mod writes one memory per side and `_timeline`'s pair dedup keeps one.
SEX_MEM_CONSENSUAL = {
    "vaginal": "{name}与{other}性交。",
    "anal": "{name}与{other}行肛交。",
    "oral": "{name}与{other}行口交。",
    "base": "{name}与{other}性交。",
}
SEX_MEM_WORDING["actor_consensual"] = SEX_MEM_CONSENSUAL
SEX_MEM_WORDING["victim_consensual"] = SEX_MEM_CONSENSUAL


# Secret topic phrases: the `type` of save `secrets.secrets` → Chinese phrase. The type
# localization (`L.loc(table, type)`) is only a noun (cheat, witch, non-believer) while the
# prompt needs a narratable phrase, hence a template per type; an unknown type falls back
# to the localized type name.
SECRET_TOPICS = {
    "secret_murder": "谋杀{target}",
    "secret_murder_attempt": "谋杀{target}未遂",
    "secret_exam_cheater": "科举舞弊",
    "secret_lover": "与{target}私通",
    "secret_deviant": "性情怪僻",
    "secret_non_believer": "不信神明",
    "secret_crypto_religionist": "暗奉异教",
    "secret_witch": "暗行巫术",
    "secret_embezzler": "侵吞库银",
    "secret_siphoned_treasury": "挪用国库",
    # The game's own description (`dlc/gdp/gdp_interactions_l_simp_chinese.yml`):
    # 以隐藏的[interest|E]借给[TARGET_CHARACTER.GetShortUIName][gold|E] — the noun type name
    # alone ("伪装的有息贷") does not say who received the money.
    "secret_disguised_usury": "以隐藏的利息借给了{target}金钱",
    # Lineage secrets name the child involved and the biological father, so the household
    # and secret boards can connect "the protagonist's daughter married the protagonist's
    # own illegitimate son" (facts.secret_topic passes {father}; an undetermined father
    # falls back to the shorter SECRET_TOPICS_NO_FATHER form).
    "secret_unmarried_illegitimate_child":
        "所出{target}血脉存疑，亲生父亲为{father}",
    "secret_disputed_heritage": "所生{target}血统有争，亲生父亲为{father}",
    # Incest uses a natural verb form; with no determinable counterpart it falls back
    # to the short incest topic in SECRET_TOPICS_NO_TARGET.
    "secret_incest": "与{target}乱伦",
    "secret_homosexual": "断袖",
    "secret_cannibal": "食人",
    "secret_coup_plotter": "谋逆",
    "secret_adultery": "通奸",
}


# Short forms for templates that need a target the save does not supply.
SECRET_TOPICS_NO_TARGET = {
    "secret_murder": "谋害人命",
    "secret_murder_attempt": "行刺未遂",
    "secret_lover": "与人私通",
    "secret_incest": "乱伦",
}

# Lineage secrets with no determinable biological father (that slot is left out).
SECRET_TOPICS_NO_FATHER = {
    "secret_unmarried_illegitimate_child": "所出{target}血脉存疑",
    "secret_disputed_heritage": "所生{target}血统有争",
}

# Predicate-type secret topics: the topic is already a verb phrase (an affair, a killing, a
# witch's rite), so the "{owner} has a secret: {topic}" frame would read badly and these are
# used directly as the predicate. Noun-type topics (exam cheating, disputed lineage,
# same-sex relations…) keep the "has a secret" frame, which they need.
SECRET_PREDICATE_TYPES = frozenset({
    "secret_lover", "secret_incest", "secret_murder", "secret_murder_attempt",
    "secret_witch", "secret_embezzler", "secret_siphoned_treasury",
    "secret_adultery", "secret_coup_plotter", "secret_cannibal",
    # The exam-cheating topic is itself a complete predicate phrase (it names the exam
    # and the cheating act), so it belongs in this set too.
    "secret_exam_cheater",
})


def secret_topic_is_predicate(tp):
    """Whether this secret topic can stand as the predicate itself."""
    return str(tp or "") in SECRET_PREDICATE_TYPES


# Action-type death causes → agent patterns (raw reason key → verb). With a
# killer/executor/opponent on record the agent goes straight into the sentence instead of a
# separate "the killer was…" tail; battlefield, accident and illness deaths name no one.
# This is the insider wording (assassin board), not what the world saw: the public version
# of `death_mysterious` is the game's mysterious-death text, and naming the killer depends on
# the save flag `dead_data.killer_known` (facts.Facts.killer_is_public).
DEATH_KILLER_VERB = {  # agent = the killer, worded in the passive
    "death_murder": "谋杀",
    "death_murder_known": "谋杀",
    "death_mysterious": "秘密谋杀",
    "death_assassination": "暗杀",
    "death_poison": "毒杀",
    "death_plotting": "谋害",
    "death_court_intrigue": "谋害",
    "death_strangled_with_own_intestines": "绞杀",
    "death_smothered_by_downy_robe": "闷杀",
    "death_skull_cracked_open": "打死",
    "death_beaten": "打死",
    "death_cloven_in_half": "劈杀",
    "death_heart_ripped_out": "剖心",
    "death_chopped_to_pieces": "砍成碎块",
    "death_viciously_dismembered": "碎尸",
    "death_ripped_apart_limb_by_limb": "分尸",
    "death_decapitated": "斩首",
    "death_ritually_hung": "缢杀",
    "death_sacrificed_to_gods": "献祭",
    "death_sacrificed_to_ancestor": "献祭",
    "death_burned": "烧死",
    "death_burned_by_mob": "烧死",
}


DEATH_EXECUTOR_VERB = {  # agent = the executor, worded in the passive
    "death_execution": "处决",
    "death_punishment": "处决",
    "death_hostage_execution": "处决",
    "death_execution_blood_eagle": "处决",
    "death_crucified": "钉上十字架",
    "death_crucified_by_mob": "钉上十字架",
    "death_burned_witch": "烧死在火刑柱上",
}


DEATH_OPPONENT_VERB = {  # agent = the opponent; "died duelling with X"
    "death_duel": "决斗",
    "death_fight": "斗殴",
    "death_fight_killer": "斗殴",
    "death_contest_duel_accident": "决斗",
    "death_contest_wrestling_accident": "角力",
}


DEATH_AGENT_TAIL = {  # causes that carry their own manner; the agent gets its own clause
    "death_head_ripped_off": "凶手",   # e.g. head ripped off, the killer being XXX
    "death_eradicated": "行刑者",      # e.g. executed with the whole house, the executor being XXX
}


# Execution methods: the save does not record which one the executor chose (the victim's
# reason key is always `death_execution`). Available methods are approximated from the
# executor's state in the biography's melt/cache using the `send_option` conditions of
# `execute_prisoner_interaction` (common/character_interactions/00_prison_interactions.txt),
# then one is picked by a stable hash of (executor, victim, death date), so executions vary
# while a re-run does not drift. Order is the game UI order.
EXECUTION_OPTIONS = (
    ("beheaded",   "斩首"),                     # EXECUTION_BEHEADED
    ("devour",     "砍头后吃掉"),               # EXECUTION_DEVOUR
    ("burned",     "烧死"),                     # EXECUTION_BURNED
    ("sacrifice",  "献祭给神灵"),               # EXECUTION_SACRIFICE
    ("kennel",     "处以犬决"),                 # EXECUTION_KENNEL
    ("provisions", "做成神秘的肉充作口粮"),     # EXECUTION_PROVISIONS
)

# House purge only; not part of the EXECUTION_OPTIONS random pool.
EXECUTION_PURGE = ("purge", "连坐处死")
# Bone-proven eating: the mod's `devour_single_character_effect` sets
# `death = { reason = death_execution }` without going through the execution interaction,
# but shares the reason key and so fell into the random pool above. Every victim leaves a
# bone object named after him (`devour_bone_visual`, its recipient at creation being the
# eater), so the method is proven by the save.
EXECUTION_DEVOUR_BONE = ("devour_bone", "吃掉")

EXECUTION_ORDER = {k: i for i, (k, _v) in enumerate(EXECUTION_OPTIONS)}


# Overview stat labels (memory type → label; death records use another table). Only
# dramatically meaningful types are counted, so the overview block can state its counts
# directly (rivalries this decade, murders, bereavements, …).
STATS_LABEL = {
    "became_rivals": "结仇", "became_grudge": "结怨", "became_nemesis": "结为死敌",
    "child_born": "添丁", "first_born": "添丁", "twins_born": "添丁",
    "child_premature": "夭折", "child_stillborn": "夭折",
    "successful_murder": "谋杀",
    "had_sex": "私通", "became_lovers": "私通",
    # Spousal intimacy has its own tier; the overview does not count it as an affair.
    "had_sex_spouse": "夫妻之情", "became_lovers_spouse": "夫妻之情",
    "relative_died": "丧亲", "spouse_died": "丧偶", "friend_died": "丧友",
    "rival_died": "仇人死亡",
    "married": "成婚", "broke_up_lovers": "分手",
    "imprisoned": "被囚", "imprisoned_other": "囚禁他人",
    # Escape is its own tier: unlike imprisonment it is a voluntary break-out.
    "escaped_from_prison_memory": "越狱",
    "offensive_war": "开战", "defensive_war": "应战",
    "war_won": "获胜", "war_lost": "战败",
    "battle_won_memory": "取胜", "battle_lost_memory": "失利",
    "faith_changed": "改信",
    # Only three coronation keys are counted; counting every `witnessed_*` would blow
    # the overview up.
    "held_a_coronation_memory": "受冕",
    "crowned_by_hof_memory": "受冕",
    "witnessed_a_coronation_memory": "见证加冕",
}


DEATH_STAT_LABEL = {
    "谋害人命": "谋杀", "丧亲之恸": "丧亲", "丧偶之痛": "丧偶",
    "丧友之恸": "丧友", "仇人死亡": "仇人死亡",
}

# Trait category words: `category` in game `common/traits/*.txt` → Chinese. The empty
# key covers innate traits the game gives no category (beauty_*/intellect_*/physique_*/dwarf…).
TRAIT_GROUP_WORDS = {
    "personality": "性情", "education": "才具", "lifestyle": "阅历",
    "commander": "将略", "fame": "名声", "health": "体况",
    "childhood": "幼性", "court_type": "宫廷", "": "禀赋",
}


def hook_type_kept(tp):
    """Whether a hook type reaches the fact layer: whitelist, plus any `strong_` type
    that is not a generic favor (see FACT_WORDING["hook_keep_exact"])."""
    t = str(tp or "")
    if not t:
        return False
    if t in FACT_WORDING["hook_keep_ignore"]:
        return False
    if t in FACT_WORDING["hook_keep_exact"]:
        return True
    for frag in FACT_WORDING["hook_keep_drop_fragments"]:
        if frag in t:
            return False
    return t.startswith("strong_")


# Two data sources for release reasons; `cache_lib._latch_prison_manners` latches them per
# archive and `facts.Facts.release_manner` reads them back (the key sets of its
# `_PRISON_MANNER_MODS` / `_PRISON_KIND_WORD` must match the tables here).
# ① release opinion modifiers: the save carries `start_date` to the day, decaying over 10
#    years and vanishing with the holder's death;
# ② ransom/favor hooks: outside the `hook_type_kept` whitelist (so they never reach the
#    secret board), used only for the release reason; expiry = creation date + 10 years.
PRISON_MANNER_OPINION_MODS = frozenset({
    "released_from_prison", "merciful_opinion", "ransomed_from_prison",
    "demanded_my_conversion_opinion", "compelled_me_to_convert_opinion",
    "demanded_hook", "demanded_claim_renouncement", "banished_me",
    "demanded_recruitment", "demanded_taking_vows",
})
PRISON_MANNER_HOOK_TYPES = frozenset({"favor_hook", "indebted_hook"})
