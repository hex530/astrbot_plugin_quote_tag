# -*- coding: utf-8 -*-
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tag_engine import parse, DEFAULT_EMOJI_MAP

ctx = {
    "seq_to_msg_id": {1: "m1", 2: "m2", 3: "m3"},
    "seq_to_user_id": {1: "u1", 2: "u2", 3: "u3"},
    "resolve_sticker": lambda n: None,
    "emoji_map": DEFAULT_EMOJI_MAP,
    "face_id_map": {"赞": 76, "笑哭": 182},
}
ALL_ON = {"enabled": {k: True for k in ("quote", "sticker", "face", "at", "react", "poke", "dice", "rps")}}

P = F = 0
def ck(label, got, want):
    global P, F
    if got == want:
        P += 1
    else:
        F += 1
        print("  x", label, "| got", got, "| want", want)

r = parse("〔引用:2〕在的在的", ctx, ALL_ON)
ck("单引用 reply_id", r.reply_id, "m2")
ck("单引用 段数", len(r.segments), 1)
ck("单引用 段内容", r.segments, [{"reply_id": "m2", "text": "在的在的"}])
ck("单引用 正文", r.text, "在的在的")

r = parse("你好〔引用:1〕在吗〔引用:2〕嗯嗯", ctx, ALL_ON)
ck("多引用 reply_id取首个", r.reply_id, "m1")
ck("多引用 replies数", len(r.replies), 2)
ck("多引用 段数", len(r.segments), 3)
ck("多引用 段1", r.segments[0], {"reply_id": None, "text": "你好"})
ck("多引用 段2", r.segments[1], {"reply_id": "m1", "text": "在吗"})
ck("多引用 段3", r.segments[2], {"reply_id": "m2", "text": "嗯嗯"})
ck("多引用 正文清空占位", r.text, "你好在吗嗯嗯")

r = parse("〔引用:3〕第一句〔引用:1〕第二句", ctx, ALL_ON)
ck("头引用+多 段数", len(r.segments), 2)
ck("头引用+多 段1", r.segments[0], {"reply_id": "m3", "text": "第一句"})
ck("头引用+多 段2", r.segments[1], {"reply_id": "m1", "text": "第二句"})

r = parse("没有引用", ctx, ALL_ON)
ck("无引用 段数", len(r.segments), 0)

print("PASS", P, "FAIL", F)
sys.exit(1 if F else 0)
