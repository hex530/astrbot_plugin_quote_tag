# -*- coding: utf-8 -*-
"""
tag_engine
==========
纯逻辑层：把 LLM 输出的文本解析成「干净文本 + 一份执行计划」。

这一层刻意不 import 任何 astrbot 的东西，所以可以脱离 AstrBot 单独跑测试
(见 self_check.py)。真正把计划变成消息组件、调协议端 API 的活儿在 main.py。

设计要点
--------
1. 括号容错。模型经常把 〔〕 写成 []、【】、()，冒号写成半角 :，
   所以正则里所有括号和冒号都是字符集，不是固定字符。
2. 顺序敏感。「表情包」是「表情」的前缀，必须先扫表情包再扫表情，
   否则 〔表情包:开心〕 会被表情标签吃掉一半。face 那条额外加了
   (?!包) 负向断言双重保险。
3. 一次扫描收集所有标签，记录每个标签在原文里的位置，
   这样上层可以知道「表情包是出现在文字前面还是后面」。
4. 不认识的标签名(比如模型瞎编一个表情包名)不报错、不外泄，
   记进 misses 里让 WebUI 能看到，正文里该标签直接删掉。
"""

import re
from difflib import get_close_matches

# ============================================================
# 括号 / 分隔符容错
# ============================================================

# 严格模式只认全角方头括号，宽松模式额外认 []【】()
_OPEN_STRICT = r"〔"
_CLOSE_STRICT = r"〕"
_OPEN_LOOSE = r"[〔\[【（(]"
_CLOSE_LOOSE = r"[〕\]】）)]"
_SEP = r"\s*[:：]\s*"

# 参数里不允许出现的字符(否则会跨过闭合括号一路吃下去)
_ARG_BODY = r"[^\s〕\]】）)：:]+"
_ARG_TAIL = r"[^\s〕\]】]+"  # 最后一个参数可以含冒号、括号（表情包清单会写成 名字(描述)）


def _build(keywords, argc, loose):
    """按关键词列表生成一条标签正则。argc=1 或 2，argc=0 表示参数可选。"""
    op = _OPEN_LOOSE if loose else _OPEN_STRICT
    cl = _CLOSE_LOOSE if loose else _CLOSE_STRICT
    kw = "|".join(keywords)
    if argc == 0:
        body = rf"(?:{kw})(?:{_SEP}({_ARG_TAIL}))?"
    elif argc == 1:
        body = rf"(?:{kw}){_SEP}({_ARG_TAIL})"
    else:
        body = rf"(?:{kw}){_SEP}({_ARG_BODY}){_SEP}({_ARG_TAIL})"
    return re.compile(rf"{op}\s*(?:{body})\s*{cl}")
# key -> (关键词, 参数个数)。列表顺序 = 扫描顺序，别随便调。
TAG_DEFS = [
    ("quote", (["引用", "回复", "quote", "reply"], 1)),
    # 表情包必须排在 face 前面
    ("sticker", (["表情包", "贴图", "sticker", "meme"], 1)),
    ("react", (["贴表情", "贴", "回应", "react", "reaction"], 2)),
    ("face", ([r"表情(?!包)", "face", "emoji"], 1)),
    ("at", (["艾特", "at", "@"], 1)),
    ("poke", (["戳一戳", "戳", "poke"], 1)),
    # 小玩法：骰子（参数可选：2d6 表达式；空=掷单个 1d6）/ 猜拳（参数可选：空=邀请，石头/剪刀/布=出拳）
    ("dice", (["骰子", "掷骰", "掷色子", "丢骰子", "dice", "roll"], 0)),
    ("rps", (["猜拳", "石头剪刀布", "剪刀石头布", "rps"], 0)),
]

_PATTERNS = {
    True: {k: _build(v[0], v[1], True) for k, v in TAG_DEFS},
    False: {k: _build(v[0], v[1], False) for k, v in TAG_DEFS},
}

ALL_TAG_KEYS = [k for k, _ in TAG_DEFS]


# ============================================================
# QQ 系统表情：名字 -> emoji 字符 / 名字 -> QQ face id
# ============================================================

# emoji 模式用这张表，直接把标签替换成 unicode 字符，保持在句子原位，
# 所有平台都能显示，零风险。
DEFAULT_EMOJI_MAP = {
    "微笑": "😊", "笑": "😄", "大笑": "😄", "笑哭": "😂", "破防": "😭",
    "哭": "😭", "大哭": "😭", "流泪": "😢", "委屈": "🥺", "可怜": "🥺",
    "生气": "😠", "发怒": "😡", "害羞": "☺️", "得意": "😏", "坏笑": "😏",
    "无语": "😑", "白眼": "🙄", "翻白眼": "🙄", "惊讶": "😲", "震惊": "😲",
    "惊恐": "😱", "冷汗": "😅", "尴尬": "😅", "汗": "💦", "睡": "😴",
    "困": "😪", "晕": "😵", "吐": "😖", "调皮": "😜", "眨眼": "😉",
    "亲亲": "😘", "飞吻": "😘", "爱心": "❤️", "心碎": "💔", "赞": "👍",
    "点赞": "👍", "踩": "👎", "鼓掌": "👏", "握手": "🤝", "胜利": "✌️",
    "抱抱": "🤗", "拥抱": "🤗", "玫瑰": "🌹", "蛋糕": "🎂", "咖啡": "☕",
    "西瓜": "🍉", "太阳": "☀️", "月亮": "🌙", "猪头": "🐷", "doge": "🐶",
    "思考": "🤔", "疑问": "❓", "嘘": "🤫", "酷": "😎", "撒花": "🎉",
    "庆祝": "🎉", "摸头": "🫳", "祈祷": "🙏", "拜托": "🙏", "眼睛": "👀",
}

# component 模式 / 贴表情回应用这张表。QQ 表情 ID 是协议端约定，
# 这里只放常见且稳定的一批；不够的话在 WebUI 的自定义映射里补。
DEFAULT_FACE_ID_MAP = {
    "惊讶": 0, "撇嘴": 1, "色": 2, "发呆": 3, "得意": 4, "流泪": 5,
    "害羞": 6, "闭嘴": 7, "睡": 8, "大哭": 9, "尴尬": 10, "发怒": 11,
    "调皮": 12, "呲牙": 13, "微笑": 14, "难过": 15, "酷": 16, "抓狂": 18,
    "吐": 19, "偷笑": 20, "可爱": 21, "白眼": 22, "傲慢": 23, "饥饿": 24,
    "困": 25, "惊恐": 26, "流汗": 27, "憨笑": 28, "悠闲": 29, "奋斗": 30,
    "疑问": 32, "嘘": 33, "晕": 34, "衰": 36, "骷髅": 37, "敲打": 38,
    "再见": 39, "发抖": 41, "爱情": 42, "跳跳": 43, "猪头": 46, "拥抱": 49,
    "蛋糕": 53, "便便": 59, "咖啡": 60, "玫瑰": 63, "凋谢": 64, "爱心": 66,
    "心碎": 67, "太阳": 74, "月亮": 75, "赞": 76, "踩": 77, "握手": 78,
    "胜利": 79, "飞吻": 85, "西瓜": 89, "冷汗": 96, "擦汗": 97, "抠鼻": 98,
    "鼓掌": 99, "坏笑": 101, "左哼哼": 102, "右哼哼": 103, "哈欠": 104,
    "鄙视": 105, "委屈": 106, "快哭了": 107, "阴险": 108, "亲亲": 109,
    "可怜": 111, "眨眼睛": 172, "泪奔": 173, "无奈": 174, "卖萌": 175,
    "喷血": 177, "斜眼笑": 178, "doge": 179, "惊喜": 180, "笑哭": 182,
    "托脸": 212,
}


# ============================================================
# 解析结果
# ============================================================

class ParseResult:
    """
    text        清洗后的正文(所有标签已删除)
    reply_id    要引用的 message_id，没有就是 None
    ats         要 @ 的用户 id 列表，按出现顺序
    stickers    表情包命中列表 [{"name","path","pos"}]，pos 是标签在原文里的字符位置
    faces       QQ 表情命中列表 [{"name","id"}]，仅 component 模式下有值
    reactions   表情回应列表 [{"message_id","emoji_id","name"}]
    pokes       戳一戳目标用户 id 列表
    dice        骰子表达式列表，如 ["2d6", "20"]
    rps         猜拳参数列表（空串=邀请，石头/剪刀/布=用户出拳）
    hits        本次识别到的标签统计 {tag_key: 次数}
    misses      识别到标签但解析不出目标 [{"tag","raw","reason"}]，给 WebUI 排查用
    """

    __slots__ = ("text", "reply_id", "replies", "segments", "ats", "stickers", "faces",
                 "reactions", "pokes", "dice", "rps", "hits", "misses")

    def __init__(self):
        self.text = ""
        self.reply_id = None
        self.replies = []
        self.segments = []
        self.ats = []
        self.stickers = []
        self.faces = []
        self.reactions = []
        self.pokes = []
        self.dice = []
        self.rps = []
        self.hits = {}
        self.misses = []

    @property
    def touched(self):
        """这次到底有没有解析出任何东西"""
        return bool(self.reply_id or self.replies or self.ats or self.stickers or self.faces
                    or self.reactions or self.pokes or self.dice or self.rps)

    def to_dict(self):
        return {
            "text": self.text,
            "reply_id": self.reply_id,
            "replies": list(self.replies),
            "segments": list(self.segments),
            "ats": list(self.ats),
            "stickers": [{"name": s["name"]} for s in self.stickers],
            "faces": list(self.faces),
            "reactions": list(self.reactions),
            "pokes": list(self.pokes),
            "dice": list(self.dice),
            "rps": list(self.rps),
            "hits": dict(self.hits),
            "misses": list(self.misses),
        }


# ============================================================
# 主解析函数
# ============================================================

_PH_RE = re.compile("@@QTQ([0-9]+)@@")


def _split_by_placeholders(text, replies):
    """按引用占位符切段：引用标记它后面的文字"""
    segs = []
    pos = 0
    pending = None
    for m in _PH_RE.finditer(text):
        idx = int(m.group(1))
        chunk = text[pos:m.start()]
        if pending is not None or chunk.strip():
            segs.append({"reply_id": pending, "text": chunk})
        pending = replies[idx]["id"] if 0 <= idx < len(replies) else None
        pos = m.end()
    tail = text[pos:]
    if pending is not None or tail.strip():
        segs.append({"reply_id": pending, "text": tail})
    return segs


_REPLY_ALIAS_RE = re.compile(r"\[\s*reply\s*[:\uff1a]\s*([^\]]+?)\s*\]", re.IGNORECASE)
_LEAD_FENCE_RE = re.compile(r"^\s*`{3,}[ \t]*")
_TRAIL_FENCE_RE = re.compile(r"[ \t]*`{3,}\s*$")
_Q_OPEN = chr(0x3014) + chr(0x5f15) + chr(0x7528) + ":"
_Q_CLOSE = chr(0x3015)


def _normalize_llm_text(text):
    text = _REPLY_ALIAS_RE.sub(lambda m: _Q_OPEN + m.group(1) + _Q_CLOSE, text)
    text = _LEAD_FENCE_RE.sub("", text)
    text = _TRAIL_FENCE_RE.sub("", text)
    return text


def parse(raw_text, ctx, opts=None):
    """
    raw_text : LLM 原始输出
    ctx      : {
        "seq_to_msg_id": {int: str},     # 序号 -> 真实 message_id
        "seq_to_user_id": {int: str},    # 序号 -> 发送者 id
        "resolve_sticker": callable|None,# name -> {"name","path"} 或 None
        "emoji_map": dict,               # 名字 -> unicode 字符
        "face_id_map": dict,             # 名字 -> QQ face id
    }
    opts     : {
        "enabled": {tag_key: bool},
        "loose_brackets": bool,
        "face_mode": "emoji" | "component",
        "sticker_max": int,
    }
    """
    opts = opts or {}
    enabled = opts.get("enabled") or {k: True for k in ALL_TAG_KEYS}
    loose = bool(opts.get("loose_brackets", True))
    face_mode = opts.get("face_mode", "emoji")
    sticker_max = int(opts.get("sticker_max", 1) or 1)

    pats = _PATTERNS[loose]
    seq_msg = ctx.get("seq_to_msg_id") or {}
    seq_user = ctx.get("seq_to_user_id") or {}
    resolve_sticker = ctx.get("resolve_sticker")
    emoji_map = ctx.get("emoji_map") or DEFAULT_EMOJI_MAP
    face_id_map = ctx.get("face_id_map") or DEFAULT_FACE_ID_MAP

    res = ParseResult()
    text = raw_text or ""
    text = _normalize_llm_text(text)

    def _bump(key):
        res.hits[key] = res.hits.get(key, 0) + 1

    def _miss(tag, raw, reason):
        res.misses.append({"tag": tag, "raw": raw, "reason": reason})

    def _seq(s):
        try:
            return int(str(s).strip().lstrip("#"))
        except (TypeError, ValueError):
            return None

    # ---- quote：全局只保留一个，多写了只认第一个 ----
    if enabled.get("quote", True):
        def _sub_quote(m):
            _bump("quote")
            n = _seq(m.group(1))
            if n is None:
                _miss("quote", m.group(0), "序号不是数字")
            elif n not in seq_msg:
                _miss("quote", m.group(0), "序号不在本轮可引用范围内")
            else:
                _qi = len(res.replies)
                res.replies.append({"id": seq_msg[n], "seq": n})
                if res.reply_id is None:
                    res.reply_id = seq_msg[n]
                return "@@QTQ%d@@" % _qi
            return ""
        text = pats["quote"].sub(_sub_quote, text)

    # ---- sticker：必须在 face 之前 ----
    if enabled.get("sticker", True):
        def _sub_sticker(m):
            _bump("sticker")
            name = m.group(1).strip()
            if len(res.stickers) >= sticker_max:
                _miss("sticker", m.group(0), f"单条消息最多 {sticker_max} 个表情包")
                return ""
            hit = resolve_sticker(name) if resolve_sticker else None
            if not hit:
                _miss("sticker", m.group(0), f"表情包库里没有「{name}」")
                return ""
            res.stickers.append({"name": hit["name"], "path": hit["path"],
                                 "pos": m.start()})
            return ""
        text = pats["sticker"].sub(_sub_sticker, text)

    # ---- react（贴表情回应）----
    if enabled.get("react", True):
        def _sub_react(m):
            _bump("react")
            n = _seq(m.group(1))
            name = m.group(2).strip()
            if n is None or n not in seq_msg:
                _miss("react", m.group(0), "序号不在本轮可引用范围内")
                return ""
            fid = _lookup_face_id(name, face_id_map)
            if fid is None:
                _miss("react", m.group(0), f"没有「{name}」对应的 QQ 表情 ID")
                return ""
            res.reactions.append({"message_id": seq_msg[n],
                                  "emoji_id": str(fid), "name": name})
            return ""
        text = pats["react"].sub(_sub_react, text)

    # ---- face ----
    if enabled.get("face", True):
        def _sub_face(m):
            _bump("face")
            name = m.group(1).strip()
            if face_mode == "component":
                fid = _lookup_face_id(name, face_id_map)
                if fid is None:
                    _miss("face", m.group(0), f"没有「{name}」对应的 QQ 表情 ID")
                    return ""
                res.faces.append({"name": name, "id": int(fid)})
                return ""
            # emoji 模式：原地替换成字符，保持在句子里的位置
            ch = emoji_map.get(name) or emoji_map.get(name.lower())
            if not ch:
                _miss("face", m.group(0), f"没有「{name}」对应的 emoji")
                return ""
            return ch
        text = pats["face"].sub(_sub_face, text)

    # ---- at ----
    if enabled.get("at", True):
        def _sub_at(m):
            _bump("at")
            n = _seq(m.group(1))
            if n is None or n not in seq_user:
                _miss("at", m.group(0), "序号不在本轮可引用范围内")
                return ""
            uid = str(seq_user[n])
            if uid not in res.ats:
                res.ats.append(uid)
            return ""
        text = pats["at"].sub(_sub_at, text)

    # ---- poke ----
    if enabled.get("poke", False):
        def _sub_poke(m):
            _bump("poke")
            n = _seq(m.group(1))
            if n is None or n not in seq_user:
                _miss("poke", m.group(0), "序号不在本轮可引用范围内")
                return ""
            uid = str(seq_user[n])
            if uid not in res.pokes:
                res.pokes.append(uid)
            return ""
        text = pats["poke"].sub(_sub_poke, text)

    # ---- dice（小玩法：骰子，参数是表达式，如 2d6 / 20 / 1）----
    if enabled.get("dice", True):
        def _sub_dice(m):
            _bump("dice")
            expr = (m.group(1) or "").strip()
            if not expr:
                _miss("dice", m.group(0), "骰子表达式为空")
                return ""
            res.dice.append(expr)
            return ""
        text = pats["dice"].sub(_sub_dice, text)

    # ---- rps（小玩法：猜拳，参数可选：空=邀请，石头/剪刀/布=出拳）----
    if enabled.get("rps", True):
        def _sub_rps(m):
            _bump("rps")
            res.rps.append((m.group(1) or "").strip())
            return ""
        text = pats["rps"].sub(_sub_rps, text)

    if res.replies and _PH_RE.search(text):
        res.segments = _split_by_placeholders(text, res.replies)
        text = _PH_RE.sub("", text)

    res.text = _tidy(text)
    return res


def _lookup_face_id(name, face_id_map):
    """名字或纯数字都能查到 QQ 表情 ID"""
    name = (name or "").strip()
    if not name:
        return None
    if name.isdigit():
        return int(name)
    if name in face_id_map:
        return face_id_map[name]
    low = name.lower()
    for k, v in face_id_map.items():
        if k.lower() == low:
            return v
    return None


_MULTI_BLANK = re.compile(r"[ \t]{2,}")
_MULTI_NL = re.compile(r"\n{3,}")


def _tidy(text):
    """删掉标签之后留下的空行和多余空格"""
    text = _MULTI_BLANK.sub(" ", text)
    lines = [ln.rstrip() for ln in text.split("\n")]
    text = "\n".join(lines)
    text = _MULTI_NL.sub("\n\n", text)
    return text.strip()


# ============================================================
# 表情包名字匹配(给 sticker_store 用，放这里方便单测)
# ============================================================

def match_name(query, candidates, fuzzy=True, cutoff=0.6):
    """
    candidates: {规范名: [别名...]}
    返回规范名或 None。依次尝试：精确 -> 忽略大小写空格 -> 别名 -> 模糊。
    """
    if not query:
        return None
    q = query.strip()
    if q in candidates:
        return q

    def norm(s):
        return re.sub(r"[\s_\-]+", "", s).lower()

    nq = norm(q)
    flat = {}
    for canon, aliases in candidates.items():
        flat.setdefault(norm(canon), canon)
        for a in aliases or []:
            flat.setdefault(norm(a), canon)
    if nq in flat:
        return flat[nq]
    if fuzzy:
        hit = get_close_matches(nq, list(flat.keys()), n=1, cutoff=cutoff)
        if hit:
            return flat[hit[0]]
    return None
