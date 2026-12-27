# -*- coding: utf-8 -*-
"""
astrbot_plugin_quote_tag
========================
让 LLM 靠「输出特定标签」来完成引用回复、发表情包、@人、贴表情回应、戳一戳，
全程不占用一次工具调用(function calling)。

为什么不用工具
--------------
工具调用要求模型走 tool_use 分支，很多模型/中转站上不稳定甚至直接不支持，
而且每次调用都要多跑一轮请求。标签方案是纯文本进、纯文本出：模型只要在
正常回复里顺手写一个 〔表情包:无语〕，插件就在发送前把它换成真实的图片。
对模型的要求低到几乎为零，任何能跟着提示词写字的模型都能用。

流程
----
1. on_message           给每个会话维护「最近消息缓冲区」(序号 -> message_id / 发送者)
2. on_llm_request       注入编号消息列表 + 标签规则 + 可用表情包清单
3. on_llm_response      解析并清洗标签，得到一份「执行计划」(在分段引擎之前完成)
4. on_decorating_result 按计划往消息链里塞 Reply / At / Image / Face
5. after_message_sent   执行需要调协议端 API 的部分(贴表情回应、戳一戳、单独发表情包)

支持的标签
----------
    〔引用:3〕        引用回复第 3 条消息
    〔表情包:无语〕   发本地表情包库里的「无语」
    〔表情:笑哭〕     插入一个小表情(默认原地替换成 emoji 字符)
    〔艾特:3〕        @第 3 条消息的发送者
    〔贴:3:赞〕       给第 3 条消息贴一个表情回应
    〔戳:3〕          戳一戳第 3 条消息的发送者

括号写成 []、【】、() 也认，冒号半角全角都认(可在配置里关掉这个容错)。

WebUI
-----
插件卡片里点进详情页 -> 「标签控制台」，可以开关标签、改提示词、上传/管理
表情包、预览本轮会注入的提示词原文、看最近几次标签解析记录、贴文本试解析。
"""

import asyncio
import base64
import json
import os
import random
import re
import time
from collections import defaultdict, deque

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, register
import astrbot.api.message_components as Comp

try:
    from astrbot.core.agent.message import TextPart
except Exception:  # pragma: no cover - 老版本没有这个类
    TextPart = None

try:
    from .tag_engine import (ALL_TAG_KEYS, DEFAULT_EMOJI_MAP,
                             DEFAULT_FACE_ID_MAP, parse)
    from .sticker_store import StickerStore
except ImportError:  # pragma: no cover
    from tag_engine import (ALL_TAG_KEYS, DEFAULT_EMOJI_MAP,
                            DEFAULT_FACE_ID_MAP, parse)
    from sticker_store import StickerStore

PLUGIN_NAME = "astrbot_plugin_quote_tag"
PLUGIN_VERSION = "0.4.5"

EXTRA_SEQ_MSG = "quote_tag_seq_msg"
EXTRA_SEQ_USER = "quote_tag_seq_user"
EXTRA_PLAN = "quote_tag_plan"

# lookpost tag: hidden from user, fires one qzone proactive scan
LOOKPOST_RE = re.compile(
    r"[\u3014\u3010\uff3b\[]\s*(?:\u770b\u8bf4\u8bf4|\u5237\u8bf4\u8bf4|\u770b\u7a7a\u95f4|\u5237\u7a7a\u95f4|\u770b\u4e0b\u8bf4\u8bf4)\s*[\u3015\u3011\uff3d\]]"
)
QZONE_STAR_NAME = "astrbot_plugin_xiaoning_qzone"
EXTRA_LOOKPOST = "quote_tag_lookpost"
# 兼容 0.1.0：其他插件(air_sense 等)可能在读这个 key
EXTRA_LEGACY_REPLY = "quote_tag_reply_component"

ZWSP = "\u200b"

_INTERNAL_CONTEXT_BLOCK_RE = re.compile(
    r"<(quoted_message|forward_content)\b[^>]*>.*?</\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
_INTERNAL_CONTEXT_MARKUP_RE = re.compile(
    r"</?(?:quoted_message|forward_content)\b[^>]*>",
    re.IGNORECASE,
)


def _strip_internal_context_tags(text: str) -> str:
    if not text:
        return ""
    text = _INTERNAL_CONTEXT_BLOCK_RE.sub("", str(text))
    text = _INTERNAL_CONTEXT_MARKUP_RE.sub("", text)
    return text.strip()


# ============================================================
# 组件构造：不同 AstrBot 版本的字段名可能不一样，这里逐个试
# ============================================================

def _try_build(cls, kwargs_list):
    for kwargs in kwargs_list:
        try:
            return cls(**kwargs)
        except Exception:
            continue
    return None


def make_reply(msg_id):
    """引用组件。OneBot v11 用 id，这里把几种可能的字段名都试一遍。"""
    if msg_id in (None, ""):
        return None
    return _try_build(Comp.Reply, [
        {"id": msg_id},
        {"id": str(msg_id)},
        {"id": _maybe_int(msg_id)},
        {"message_id": msg_id},
    ])


def make_at(user_id):
    return _try_build(Comp.At, [
        {"qq": user_id},
        {"qq": str(user_id)},
        {"qq": _maybe_int(user_id)},
    ])


def make_face(face_id):
    return _try_build(Comp.Face, [
        {"id": int(face_id)},
        {"id": str(face_id)},
    ])


def make_image(path, platform=None):
    """构造图片组件。

    aiocqhttp(QQ) 平台优先走 StickerImage 自定义组件：它绕过 AstrBot Image 的
    pydantic 字段过滤和适配器的 base64 硬编码分支，通过 toDict 原样透传
    sub_type 字段。NapCat 收到 image 段里的 sub_type 后映射为 picSubType，
    非 0 即按「动画表情」处理(普通图是 0)。
    其他平台或超限图片退回 Comp.Image 普通图片组件。
    """
    try:
        if platform == "aiocqhttp" and STICKER_IMAGE_CLS is not None:
            b64 = _file_to_base64(path, max_bytes=STICKER_MAX_BASE64_BYTES)
            if b64 is not None:
                return STICKER_IMAGE_CLS(file=f"base64://{b64}", sub_type=STICKER_SUB_TYPE)
            logger.warning(f"[quote_tag] 表情包超过 {STICKER_MAX_BASE64_BYTES // 1024 // 1024}MB，退回普通图片发送({path})")
        return Comp.Image.fromFileSystem(path)
    except Exception as e:
        logger.warning(f"[quote_tag] 构造图片组件失败({path}): {e}")
        return None


_ATTACH_PLACEHOLDER_RE = re.compile(
    r"\[Image Attachment(?: in quoted message)?:\s*path\s+([^\]\r\n]+)\]"
)
_IMG_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")


def _extract_attachment_paths(text):
    """抠掉模型输出里照抄的 AstrBot 图片占位符。

    核心会给模型塞一行 [Image Attachment: path X] 当图片的位置说明书，它偶尔
    会当正文原样回吐，聊天里就冒出一串路径。这里把它从正文里剔掉；如果那个
    路径确实是张存在的图，就收集起来，交给发送链当真正的图片发出去。
    返回 (清洗后的文本, 要发的图片路径列表)。
    """
    imgs = []

    def _rep(m):
        p = (m.group(1) or "").strip()
        if os.path.splitext(p)[1].lower() in _IMG_EXTS and os.path.isfile(p):
            imgs.append(p)
        return ""  # 文件在不在都剔掉，绝不让路径文本漏给用户

    return _ATTACH_PLACEHOLDER_RE.sub(_rep, text or ""), imgs


def _file_to_base64(path, max_bytes=None):
    """读本地图片转 base64 纯数据(不含前缀)。超限返回 None。"""
    try:
        size = os.path.getsize(path)
        if max_bytes and size > max_bytes:
            return None
        with open(path, "rb") as f:
            return base64.b64encode(f.read()).decode("ascii")
    except Exception as e:
        logger.warning(f"[quote_tag] 读取表情包转 base64 失败({path}): {e}")
        return None


# ============================================================
# StickerImage：带 sub_type 的表情包组件(仅 QQ/aiocqhttp 用)
#
# 背景：AstrBot 的 Image 组件是 pydantic 模型，未声明的字段(如 sub_type)
# 会被静默丢弃；aiocqhttp 适配器对 Image/Record 还有硬编码分支，只输出
# {"file": base64}，额外字段一律不带。NapCat 发送 image 段时则会读
# data.sub_type 映射为 picSubType(非 0 = 动画表情)。
#
# 解法：定义独立组件，继承 BaseMessageComponent 而不是 Image，绕开
# 适配器的 isinstance(Image) 硬编码分支；toDict() 会把 file + sub_type
# 原样输出，OneBot 载荷里就有 {"type":"image","data":{"file":...,"sub_type":N}}。
# ============================================================

STICKER_SUB_TYPE = 1  # QQ picSubType：0=普通图片，非0=动画表情
STICKER_MAX_BASE64_BYTES = 8 * 1024 * 1024  # 超过 8MB 退回普通图片

try:
    from astrbot.core.message.components import BaseMessageComponent, ComponentType

    class _StickerImage(BaseMessageComponent):
        type: ComponentType = ComponentType.Image
        file: str = ""
        sub_type: int = STICKER_SUB_TYPE

    STICKER_IMAGE_CLS = _StickerImage
except Exception:  # pragma: no cover - 老版本没有这些类时退回普通图片
    STICKER_IMAGE_CLS = None


def _maybe_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return v


# ============================================================
# 默认提示词
# ============================================================

WECHAT_CONTEXT_TAG_GUARD = (
    "补充：上下文里的 `<quoted_message ...>...</quoted_message>` 只是用户引用某条消息时给你的只读标记，"
    "不是你的回复格式。不要复读、照抄或输出这些标签；你要主动引用回复，只能用上面的 `〔引用:N〕` 标签。"
)


def wechat_context_tag_guard(platform_name: str) -> str:
    return WECHAT_CONTEXT_TAG_GUARD if platform_name == "wechat_agent" else ""


DEFAULTS = {
    "prompt_header": (
        "【可用标签】你可以在回复里直接写下面这些标签，它们会在发送前被自动替换成"
        "真实的聊天动作，不需要调用任何工具。标签本身不会被别人看到。"
    ),
    "prompt_footer": (
        "标签都是可选的，用不上就别写，不要为了用而用；正常聊天里不要每句话都带标签。"
        "除标签外照常说话，也不要解释自己用了什么标签。"
        "不要复述对方刚说过的话，也不要把自己上一轮说过的话再讲一遍。"
    ),
    "rule_quote": (
        "〔引用:N〕 —— 引用回复上面编号为 N 的那条消息。可以在一轮回复里写多个，"
        "位置随意：标签管它后面紧跟的那一段话，写到哪就引用到哪，系统会把它们"
        "拆成几条消息分别发出去。只写标签就行，不要在正文里把被引用那句话再抄一遍。"
    ),
    "rule_quote_private": (
        "〔引用:N〕 —— 引用回复上面编号为 N 的那条消息。可以在一轮回复里写多个，"
        "位置随意：标签管它后面紧跟的那一段话，写到哪就引用到哪，系统会把它们"
        "拆成几条消息分别发出去。现在是私聊，就你们俩，上下文都在眼前，默认不要引用；"
        "只有要明确回指前面某一句、或者怕对方不知道你在答哪句的时候才用。"
        "只写这个标签就行，不要在正文里再把那条消息的原话复述一遍。"
    ),
    "rule_sticker": (
        "〔表情包:名字或表达〕 —— 发一张表情包。优先从「常用表情包」清单里挑；"
        "清单里没有合适的，可以直接写你想表达的意思或场景（如〔表情包:装可怜〕、"
        "〔表情包:晚安〕），系统会在整个表情包库里找最接近的一张。"
    ),
    "rule_face": (
        "〔表情:名字〕 —— 在句子里插入一个小表情，比如 〔表情:笑哭〕、〔表情:无语〕，"
        "会原地变成对应的表情符号。"
    ),
    "rule_at": "〔艾特:N〕 —— @上面编号为 N 的那条消息的发送者。",
    "rule_react": (
        "〔贴:N:名字〕 —— 给编号 N 的那条消息贴一个表情回应(不占用聊天气泡)，"
        "比如 〔贴:3:赞〕。"
    ),
    "rule_poke": "〔戳:N〕 —— 戳一戳编号 N 的那条消息的发送者。",
    "rule_dice": (
        "〔骰子:表达式〕 —— 掷骰子。表达式写骰子数量和面数，如 〔骰子:2d6〕 表示"
        "两颗六面骰、〔骰子:d20〕 表示一颗二十面骰，直接写数字 〔骰子:20〕 也行。"
        "写这个标签会发出 QQ 原生骰子动画，动画点数与你看到的点数一致。"
        "只有用户想掷骰子/摇骰子时才能用，用完你会看到点数，可以顺着聊。"
    ),
    "rule_rps": (
        "〔猜拳〕 / 〔猜拳:出拳〕 —— 和用户玩石头剪刀布。想开局时写 〔猜拳〕"
        "（不带参数），会弹出 QQ 原生猜拳按钮，用户点按钮后你能看到结果；"
        "用户直接打字出拳时写 〔猜拳:石头〕（石头/剪刀/布）回应。用户没想玩就别用。"
    ),
    "rule_lookpost": (
        "〔看说说〕 —— 想去看一眼对方最近发的说说时，在回复里写这个标签，"
        "系统会替你去翻一遍并顺手点赞或评论，不用调工具，也别解释这个标签。"
    ),
}

RULE_KEYS = {
    "lookpost": "rule_lookpost",
    "quote": "rule_quote",
    "sticker": "rule_sticker",
    "face": "rule_face",
    "at": "rule_at",
    "react": "rule_react",
    "poke": "rule_poke",
    "dice": "rule_dice",
    "rps": "rule_rps",
}

TAG_LABELS = {
    "lookpost": "看说说",
    "quote": "引用回复",
    "sticker": "表情包",
    "face": "QQ 小表情",
    "at": "艾特",
    "react": "贴表情回应",
    "poke": "戳一戳",
    "dice": "骰子",
    "rps": "猜拳",
}

# 所有配置项的默认值。这份表同时充当：
#   1. 配置缺字段时的兜底（_conf_schema.json 里的 default 应与此一致）
#   2. WebUI 允许改动的白名单（不在表里的 key 一律拒绝）
CONFIG_DEFAULTS = {
    "enable_plugin": True,
    "enable_reply_awareness": True,
    "reply_quote_max_len": 80,
    "reply_quote_include_msg_id": True,
    "reply_quote_enrich_even_if_text": True,
    "reply_quote_show_date": True,
    "context_window_size": 15,
    "inject_context_list": True,
    "context_preview_len": 60,
    "show_sender_id": False,
    "injection_position": "after_user_input",
    "prompt_header": DEFAULTS["prompt_header"],
    "prompt_footer": DEFAULTS["prompt_footer"],
    "enable_tag_quote": True,
    "enable_tag_sticker": True,
    "enable_tag_face": True,
    "enable_tag_at": False,
    "enable_tag_react": False,
    "enable_tag_poke": False,
    "enable_tag_dice": True,
    "enable_tag_rps": True,
    "rule_quote": DEFAULTS["rule_quote"],
    "rule_quote_private": DEFAULTS["rule_quote_private"],
    "inject_context_list_private": True,
    "rule_sticker": DEFAULTS["rule_sticker"],
    "rule_face": DEFAULTS["rule_face"],
    "rule_at": DEFAULTS["rule_at"],
    "rule_react": DEFAULTS["rule_react"],
    "rule_poke": DEFAULTS["rule_poke"],
    "rule_dice": DEFAULTS["rule_dice"],
    "rule_rps": DEFAULTS["rule_rps"],
    "sticker_send_mode": "append",
    "sticker_max_per_message": 1,
    "sticker_fuzzy_match": True,
    "sticker_auto_import": True,
    "sticker_scan_interval": 60,
    "sticker_list_style": "names_with_desc",
    "sticker_list_max": 50,
    "sticker_owner_ids": "123456789",
    "face_mode": "emoji",
    "face_custom_map": "",
    "emoji_custom_map": "",
    "loose_brackets": True,
    "debug_log_size": 30,
    "enable_fun_dice": True,
    "enable_fun_rps": True,
    "dice_announce": True,
    "fun_bot_name": "",
}

EDITABLE_KEYS = set(CONFIG_DEFAULTS)
_MISSING = object()


def _resolve_data_dir():
    """插件数据目录。优先用 AstrBot 提供的接口，拿不到就退回相对路径。"""
    try:
        from astrbot.api.star import StarTools
        p = StarTools.get_data_dir(PLUGIN_NAME)
        if p:
            os.makedirs(str(p), exist_ok=True)
            return str(p)
    except Exception:
        pass
    p = os.path.join("data", "plugin_data", PLUGIN_NAME)
    os.makedirs(p, exist_ok=True)
    return p


# ============================================================
# 插件主体
# ============================================================

@register(
    PLUGIN_NAME,
    "夕小柠",
    "让 LLM 输出标签自动转成引用回复/表情包/@/贴表情，无需工具调用，附 WebUI 控制台",
    PLUGIN_VERSION,
)
class QuoteTagPlugin(Star):

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.data_dir = _resolve_data_dir()
        self.store = StickerStore(self.data_dir, logger=logger)
        try:
            added, missing = self.store.sync(auto_import=self._c("sticker_auto_import", True))
            if added or missing:
                logger.info(f"[quote_tag] 表情包库同步: 新增 {added} 个, 文件缺失 {missing} 个")
        except Exception as e:
            logger.warning(f"[quote_tag] 表情包库初始化失败: {e}")

        # unified_msg_origin -> deque[dict]
        # 缓冲区容量固定给到 60，实际喂给模型多少条由配置决定，
        # 这样改配置不用重建缓冲区。
        self._buffers = defaultdict(lambda: deque(maxlen=60))
        self._seq_counter = defaultdict(int)
        # 待办：单独发送模式下等着发的表情包 / 需要调协议端 API 的动作
        self._pending = {}
        # WebUI 用的解析记录环形缓冲
        self._debug_log = deque(maxlen=60)
        self._stats = {"parsed": 0, "quote": 0, "sticker": 0, "face": 0,
                       "at": 0, "react": 0, "poke": 0, "dice": 0, "rps": 0,
                       "miss": 0}

        # 表情包目录热扫描。
        # 原来 sync() 只在插件启动、/qt sync 指令、WebUI 点按钮时才跑，所以别的插件
        # （比如 astrbot_plugin_gatekeeper 的表情包共享）在运行期间往 stickers/ 里丢的新图片，
        # 要重载插件才认。这里加一个轻量轮询：只有目录 mtime 变过才真的对账，
        # 没变动时一次 os.stat 就返回，几乎没有开销。
        self._scan_task = None
        self._last_dir_mtime = 0.0
        try:
            self._scan_task = asyncio.create_task(self._sticker_scan_loop())
        except RuntimeError as e:
            logger.warning(f"[quote_tag] 表情包热扫描未能启动（没有运行中的事件循环）: {e}")

        self._register_web_api()

    # ------------------------------------------------------------
    # 引用感知增强（移植自 qq_tools 的 enhancereply_quote）
    # 别人引用回复消息时，解析「引用了谁的什么内容」，拼进消息摘要，
    # 让模型不用调任何工具就能感知到被引用的消息
    # ------------------------------------------------------------

    def _outline_component_for_quote(self, comp) -> str:
        """将消息段转换为适合放进引用概要的短文本"""
        try:
            if isinstance(comp, Comp.Plain):
                text = (comp.text or "").strip()
                import re as _re
                return _re.sub(r"\s+", " ", text)
            if isinstance(comp, Comp.Image):
                return "图片"
            if hasattr(Comp, "Video") and isinstance(comp, Comp.Video):
                return "视频"
            if hasattr(Comp, "Record") and isinstance(comp, Comp.Record):
                return "语音"
            if hasattr(Comp, "File") and isinstance(comp, Comp.File):
                name = str(getattr(comp, "name", "") or "").strip()
                return f"文件:{name}" if name else "文件"
            if hasattr(Comp, "Json") and isinstance(comp, Comp.Json):
                return "卡片"
            if hasattr(Comp, "Forward") and isinstance(comp, Comp.Forward):
                return "转发消息"
            if hasattr(Comp, "Face") and isinstance(comp, Comp.Face):
                fid = getattr(comp, "id", "")
                return f"表情:{fid}" if fid else "表情"
            if hasattr(Comp, "At") and isinstance(comp, Comp.At):
                name = str(getattr(comp, "name", "") or "").strip()
                qq = str(getattr(comp, "qq", "") or "").strip()
                if qq == "all":
                    return "@全体成员"
                if name and qq:
                    return f"@{name}({qq})"
                if name:
                    return f"@{name}"
                if qq:
                    return f"@{qq}"
                return "@"
        except Exception:
            pass
        t = getattr(comp, "type", None)
        if isinstance(t, str) and t:
            return t
        return comp.__class__.__name__

    def _build_quote_summary_from_chain(self, chain) -> str:
        """从被引用消息链生成概要文本"""
        if not chain:
            return ""
        parts = [self._outline_component_for_quote(seg) for seg in chain]
        parts = [p for p in parts if p]
        import re as _re
        summary = " ".join(parts)
        summary = _re.sub(r"\s+", " ", summary).strip()
        max_len = int(self._c("reply_quote_max_len", 80) or 80)
        if max_len > 0 and len(summary) > max_len:
            summary = summary[:max_len - 1].rstrip() + "…"
        return summary

    def _enhance_reply_quote(self, event: AstrMessageEvent) -> str:
        """增强引用感知：解析消息里的 Reply 组件，返回可注入的引用说明前缀。
        返回字符串，调用方决定要不要拼进缓冲区/上下文。"""
        try:
            msgs = []
            if hasattr(event.message_obj, "message") and isinstance(event.message_obj.message, list):
                msgs = event.message_obj.message
            elif hasattr(event, "get_messages"):
                msgs = event.get_messages()
            if not msgs:
                return ""
            include_msg_id = bool(self._c("reply_quote_include_msg_id", True))
            enrich_even_if_text = bool(self._c("reply_quote_enrich_even_if_text", True))
            prefixes = []
            for seg in msgs:
                if not isinstance(seg, Comp.Reply):
                    continue
                chain = getattr(seg, "chain", None)
                summary = self._build_quote_summary_from_chain(chain)
                existing = (getattr(seg, "message_str", "") or "").strip()
                if not summary:
                    summary = existing
                if summary and (enrich_even_if_text or not existing):
                    seg.message_str = summary
                    if hasattr(seg, "text"):
                        seg.text = summary
                if include_msg_id:
                    mid = str(getattr(seg, "id", "") or "").strip()
                    if mid and mid not in summary:
                        summary_with_id = f"{summary} MSG_ID:{mid}" if summary else f"MSG_ID:{mid}"
                        seg.message_str = summary_with_id
                        if hasattr(seg, "text"):
                            seg.text = summary_with_id
                        summary = summary_with_id
                nickname = (getattr(seg, "sender_nickname", "") or "").strip() or "N/A"
                _qts = getattr(seg, "time", 0) or 0
                try:
                    _qts = int(_qts)
                except Exception:
                    _qts = 0
                if _qts > 1000000000000:
                    _qts = _qts // 1000
                if _qts > 0:
                    _qtfmt = "%Y-%m-%d %H:%M" if bool(self._c("reply_quote_show_date", True)) else "%H:%M"
                    _qtstr = time.strftime(_qtfmt, time.localtime(_qts))
                else:
                    _qtstr = ""
                _qhead = (nickname + " " + _qtstr) if _qtstr else nickname
                if summary:
                    prefixes.append(f"[引用消息({_qhead}: {summary})]")
                else:
                    prefixes.append(f"[引用消息({_qhead})]")
            if prefixes:
                return " ".join(prefixes).strip() + " "
            return ""
        except Exception as e:
            logger.debug(f"[quote_tag] 引用感知增强失败: {e}")
            return ""

    async def _sticker_scan_loop(self):
        """定期检查 stickers/ 目录是否有变动，有变动才 sync()。"""
        while True:
            try:
                interval = max(10, int(self._c("sticker_scan_interval", 60) or 60))
                await asyncio.sleep(interval)
                try:
                    mtime = os.path.getmtime(self.store.dir)
                except Exception:
                    continue
                if mtime <= self._last_dir_mtime:
                    continue      # 目录没动过，什么都不用做
                self._last_dir_mtime = mtime
                added, missing = self.store.sync(auto_import=self._c("sticker_auto_import", True))
                if added or missing:
                    logger.info(f"[quote_tag] 表情包目录有变动，已自动收录 {added} 个，文件缺失 {missing} 个")
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"[quote_tag] 表情包热扫描异常: {e}")

    # ------------------------------------------------------------
    # 配置读取
    # ------------------------------------------------------------

    def _c(self, key, default=_MISSING):
        """读配置。没传 default 就用 CONFIG_DEFAULTS 里的默认值兜底。"""
        if default is _MISSING:
            default = CONFIG_DEFAULTS.get(key)
        try:
            v = self.config.get(key, default)
        except Exception:
            return default
        return default if v is None else v

    def _enabled(self):
        return bool(self._c("enable_plugin", True))

    def _window(self):
        try:
            return max(1, int(self._c("context_window_size", 15)))
        except (TypeError, ValueError):
            return 15

    def _enabled_tags(self):
        # 艾特/贴表情/戳一戳默认关（比较容易惹人烦），引用和表情默认开
        tags = {k: bool(self._c(f"enable_tag_{k}")) for k in ALL_TAG_KEYS}
        # 玩法标签额外受玩法总开关约束（WebUI 里两个开关都开才生效）
        tags["dice"] = tags["dice"] and bool(self._c("enable_fun_dice", True))
        tags["rps"] = tags["rps"] and bool(self._c("enable_fun_rps", True))
        return tags

    def _emoji_map(self):
        return dict(DEFAULT_EMOJI_MAP, **self._json_map("emoji_custom_map"))

    def _face_id_map(self):
        extra = self._json_map("face_custom_map")
        clean = {}
        for k, v in extra.items():
            try:
                clean[str(k)] = int(v)
            except (TypeError, ValueError):
                continue
        return dict(DEFAULT_FACE_ID_MAP, **clean)

    def _json_map(self, key):
        raw = self._c(key, "") or ""
        if isinstance(raw, dict):
            return raw
        raw = str(raw).strip()
        if not raw:
            return {}
        try:
            v = json.loads(raw)
            return v if isinstance(v, dict) else {}
        except Exception:
            logger.warning(f"[quote_tag] 配置项 {key} 不是合法的 JSON，已忽略")
            return {}

    def _sticker_owner_ids(self):
        raw = self._c("sticker_owner_ids", "123456789")
        if isinstance(raw, (list, tuple, set)):
            items = [str(x).strip() for x in raw]
        else:
            items = re.split(r"[,，\s]+", str(raw or ""))
        return {x for x in items if x}

    def _sticker_audience(self, event):
        try:
            sender = str(event.get_sender_id() or "")
            group_id = str(event.get_group_id() or "")
            if group_id:
                return "group"
            return "owner" if sender in self._sticker_owner_ids() else "private"
        except Exception:
            return "all"

    def _parse_opts(self):
        return {
            "enabled": self._enabled_tags(),
            "loose_brackets": bool(self._c("loose_brackets", True)),
            "face_mode": self._c("face_mode", "emoji"),
            "sticker_max": self._c("sticker_max_per_message", 1),
        }

    def _parse_ctx(self, seq_msg, seq_user, audience="all"):
        fuzzy = bool(self._c("sticker_fuzzy_match", True))
        return {
            "seq_to_msg_id": seq_msg or {},
            "seq_to_user_id": seq_user or {},
            "resolve_sticker": (
                lambda n: self.store.resolve(n, fuzzy=fuzzy, audience=audience)
            ),
            "emoji_map": self._emoji_map(),
            "face_id_map": self._face_id_map(),
        }

    # ------------------------------------------------------------
    # 提示词拼装
    # ------------------------------------------------------------

    def build_rule_prompt(self, is_private=False, audience="all"):
        """拼出这一刻会注入的标签规则原文(WebUI 的预览也调这个)

        is_private=True 时，引用规则换成私聊专用那份（私聊上下文都在眼前，默认别引用）。
        """
        tags = self._enabled_tags()
        lines = []
        for key in ALL_TAG_KEYS:
            if not tags.get(key):
                continue
            rule_key = RULE_KEYS[key]
            if key == "quote" and is_private:
                private_txt = str(self._c("rule_quote_private", DEFAULTS["rule_quote_private"]) or "").strip()
                if private_txt:
                    rule_key = "rule_quote_private"
            txt = str(self._c(rule_key, DEFAULTS[rule_key]) or "").strip()
            if txt:
                lines.append(txt)
        if bool(self._c("enable_tag_lookpost", True)):
            _lp = str(self._c("rule_lookpost", DEFAULTS["rule_lookpost"]) or "").strip()
            if _lp:
                lines.append(_lp)
        if not lines:
            return ""

        blocks = []
        header = str(self._c("prompt_header", DEFAULTS["prompt_header"]) or "").strip()
        if header:
            blocks.append(header)
        blocks.append("\n".join(lines))

        if tags.get("sticker"):
            style = self._c("sticker_list_style", "names_with_desc")
            listing = self.store.prompt_list(
                style, self._c("sticker_list_max", 50), audience=audience)
            if listing:
                blocks.append("常用表情包（可写名字，也可写表达）：" + listing)
            else:
                blocks.append("（表情包库现在是空的，所以先不要写表情包标签。）")

        footer = str(self._c("prompt_footer", DEFAULTS["prompt_footer"]) or "").strip()
        if footer:
            blocks.append(footer)
        return "\n\n".join(blocks)

    def build_context_list(self, recent):
        show_id = bool(self._c("show_sender_id", False))
        lines = []
        for it in recent:
            who = it["sender"]
            if show_id and it.get("sender_id"):
                who = f"{who}({it['sender_id']})"
            lines.append(f"[{it['seq']}] {who}: {it['text']}")
        return "\n".join(lines)

    # ------------------------------------------------------------
    # 1. 维护最近消息缓冲区
    # ------------------------------------------------------------

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100)
    async def on_message(self, event: AstrMessageEvent):
        if not self._enabled():
            return
        try:
            if str(event.get_sender_id()) == str(event.get_self_id()):
                return  # 跳过 bot 自己的消息，别污染缓冲区
            # 原生猜拳按钮回传：用户点了石头/剪刀/布，直接判定一轮
            rps_choice = self._extract_rps_choice(event)
            if rps_choice is not None:
                await self._handle_rps_choice(event, rps_choice)
                return  # 猜拳结果已由插件直接发出并写进缓冲区，不再走 LLM
            umo = event.unified_msg_origin
            limit = max(10, int(self._c("context_preview_len", 60)))

            # 输入状态这类通知事件没有正文，别占用引用编号
            try:
                raw = getattr(event.message_obj, "raw_message", None)
                if isinstance(raw, dict) and str(raw.get("post_type") or "") == "notice":
                    if str(raw.get("sub_type") or "") != "poke":
                        return
            except Exception:
                pass

            # 防抖插件会把同一段时间里的多条消息合并成一个事件，合并前把每条原始
            # 消息挂在 extra 上。这里按原始消息逐条编号，模型引用时才能精确对上号。
            merged_items = None
            try:
                merged_items = event.get_extra("debounce_merged_items")
            except Exception:
                merged_items = None
            if merged_items:
                sender = event.get_sender_name() or str(event.get_sender_id())
                sender_id = str(event.get_sender_id())
                now_ts = int(time.time())
                for item in merged_items:
                    text = str((item or {}).get("text") or "").strip()
                    if not text and (item or {}).get("images"):
                        text = "[图片]"
                    if not text:
                        continue
                    if len(text) > limit + 40:
                        text = text[:limit + 40] + "…"
                    self._seq_counter[umo] += 1
                    self._buffers[umo].append({
                        "seq": self._seq_counter[umo],
                        "message_id": (item or {}).get("message_id")
                        or event.message_obj.message_id,
                        "sender": sender,
                        "sender_id": sender_id,
                        "text": text,
                        "ts": now_ts,
                    })
                return

            text = self._summarize(event)
            if not text:
                # 没有可读内容的消息不占编号，避免模型引到空消息
                return
            self._seq_counter[umo] += 1
            seq = self._seq_counter[umo]
            # 引用感知增强：别人引用回复时，把「引用了谁的什么内容」拼进摘要
            if bool(self._c("enable_reply_awareness", True)):
                quote_prefix = self._enhance_reply_quote(event)
                if quote_prefix:
                    text = quote_prefix + text
            if len(text) > limit + 40:
                text = text[:limit + 40] + "…"
            self._buffers[umo].append({
                "seq": seq,
                "message_id": event.message_obj.message_id,
                "sender": event.get_sender_name() or str(event.get_sender_id()),
                "sender_id": str(event.get_sender_id()),
                "text": text,
                "ts": int(time.time()),
            })
        except Exception as e:
            logger.warning(f"[quote_tag] 记录消息缓冲区失败: {e}")
        # 只静默记录，不 yield、不停止传播，对其他插件零影响

    @staticmethod
    def _summarize(event):
        """把消息链压成一行可读文本，非文本部分用占位词表示"""
        try:
            chain = event.message_obj.message or []
        except Exception:
            chain = []
        parts = []
        for c in chain:
            # ComponentType 是 str 枚举，str() 会得到 "ComponentType.Image"，
            # 取 value 才是 "Image"，否则图片/表情全被漏掉。
            raw_type = getattr(c, "type", None)
            t = str(
                getattr(raw_type, "value", raw_type) or c.__class__.__name__
            ).lower()
            if t in ("plain", "text"):
                parts.append(str(getattr(c, "text", "") or ""))
            elif t == "image":
                parts.append("[图片]")
            elif t == "face":
                parts.append("[表情]")
            elif t == "at":
                parts.append(f"@{getattr(c, 'qq', '')}")
            elif t == "reply":
                parts.append("[引用]")
            elif t == "poke":
                parts.append("[戳一戳]")
            elif t == "record":
                parts.append("[语音]")
            elif t == "video":
                parts.append("[视频]")
            elif t == "file":
                parts.append("[文件]")
            elif t in ("forward", "node", "nodes"):
                parts.append("[转发]")
        out = "".join(parts).strip()
        if out:
            return out
        # QQ 表情包（mface）会被平台适配器直接丢掉，链里看不到，只能查原始事件
        try:
            raw = getattr(event.message_obj, "raw_message", None)
            segs = raw.get("message") if isinstance(raw, dict) else None
            if isinstance(segs, list):
                for seg in segs:
                    if isinstance(seg, dict) and seg.get("type") == "mface":
                        return "[表情包]"
        except Exception:
            pass
        try:
            return (event.message_str or "").strip()
        except Exception:
            return ""

    # ------------------------------------------------------------
    # 1.5 小玩法：骰子 / 猜拳（标签注入式）
    # 模型在回复里写 〔骰子:2d6〕 / 〔猜拳〕 / 〔猜拳:石头〕 才会触发，
    # 由 bot 自己发结果（骰子走 QQ 平台原生组件），并把结果写进缓冲区，
    # LLM 在 on_llm_request 里看得到、能接着互动
    # ------------------------------------------------------------

    def _play_bot_name(self, event):
        bot_name = str(self._c("fun_bot_name", "") or "").strip() or "Bot"
        try:
            bot_name = str(event.get_self_name() or "").strip() or bot_name
        except Exception:
            pass
        return bot_name

    @staticmethod
    def _parse_dice_expr(expr):
        """解析骰子表达式。支持 2d6 / d20 / 20 / 1d6 等。
        返回 (点数列表, 总和)。解析失败返回 None。"""
        t = (expr or "").strip().lower()
        if not t:
            return None
        m = re.fullmatch(r"(\d{1,2})?d(\d{1,3})", t)
        if m:
            n = max(1, min(20, int(m.group(1) or 1)))
            faces = max(2, min(1000, int(m.group(2))))
        elif t.isdigit():
            n = 1
            faces = max(2, min(1000, int(t)))
        else:
            return None
        rolls = [random.randint(1, faces) for _ in range(n)]
        return rolls, sum(rolls)

    @staticmethod
    def _normalize_rps(move):
        return {"锤子": "石头", "剪子": "剪刀", "包袱": "布"}.get(move, move)

    @staticmethod
    def _rps_verdict(user_move, bot_move):
        if user_move == bot_move:
            return "平局！再来一把？"
        beat = {"石头": "剪刀", "剪刀": "布", "布": "石头"}
        if beat[user_move] == bot_move:
            return "你赢啦，再来一把？"
        return "我赢啦，再来一把？"

    async def _send_platform_dice(self, event, rolls):
        """发 QQ 平台原生骰子组件。带 value 让动画直接显示指定点数，
        这样 bot 播报的点数和动画完全一致。非 aiocqhttp 平台返回 False。"""
        client = self._client(event)
        if client is None:
            return False
        try:
            gid = event.get_group_id()
            msg = [{"type": "dice", "data": {"value": r}} for r in rolls[:10]]
            if gid:
                await client.api.call_action("send_group_msg",
                                             group_id=_maybe_int(gid), message=msg)
            else:
                await client.api.call_action("send_private_msg",
                                             user_id=_maybe_int(event.get_sender_id()),
                                             message=msg)
            return True
        except Exception as e:
            logger.warning(f"[quote_tag] 发送平台骰子失败: {e}")
            return False

    async def _exec_dice(self, event, expr):
        """执行一次骰子：发平台骰子组件 + 播报点数 + 写缓冲区"""
        parsed = self._parse_dice_expr(expr)
        umo = event.unified_msg_origin
        self_id = str(event.get_self_id())
        bot_name = self._play_bot_name(event)
        self._seq_counter[umo] += 1
        seq = self._seq_counter[umo]
        if not parsed:
            out = "没看懂这个骰子表达式，写 〔骰子:2d6〕 这种格式试试？"
            await self._send_text(event, out)
            self._push_bot_record(umo, seq, bot_name, self_id, out)
            return
        rolls, total = parsed
        sent = await self._send_platform_dice(event, rolls)
        if sent:
            # 平台骰子动画已发出，点数以 bot 这边同步的随机结果为准
            if bool(self._c("dice_announce", True)):
                if len(rolls) == 1:
                    out = f"🎲 掷出了 {rolls[0]} 点"
                else:
                    out = f"🎲 掷出了 {'、'.join(map(str, rolls))}，合计 {total} 点"
                await self._send_text(event, out)
            self._push_bot_record(umo, seq, bot_name, self_id,
                                  f"🎲 掷骰子结果：{'、'.join(map(str, rolls))}，合计 {total} 点")
        else:
            # 平台不支持原生骰子，退化为纯文本播报
            if len(rolls) == 1:
                out = f"🎲 掷出了 {rolls[0]} 点"
            else:
                out = f"🎲 掷出了 {'、'.join(map(str, rolls))}，合计 {total} 点"
            await self._send_text(event, out)
            self._push_bot_record(umo, seq, bot_name, self_id, out)

    async def _send_platform_rps(self, event):
        """发 QQ 平台原生猜拳组件（石头剪刀布按钮，用户点击后平台回传 choice）。
        非 aiocqhttp 平台返回 False。"""
        client = self._client(event)
        if client is None:
            return False
        try:
            gid = event.get_group_id()
            msg = [{"type": "rps"}]
            if gid:
                await client.api.call_action("send_group_msg",
                                             group_id=_maybe_int(gid), message=msg)
            else:
                await client.api.call_action("send_private_msg",
                                             user_id=_maybe_int(event.get_sender_id()),
                                             message=msg)
            return True
        except Exception as e:
            logger.warning(f"[quote_tag] 发送平台猜拳失败: {e}")
            return False

    async def _exec_rps(self, event, arg):
        """执行一次猜拳。
        arg 为空/邀请词 -> 发平台原生猜拳组件（QQ 弹石头剪刀布按钮）；
        arg 为具体拳 -> 用户直接文字出拳，兼容文本玩法。结果写缓冲区。"""
        umo = event.unified_msg_origin
        self_id = str(event.get_self_id())
        bot_name = self._play_bot_name(event)
        self._seq_counter[umo] += 1
        seq = self._seq_counter[umo]
        arg = (arg or "").strip()
        if not arg or arg in ("来", "邀请", "开局", "start", "invite", "play"):
            sent = await self._send_platform_rps(event)
            if sent:
                out = "来！石头剪刀布～点上面的按钮出拳！"
            else:
                out = "来！石头剪刀布～你出啥？"
            await self._send_text(event, out)
            self._push_bot_record(umo, seq, bot_name, self_id, out)
            return
        user_move = self._normalize_rps(arg)
        if user_move not in ("石头", "剪刀", "布"):
            out = "石头、剪刀、布，挑一个！"
        else:
            bot_move = random.choice(["石头", "剪刀", "布"])
            out = f"我出{bot_move}！你出{user_move}——{self._rps_verdict(user_move, bot_move)}"
        await self._send_text(event, out)
        self._push_bot_record(umo, seq, bot_name, self_id, out)

    # OneBot v11 猜拳按钮回传的 choice：1=石头 2=剪刀 3=布
    RPS_CHOICE_MAP = {"1": "石头", "2": "剪刀", "3": "布"}

    @staticmethod
    def _extract_rps_choice(event):
        """从事件消息链里找原生猜拳按钮的回传结果。
        兼容 AstrBot 组件对象和原始 dict 两种形态，找不到返回 None。"""
        try:
            chain = event.message_obj.message or []
        except Exception:
            chain = []
        for seg in chain:
            if isinstance(seg, dict):
                if seg.get("type") != "rps":
                    continue
                data = seg.get("data") or {}
            else:
                t = str(getattr(seg, "type", "") or "").lower()
                if t != "rps":
                    continue
                data = getattr(seg, "data", None)
                if data is None:
                    data = {}
            choice = data.get("choice", data.get("value"))
            if choice is not None:
                return str(choice).strip()
        return None

    async def _handle_rps_choice(self, event, choice):
        """用户点了原生猜拳按钮：记录用户出的拳，bot 随机出拳判定，写缓冲区"""
        user_move = self.RPS_CHOICE_MAP.get(choice)
        if not user_move:
            logger.debug(f"[quote_tag] 未知猜拳 choice: {choice}")
            return
        umo = event.unified_msg_origin
        self_id = str(event.get_self_id())
        bot_name = self._play_bot_name(event)
        self._seq_counter[umo] += 1
        seq = self._seq_counter[umo]
        # 先把用户出的拳写进缓冲区，LLM 下一轮就能看到
        self._buffers[umo].append({
            "seq": seq,
            "message_id": "",
            "sender": event.get_sender_name() or str(event.get_sender_id()),
            "sender_id": str(event.get_sender_id()),
            "text": f"[猜拳] 用户出了{user_move}",
            "ts": int(time.time()),
        })
        bot_move = random.choice(["石头", "剪刀", "布"])
        out = f"我出{bot_move}！你出{user_move}——{self._rps_verdict(user_move, bot_move)}"
        await self._send_text(event, out)
        self._seq_counter[umo] += 1
        self._push_bot_record(umo, self._seq_counter[umo], bot_name, self_id, out)

    async def _send_text(self, event, text):
        """直接给当前会话发一条纯文本消息（不走 LLM）"""
        try:
            await event.send(event.chain_result([Comp.Plain(text)]))
        except Exception as e:
            logger.warning(f"[quote_tag] 玩法消息发送失败: {e}")

    def _push_bot_record(self, umo, seq, name, uid, text):
        """把 bot 自己发出的玩法结果写进缓冲区，让 LLM 看得到"""
        self._buffers[umo].append({
            "seq": seq,
            "message_id": "",
            "sender": name,
            "sender_id": uid,
            "text": text,
            "ts": int(time.time()),
        })

    # ------------------------------------------------------------
    # 2. 请求 LLM 前：注入编号列表 + 标签规则
    # ------------------------------------------------------------

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        if not self._enabled():
            return
        try:
            umo = event.unified_msg_origin
            buf = self._buffers.get(umo)
            recent = list(buf)[-self._window():] if buf else []

            # 本轮模型看得见哪些序号，快照存到 event 上给 on_llm_response 用
            event.set_extra(EXTRA_SEQ_MSG, {i["seq"]: i["message_id"] for i in recent})
            event.set_extra(EXTRA_SEQ_USER, {i["seq"]: i["sender_id"] for i in recent})

            # 场景判断：私聊 / 群聊各注入一套引用规则
            try:
                is_private = bool(event.is_private_chat())
            except Exception:
                is_private = False

            audience = self._sticker_audience(event)
            event.set_extra("quote_tag_sticker_audience", audience)
            rule_text = self.build_rule_prompt(
                is_private=is_private,
                audience=audience,
            )
            if not rule_text:
                return
            try:
                context_guard = wechat_context_tag_guard(event.get_platform_name())
            except Exception:
                context_guard = ""
            if context_guard:
                rule_text += "\n\n" + context_guard
            pos = self._c("injection_position", "after_user_input")

            # 规则是稳定文本，放进 system_prompt 不会破坏提示词缓存
            if pos == "system_prepend":
                req.system_prompt = rule_text + "\n\n" + (req.system_prompt or "")
            elif pos == "system_append":
                req.system_prompt = (req.system_prompt or "") + "\n\n" + rule_text

            # 编号列表每轮都变，必须走 extra_user_content_parts 并标记为临时，
            # 否则会污染对话历史、每轮都把 system_prompt 缓存打掉
            dynamic = []
            inject_list = self._c("inject_context_list_private", True) if is_private \
                else self._c("inject_context_list", True)
            if bool(inject_list) and recent:
                dynamic.append("最近消息（可引用）：\n" + self.build_context_list(recent))
            if pos == "after_user_input":
                dynamic.append(rule_text)
            if dynamic:
                self._append_user_part(req, "\n\n".join(dynamic))
        except Exception as e:
            logger.warning(f"[quote_tag] on_llm_request 处理失败: {e}")

    @staticmethod
    def _append_user_part(req, text):
        if TextPart is not None:
            part = TextPart(text=text)
            mark = getattr(part, "mark_as_temp", None)
            if callable(mark):
                part = mark() or part
            req.extra_user_content_parts.append(part)
        else:  # 太老的版本没有 TextPart，退回追加到 prompt
            req.prompt = (req.prompt or "") + "\n\n" + text

    # ------------------------------------------------------------
    # 3. LLM 回复后：解析 + 清洗标签（必须早于分段引擎）
    # ------------------------------------------------------------

    @filter.on_llm_response(priority=100)
    async def on_llm_response(self, event: AstrMessageEvent, resp: LLMResponse):
        if not self._enabled():
            return
        try:
            raw = resp.completion_text or ""
            if not raw:
                return
            # 先抠掉模型可能照抄的图片占位符 [Image Attachment: path X]
            raw, att_imgs = _extract_attachment_paths(raw)
            raw, look_n = LOOKPOST_RE.subn("", raw)
            if look_n:
                event.set_extra(EXTRA_LOOKPOST, True)
                try:
                    asyncio.create_task(self._fire_lookpost())
                except Exception:
                    pass
            ctx = self._parse_ctx(
                event.get_extra(EXTRA_SEQ_MSG),
                event.get_extra(EXTRA_SEQ_USER),
                audience=event.get_extra("quote_tag_sticker_audience")
                or self._sticker_audience(event),
            )
            res = parse(raw, ctx, self._parse_opts())

            if res.hits:
                self._record(event, raw, res)

            # 正文被标签占满时留一个零宽空格，免得空消息被丢掉
            resp.completion_text = res.text or (ZWSP if (res.touched or att_imgs) else "")

            if not res.touched and not att_imgs:
                return
            plan = {
                "reply_id": res.reply_id,
                "segments": [dict(s) for s in res.segments],
                "ats": res.ats,
                "stickers": [{"name": s["name"], "path": s["path"]} for s in res.stickers],
                "faces": res.faces,
                "reactions": res.reactions,
                "pokes": res.pokes,
                "dice": list(res.dice),
                "rps": list(res.rps),
                "images": att_imgs,
            }
            event.set_extra(EXTRA_PLAN, plan)
            # 兼容 0.1.0：air_sense 之类想自己接管挂引用的插件还能读到组件
            if res.reply_id:
                event.set_extra(EXTRA_LEGACY_REPLY, make_reply(res.reply_id))
            for s in res.stickers:
                self.store.bump(s["name"])
            if res.stickers:
                self.store.save()
        except Exception as e:
            logger.warning(f"[quote_tag] on_llm_response 处理失败: {e}")

    @staticmethod
    def _collapse_chain_text(chain, text):
        """多引用模式：把主链正文收成第一段文本，多余的 Plain 清空"""
        text = text if text else ZWSP
        replaced = False
        for comp in chain:
            if isinstance(comp, Comp.Plain):
                if not replaced:
                    comp.text = text
                    replaced = True
                else:
                    comp.text = ""
        if not replaced:
            chain.append(Comp.Plain(text))

    def _record(self, event, raw, res):
        self._stats["parsed"] += 1
        for k, n in res.hits.items():
            self._stats[k] = self._stats.get(k, 0) + n
        self._stats["miss"] += len(res.misses)
        try:
            self._debug_log.appendleft({
                "ts": int(time.time()),
                "umo": event.unified_msg_origin,
                "raw": raw[:400],
                "result": res.to_dict(),
            })
            size = max(5, int(self._c("debug_log_size", 30)))
            while len(self._debug_log) > size:
                self._debug_log.pop()
        except Exception:
            pass

    # ------------------------------------------------------------
    # 4. 发送前：按计划改消息链
    # ------------------------------------------------------------

    @filter.on_decorating_result()
    async def on_decorating_result(self, event: AstrMessageEvent):
        if not self._enabled():
            return
        try:
            # 内部引用上下文标签只用于模型理解，不能随正文发到任何平台。
            # 放在 plan 判断之前，确保普通回复、没有引用动作的回复也先被清干净。
            result = event.get_result()
            if result is not None and getattr(result, "chain", None):
                for comp in result.chain:
                    if isinstance(comp, Comp.Plain):
                        comp.text = _strip_internal_context_tags(str(comp.text or ""))
            plan = event.get_extra(EXTRA_PLAN)
            if not plan:
                return
            if isinstance(plan, dict):
                for seg in plan.get("segments") or []:
                    if isinstance(seg, dict) and "text" in seg:
                        seg["text"] = _strip_internal_context_tags(seg.get("text"))
                if "text" in plan:
                    plan["text"] = _strip_internal_context_tags(plan.get("text"))
            result = event.get_result()
            if result is None or result.chain is None:
                return
            chain = result.chain

            # ---- 前缀：引用必须是第一个组件，然后才是 @ ----
            # 多引用：模型可在正文不同位置写多个 〔引用:N〕，解析层已把它们切成
            # 若干段。这里让主链只保留第一段，其余段落交给 after_message_sent
            # 逐条带上各自的引用发出去，绕开平台「引用只挂第一条」的限制。
            segments = plan.get("segments") or []
            if segments:
                # 相邻的引用标签会切出一个只有空格/换行的段。它要是被当成主消息，
                # AstrBot 会判定空消息跳过，排在后面的正文也永远发不出去。
                segments = [s for s in segments if (s.get("text") or "").strip()]
            multi = len(segments) > 1
            head_reply = (
                segments[0].get("reply_id") if segments else plan.get("reply_id")
            )

            prefix = []
            if head_reply and not (chain and isinstance(chain[0], Comp.Reply)):
                comp = make_reply(head_reply)
                if comp is not None:
                    prefix.append(comp)
                else:
                    logger.warning("[quote_tag] 构造引用组件失败，本次跳过挂引用")
            for uid in plan.get("ats") or []:
                comp = make_at(uid)
                if comp is not None:
                    prefix.append(comp)
            if prefix:
                chain[0:0] = prefix

            # ---- 附件：表情包图片 + QQ 表情组件 ----
            # 主链正文收成第一段有内容的文本，其余段落已排队等主消息发完再发
            if segments:
                self._collapse_chain_text(chain, segments[0].get("text"))

            attach = []
            mode = self._c("sticker_send_mode", "append")
            stickers = plan.get("stickers") or []
            if mode != "separate":
                for s in stickers:
                    comp = make_image(s["path"], event.get_platform_name())
                    if comp is not None:
                        attach.append(comp)
            for f in plan.get("faces") or []:
                comp = make_face(f["id"])
                if comp is not None:
                    attach.append(comp)

            # 模型照抄图片占位符时，把真图当图片发出去，别让它变成一串路径文本
            for p in plan.get("images") or []:
                comp = make_image(p, event.get_platform_name())
                if comp is not None:
                    attach.append(comp)

            if attach:
                if mode == "prepend":
                    idx = len(prefix)  # 插在引用/@ 后面、正文前面
                    chain[idx:idx] = attach
                else:
                    chain.extend(attach)

            # ---- 留给 after_message_sent 的活儿 ----
            todo = {}
            if multi:
                todo["quote_segments"] = [
                    {"reply_id": s.get("reply_id"), "text": s.get("text") or ""}
                    for s in segments[1:]
                ]
            if mode == "separate" and stickers:
                todo["stickers"] = stickers
            if plan.get("reactions"):
                todo["reactions"] = plan["reactions"]
            if plan.get("pokes"):
                todo["pokes"] = plan["pokes"]
            # 小玩法：骰子/猜拳必须等主消息发完再执行，
            # 骰子是额外的平台原生组件消息，猜拳是邀请/判定文本
            if plan.get("dice"):
                todo["dice"] = plan["dice"]
            if plan.get("rps"):
                todo["rps"] = plan["rps"]
            if todo:
                # 正常情况下 after_message_sent 会把这条待办取走。但如果发送环节
                # 直接抛异常，那个钩子就不会触发，待办会一直留在这里。
                # 加个上限，宁可丢掉最老的待办，也不能让字典无限长。
                if len(self._pending) > 100:
                    for k in list(self._pending)[:50]:
                        self._pending.pop(k, None)
                self._pending[id(event)] = todo

            # 用完即清。分段发送时这个钩子可能被触发多次，
            # 清掉能保证引用和表情包只挂在第一段上。
            event.set_extra(EXTRA_PLAN, None)
            event.set_extra(EXTRA_LEGACY_REPLY, None)
        except Exception as e:
            logger.warning(f"[quote_tag] on_decorating_result 处理失败: {e}")

    # ------------------------------------------------------------
    # 5. 发送后：单独发表情包 + 调协议端 API
    # ------------------------------------------------------------

    _SEG_FALLBACK_REGEX = r".*?(?:\([^)]*\)|[。？！~…\n]+)|.+$"
    _SEG_FALLBACK_CLEANUP = r"[。\n\n\r\n*]"

    def _seg_config(self):
        """读取 AstrBot 的自动分段设置，让补发的引用段和主消息看起来一样。"""
        seg = {}
        try:
            cfg = self.context.get_config()
            seg = (cfg.get("platform_settings") or {}).get("segmented_reply") or {}
        except Exception:
            seg = {}
        interval = str(seg.get("interval") or "1.5,3.5")
        try:
            lo, hi = [float(x) for x in interval.split(",")[:2]]
        except Exception:
            lo, hi = 1.5, 3.5
        if lo > hi:
            lo, hi = hi, lo
        try:
            threshold = int(seg.get("words_count_threshold", 10000) or 10000)
        except Exception:
            threshold = 10000
        return {
            "enable": bool(seg.get("enable", True)),
            "regex": seg.get("regex") or self._SEG_FALLBACK_REGEX,
            "cleanup": seg.get("content_cleanup_rule", self._SEG_FALLBACK_CLEANUP),
            "threshold": threshold,
            "interval": (lo, hi),
        }

    def _segmented_chunks(self, text):
        """按 AstrBot 的分段规则把一段文字拆成小气泡。"""
        text = (text or "").strip()
        if not text:
            return []
        cfg = self._seg_config()
        if not cfg["enable"] or len(text) > cfg["threshold"]:
            return [text]
        try:
            chunks = re.findall(cfg["regex"], text, re.DOTALL | re.MULTILINE)
        except re.error:
            chunks = re.findall(
                self._SEG_FALLBACK_REGEX, text, re.DOTALL | re.MULTILINE
            )
        out = []
        for chunk in chunks:
            chunk = (chunk or "").strip()
            if not chunk:
                continue
            if cfg["cleanup"]:
                try:
                    chunk = re.sub(cfg["cleanup"], "", chunk).strip()
                except re.error:
                    pass
            if chunk:
                out.append(chunk)
        return out or [text]

    @filter.after_message_sent()
    async def after_message_sent(self, event: AstrMessageEvent):
        todo = self._pending.pop(id(event), None)
        if not todo or not self._enabled():
            return
        try:
            seg_cfg = self._seg_config()
            for seg in todo.get("quote_segments") or []:
                rid = seg.get("reply_id")
                chunks = self._segmented_chunks(seg.get("text") or "")
                for idx, chunk in enumerate(chunks):
                    seg_chain = []
                    if idx == 0 and rid:
                        comp = make_reply(rid)
                        if comp is not None:
                            seg_chain.append(comp)
                    if chunk:
                        seg_chain.append(Comp.Plain(chunk))
                    if not seg_chain:
                        continue
                    if idx == 0:
                        await asyncio.sleep(random.uniform(0.8, 1.8))
                    else:
                        lo, hi = seg_cfg["interval"]
                        await asyncio.sleep(random.uniform(lo, hi))
                    await event.send(event.chain_result(seg_chain))
            for s in todo.get("stickers") or []:
                comp = make_image(s["path"], event.get_platform_name())
                if comp is not None:
                    await event.send(event.chain_result([comp]))
            for r in todo.get("reactions") or []:
                await self._call_action(event, "set_msg_emoji_like", {
                    "message_id": _maybe_int(r["message_id"]),
                    "emoji_id": str(r["emoji_id"]),
                })
            for uid in todo.get("pokes") or []:
                await self._poke(event, uid)
            # 小玩法：主消息发完之后再掷骰子 / 发起猜拳
            for expr in todo.get("dice") or []:
                await self._exec_dice(event, expr)
            for arg in todo.get("rps") or []:
                await self._exec_rps(event, arg)
        except Exception as e:
            logger.warning(f"[quote_tag] after_message_sent 处理失败: {e}")

    def _find_qzone_plugin(self):
        ctx = getattr(self, "context", None)
        getter = getattr(ctx, "get_registered_star", None)
        if not callable(getter):
            return None
        try:
            meta = getter(QZONE_STAR_NAME)
        except Exception:
            meta = None
        if meta is None:
            return None
        for obj in (getattr(meta, "star_cls", None), meta, getattr(meta, "instance", None)):
            if obj is not None and hasattr(obj, "trigger_proactive_now"):
                return obj
        return None

    async def _fire_lookpost(self, delay: float = 1.2):
        try:
            await asyncio.sleep(delay)
            plugin = self._find_qzone_plugin()
            if plugin is None:
                logger.warning("[quote_tag] lookpost skipped: qzone plugin not found")
                return
            ok = await plugin.trigger_proactive_now(reason="chat_tag")
            logger.info("[quote_tag] lookpost triggered ok=%s", ok)
        except Exception as e:
            logger.warning(f"[quote_tag] lookpost failed: {e}")

    @staticmethod
    def _client(event):
        """拿 aiocqhttp 的协议端 client，其他平台返回 None"""
        try:
            if event.get_platform_name() != "aiocqhttp":
                return None
            return getattr(event, "bot", None)
        except Exception:
            return None

    async def _call_action(self, event, action, payload):
        client = self._client(event)
        if client is None:
            logger.debug(f"[quote_tag] 当前平台不支持 {action}，跳过")
            return None
        try:
            return await client.api.call_action(action, **payload)
        except Exception as e:
            # 不同协议端(NapCat / Lagrange / LLOneBot)支持的动作不一样，
            # 失败只记一条日志，绝不影响正常回复
            logger.warning(f"[quote_tag] 调用 {action} 失败: {e}")
            return None

    async def _poke(self, event, user_id):
        """戳一戳的动作名各协议端不统一，依次试到成功为止"""
        client = self._client(event)
        if client is None:
            return
        gid = event.get_group_id()
        attempts = []
        if gid:
            attempts.append(("group_poke", {"group_id": _maybe_int(gid),
                                            "user_id": _maybe_int(user_id)}))
            attempts.append(("send_poke", {"group_id": _maybe_int(gid),
                                           "user_id": _maybe_int(user_id)}))
        attempts.append(("friend_poke", {"user_id": _maybe_int(user_id)}))
        attempts.append(("send_poke", {"user_id": _maybe_int(user_id)}))
        for action, payload in attempts:
            try:
                await client.api.call_action(action, **payload)
                return
            except Exception:
                continue
        logger.warning("[quote_tag] 所有戳一戳动作都失败了，可能协议端不支持")

    # ------------------------------------------------------------
    # 指令
    # ------------------------------------------------------------

    @filter.command_group("qt")
    def qt(self):
        pass

    @qt.command("status")
    async def qt_status(self, event: AstrMessageEvent):
        """看插件当前状态"""
        tags = self._enabled_tags()
        on = [TAG_LABELS[k] for k in ALL_TAG_KEYS if tags.get(k)]
        avail = len(self.store.available())
        s = self._stats
        yield event.plain_result(
            f"quote_tag v{PLUGIN_VERSION}\n"
            f"总开关: {'开' if self._enabled() else '关'}\n"
            f"启用标签: {'、'.join(on) or '无'}\n"
            f"表情包可用: {avail} 个\n"
            f"注入位置: {self._c('injection_position', 'after_user_input')}\n"
            f"累计解析: {s['parsed']} 次(引用 {s['quote']} / 表情包 {s['sticker']} / "
            f"表情 {s['face']} / 未命中 {s['miss']})"
        )

    @qt.command("buffer")
    async def qt_buffer(self, event: AstrMessageEvent):
        """看当前会话的最近消息缓冲区，确认序号和消息对不对得上"""
        buf = self._buffers.get(event.unified_msg_origin)
        if not buf:
            yield event.plain_result("当前会话缓冲区是空的。")
            return
        recent = list(buf)[-self._window():]
        lines = [f"[{i['seq']}] {i['sender']}: {i['text']}" for i in recent]
        yield event.plain_result("当前缓冲区：\n" + "\n".join(lines))

    @qt.command("stickers")
    async def qt_stickers(self, event: AstrMessageEvent):
        """列出可用表情包"""
        avail = self.store.available()
        if not avail:
            yield event.plain_result(
                "表情包库是空的。去 WebUI 的「标签控制台」上传，"
                f"或者直接把图片丢进 {os.path.join(self.data_dir, 'stickers')}。"
            )
            return
        names = "、".join(sorted(avail.keys()))
        yield event.plain_result(f"可用表情包（{len(avail)} 个）：\n{names}")

    @qt.command("test")
    async def qt_test(self, event: AstrMessageEvent):
        """试解析一段文本，看标签能不能被认出来"""
        # 不用带类型的形参接收，因为要测的文本里常常有空格，
        # 走指令参数解析只能拿到第一段。直接从原文里切。
        raw = (event.message_str or "").strip()
        idx = raw.find("test")
        text = raw[idx + 4:].strip() if idx >= 0 else ""
        if not text:
            yield event.plain_result("用法：/qt test 〔引用:1〕在吗〔表情包:无语〕")
            return
        buf = self._buffers.get(event.unified_msg_origin) or []
        recent = list(buf)[-self._window():]
        ctx = self._parse_ctx(
            {i["seq"]: i["message_id"] for i in recent},
            {i["seq"]: i["sender_id"] for i in recent},
            audience=self._sticker_audience(event),
        )
        res = parse(text, ctx, self._parse_opts())
        lines = [f"清洗后正文: {res.text or '(空)'}"]
        if res.reply_id:
            lines.append(f"引用: {res.reply_id}")
        if res.ats:
            lines.append(f"艾特: {', '.join(res.ats)}")
        if res.stickers:
            lines.append(f"表情包: {', '.join(s['name'] for s in res.stickers)}")
        if res.faces:
            lines.append(f"QQ 表情: {', '.join(f['name'] for f in res.faces)}")
        if res.reactions:
            lines.append(f"贴表情: {', '.join(r['name'] for r in res.reactions)}")
        if res.pokes:
            lines.append(f"戳: {', '.join(res.pokes)}")
        for m in res.misses:
            lines.append(f"× {m['raw']} -> {m['reason']}")
        yield event.plain_result("\n".join(lines))

    @qt.command("sync")
    async def qt_sync(self, event: AstrMessageEvent):
        """重新扫描表情包目录"""
        added, missing = self.store.sync(auto_import=self._c("sticker_auto_import", True))
        yield event.plain_result(f"扫描完成：新增 {added} 个，文件缺失 {missing} 个。")

    # ------------------------------------------------------------
    # WebUI 后端 API
    # ------------------------------------------------------------

    def _register_web_api(self):
        reg = getattr(self.context, "register_web_api", None)
        if not callable(reg):
            logger.warning("[quote_tag] 当前 AstrBot 版本不支持插件 Pages，"
                           "WebUI 控制台不可用，配置仍可在插件配置里改")
            return
        routes = [
            ("state", self.api_state, ["GET"], "读取状态和配置"),
            ("config/save", self.api_config_save, ["POST"], "保存配置"),
            ("prompt/preview", self.api_prompt_preview, ["GET"], "预览注入的提示词"),
            ("stickers", self.api_stickers, ["GET"], "表情包列表"),
            ("stickers/duplicates", self.api_stickers_duplicates, ["GET"], "扫描重复表情包"),
            ("stickers/duplicates/resolve", self.api_stickers_duplicates_resolve, ["POST"], "去重：保留一个删除其余"),
            ("stickers/thumb", self.api_sticker_thumb, ["GET"], "表情包缩略图"),
            ("stickers/update", self.api_sticker_update, ["POST"], "修改表情包"),
            ("stickers/delete", self.api_sticker_delete, ["POST"], "删除表情包"),
            ("stickers/upload", self.api_sticker_upload, ["POST"], "上传表情包"),
            ("stickers/sync", self.api_sticker_sync, ["POST"], "重新扫描目录"),
            ("stickers/curate", self.api_stickers_curate, ["POST"], "按推荐保留约 N 个，其余禁用"),
            ("logs", self.api_logs, ["GET"], "最近解析记录"),
            ("buffers", self.api_buffers, ["GET"], "会话缓冲区"),
            ("parse/test", self.api_parse_test, ["POST"], "试解析"),
        ]
        ok = 0
        for path, handler, methods, desc in routes:
            try:
                reg(f"/{PLUGIN_NAME}/{path}", handler, methods, desc)
                ok += 1
            except Exception as e:
                logger.warning(f"[quote_tag] 注册 API /{path} 失败: {e}")
        logger.info(f"[quote_tag] WebUI 控制台已就绪（{ok}/{len(routes)} 个接口）")

    @staticmethod
    def _ok(**kw):
        from quart import jsonify
        return jsonify(dict(ok=True, **kw))

    @staticmethod
    def _err(msg, code=400):
        from quart import jsonify
        return jsonify({"ok": False, "error": str(msg)}), code

    @staticmethod
    async def _body():
        from quart import request
        try:
            return await request.get_json(force=True, silent=True) or {}
        except Exception:
            return {}

    async def api_state(self):
        cfg = {k: self._c(k) for k in sorted(EDITABLE_KEYS)}
        return self._ok(
            version=PLUGIN_VERSION,
            enabled=self._enabled(),
            config=cfg,
            defaults=CONFIG_DEFAULTS,
            tag_labels=TAG_LABELS,
            tag_order=ALL_TAG_KEYS,
            stats=dict(self._stats),
            sticker_dir=os.path.join(self.data_dir, "stickers"),
            sticker_count=len(self.store.data.get("stickers", {})),
            sticker_available=len(self.store.available()),
            sessions=len(self._buffers),
        )

    async def api_config_save(self):
        body = await self._body()
        patch = body.get("config") if isinstance(body.get("config"), dict) else body
        if not isinstance(patch, dict):
            return self._err("请求体不是对象")
        applied, rejected = {}, []
        for k, v in patch.items():
            if k not in EDITABLE_KEYS:
                rejected.append(k)
                continue
            try:
                self.config[k] = self._coerce(k, v)
                applied[k] = self.config[k]
            except Exception as e:
                rejected.append(f"{k}({e})")
        try:
            self.config.save_config()
        except Exception as e:
            return self._err(f"配置写盘失败: {e}", 500)
        return self._ok(applied=applied, rejected=rejected)

    @staticmethod
    def _coerce(key, value):
        if key.startswith("enable_") or key in ("inject_context_list", "inject_context_list_private", "show_sender_id",
                                                "sticker_fuzzy_match", "sticker_auto_import",
                                                "loose_brackets"):
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on")
            return bool(value)
        if key in ("context_window_size", "context_preview_len",
                   "sticker_max_per_message", "sticker_list_max", "debug_log_size"):
            return max(1, int(value))
        if key == "injection_position":
            v = str(value)
            return v if v in ("system_prepend", "system_append", "after_user_input") \
                else "after_user_input"
        if key == "sticker_send_mode":
            v = str(value)
            return v if v in ("append", "prepend", "separate") else "append"
        if key == "sticker_list_style":
            v = str(value)
            return v if v in ("names", "names_with_desc", "off") else "names_with_desc"
        if key == "face_mode":
            v = str(value)
            return v if v in ("emoji", "component") else "emoji"
        return str(value)

    async def api_prompt_preview(self):
        return self._ok(
            rule_prompt=self.build_rule_prompt(audience="all"),
            position=self._c("injection_position", "after_user_input"),
            sticker_listing=self.store.prompt_list(
                self._c("sticker_list_style", "names_with_desc"),
                self._c("sticker_list_max", 50),
                audience="all"),
        )

    async def api_stickers(self):
        return self._ok(stickers=self.store.to_list(),
                        dir=os.path.join(self.data_dir, "stickers"))

    async def api_sticker_thumb(self):
        from quart import request
        name = request.args.get("name", "")
        if not name:
            return self._err("缺少 name")
        url = self.store.thumb_data_url(name)
        if not url:
            return self._err("没有可用预览", 404)
        return self._ok(name=name, data_url=url)

    async def api_sticker_update(self):
        body = await self._body()
        name = body.get("name")
        if not name:
            return self._err("缺少 name")
        try:
            final = self.store.update(name, body)
        except KeyError:
            return self._err(f"表情包「{name}」不存在", 404)
        except Exception as e:
            return self._err(e)
        return self._ok(name=final)

    async def api_sticker_delete(self):
        body = await self._body()
        name = body.get("name")
        if not name:
            return self._err("缺少 name")
        try:
            self.store.delete(name, remove_file=bool(body.get("remove_file", True)))
        except KeyError:
            return self._err(f"表情包「{name}」不存在", 404)
        except Exception as e:
            return self._err(e)
        return self._ok(name=name)

    async def api_sticker_upload(self):
        from quart import request
        try:
            files = await request.files
        except Exception as e:
            return self._err(f"读取上传文件失败: {e}")
        f = files.get("file")
        if f is None:
            return self._err("没有收到文件")
        raw = f.read()
        if not raw:
            return self._err("文件是空的")
        if len(raw) > 10 * 1024 * 1024:
            return self._err("单个文件请控制在 10MB 以内")
        fn = f.filename or "sticker.png"
        try:
            if fn.lower().endswith(".zip"):
                added = self.store.import_zip(raw, fn)
                if not added:
                    return self._err("zip 里没有找到可用图片")
                return self._ok(added=added)
            form = await request.form
            name = self.store.add_bytes(raw, fn, name=(form.get("name") or None))
            return self._ok(added=[name])
        except Exception as e:
            return self._err(e)

    async def api_sticker_sync(self):
        added, missing = self.store.sync(auto_import=self._c("sticker_auto_import", True))
        return self._ok(added=added, missing=missing,
                        stickers=self.store.to_list())

    async def api_stickers_curate(self):
        try:
            body = await self._body()
            keep = max(1, min(500, int(body.get("keep") or 50)))
        except Exception:
            keep = 50
        try:
            result = self.store.curate(keep)
            return self._ok(**result, stickers=self.store.to_list())
        except Exception as e:
            logger.warning(f"[quote_tag] 按推荐保留失败: {e}")
            return self._err(f"整理失败: {e}")

    async def api_stickers_duplicates(self):
        """扫描表情包库，返回内容相同的重复组列表。"""
        try:
            groups = self.store.scan_duplicates()
            total = sum(len(g["items"]) for g in groups)
            dup_count = total - len(groups)
            return self._ok(groups=groups, total=total, dup_count=dup_count)
        except Exception as e:
            logger.warning(f"[quote_tag] 扫描重复表情包失败: {e}")
            return self._err(f"扫描失败: {e}")

    async def api_stickers_duplicates_resolve(self):
        """去重：保留 keep，删除 remove 列表里的名字。"""
        body = await self._body()
        keep = str(body.get("keep") or "").strip()
        remove = body.get("remove") or []
        if not keep:
            return self._err("缺少 keep 参数")
        if not isinstance(remove, list) or not remove:
            return self._err("缺少 remove 列表")
        remove = [str(n) for n in remove if str(n).strip()]
        try:
            removed_count, removed = self.store.resolve_duplicates(keep, remove)
            return self._ok(removed=removed, removed_count=removed_count,
                            stickers=self.store.to_list())
        except KeyError:
            return self._err(f"保留项「{keep}」不存在")
        except ValueError as e:
            return self._err(str(e))
        except Exception as e:
            logger.warning(f"[quote_tag] 去重执行失败: {e}")
            return self._err(f"去重失败: {e}")

    async def api_logs(self):
        return self._ok(logs=list(self._debug_log), stats=dict(self._stats))

    async def api_buffers(self):
        out = []
        for umo, buf in list(self._buffers.items())[:40]:
            recent = list(buf)[-self._window():]
            out.append({"umo": umo, "count": len(buf), "recent": recent})
        return self._ok(buffers=out, window=self._window())

    async def api_parse_test(self):
        body = await self._body()
        text = str(body.get("text") or "")
        if not text:
            return self._err("缺少 text")
        umo = body.get("umo")
        buf = self._buffers.get(umo) if umo else None
        if buf:
            recent = list(buf)[-self._window():]
            seq_msg = {i["seq"]: i["message_id"] for i in recent}
            seq_user = {i["seq"]: i["sender_id"] for i in recent}
        else:
            # 没指定会话就造一批假序号，只验证标签本身写对了没
            seq_msg = {i: f"fake_msg_{i}" for i in range(1, 16)}
            seq_user = {i: f"fake_user_{i}" for i in range(1, 16)}
        res = parse(text, self._parse_ctx(seq_msg, seq_user, audience="all"), self._parse_opts())
        return self._ok(result=res.to_dict(), simulated=not bool(buf))

    # ------------------------------------------------------------

    async def terminate(self):
        if getattr(self, "_scan_task", None):
            self._scan_task.cancel()
            try:
                await asyncio.wait_for(
                    asyncio.gather(self._scan_task, return_exceptions=True), timeout=5)
            except Exception:
                pass
        try:
            self.store.save()
        except Exception:
            pass
        self._buffers.clear()
        self._seq_counter.clear()
        self._pending.clear()
        self._debug_log.clear()