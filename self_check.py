# -*- coding: utf-8 -*-
"""
自检脚本。不需要装 AstrBot，直接跑就行：

    python self_check.py

改了 tag_engine 或 sticker_store 之后跑一遍，能挡掉大部分手滑。
main.py 依赖 astrbot，这里只对它做语法检查。
"""

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from tag_engine import DEFAULT_EMOJI_MAP, match_name, parse  # noqa: E402
from sticker_store import StickerStore  # noqa: E402

PASS = FAIL = 0


def check(label, got, want):
    global PASS, FAIL
    if got == want:
        PASS += 1
    else:
        FAIL += 1
        print(f"  x {label}\n      得到 {got!r}\n      期望 {want!r}")


def ctx(stickers=None):
    stickers = stickers or {"无语": "/tmp/wuyu.gif", "摸头": "/tmp/motou.png"}

    def resolve(name):
        return {"name": name, "path": stickers[name]} if name in stickers else None

    return {
        "seq_to_msg_id": {1: "m1", 2: "m2", 3: "m3"},
        "seq_to_user_id": {1: "u1", 2: "u2", 3: "u3"},
        "resolve_sticker": resolve,
        "emoji_map": DEFAULT_EMOJI_MAP,
        "face_id_map": {"赞": 76, "笑哭": 182},
    }


ALL_ON = {"enabled": {k: True for k in
                      ("quote", "sticker", "face", "at", "react", "poke",
                       "dice", "rps")}}


def main():
    print("标签解析")

    r = parse("〔引用:2〕在的在的", ctx(), ALL_ON)
    check("引用 -> message_id", r.reply_id, "m2")
    check("引用标签被清掉", r.text, "在的在的")

    r = parse("哈哈哈〔表情包:无语〕", ctx(), ALL_ON)
    check("表情包命中", [s["name"] for s in r.stickers], ["无语"])
    check("表情包标签被清掉", r.text, "哈哈哈")

    # 「表情包」是「表情」的前缀，扫描顺序错了这里就会炸
    r = parse("〔表情包:摸头〕〔表情:笑哭〕", ctx(), ALL_ON)
    check("表情包不被表情标签吃掉", [s["name"] for s in r.stickers], ["摸头"])
    check("表情原地变 emoji", r.text, "😂")

    check("方括号容错", parse("[引用:1] x", ctx(), ALL_ON).reply_id, "m1")
    check("方头括号容错", parse("【引用:3】x", ctx(), ALL_ON).reply_id, "m3")
    check("圆括号容错", parse("(引用:2) x", ctx(), ALL_ON).reply_id, "m2")
    check("全角冒号容错", parse("〔引用：2〕x", ctx(), ALL_ON).reply_id, "m2")
    check("英文关键词", parse("〔reply:1〕x", ctx(), ALL_ON).reply_id, "m1")

    r = parse("[引用:1]严格模式", ctx(), dict(ALL_ON, loose_brackets=False))
    check("严格模式不认方括号", r.reply_id, None)
    check("严格模式下标签原样留着", r.text, "[引用:1]严格模式")

    r = parse("〔引用:99〕越界", ctx(), ALL_ON)
    check("越界序号不挂引用", r.reply_id, None)
    check("越界标签仍被清掉", r.text, "越界")
    check("越界记进 misses", r.misses[0]["tag"], "quote")

    r = parse("〔表情包:根本没有这个〕嗯", ctx(), ALL_ON)
    check("库里没有的表情包被丢掉", r.stickers, [])
    check("表情包标签不外泄", r.text, "嗯")

    r = parse("带描述〔表情包:随便(在角落哭)〕", ctx({"随便(在角落哭)": "/tmp/x"}), ALL_ON)
    check("带括号描述的表情包命中", [s["name"] for s in r.stickers], ["随便(在角落哭)"])
    check("带括号描述的表情包标签被清掉", r.text, "带描述")

    r = parse("未知〔表情包:Image_123(在角落哭)〕", ctx(), ALL_ON)
    check("带括号描述的未知表情包不外泄", r.text, "未知")

    r = parse("〔表情包:无语〕〔表情包:摸头〕", ctx(), dict(ALL_ON, sticker_max=1))
    check("超出上限只留一个", len(r.stickers), 1)

    r = parse("〔引用:1〕a〔引用:2〕b", ctx(), ALL_ON)
    check("多个引用只认第一个", r.reply_id, "m1")
    check("多余引用也被清掉", r.text, "ab")

    r = parse("〔艾特:2〕看这个〔戳:3〕", ctx(), ALL_ON)
    check("艾特", r.ats, ["u2"])
    check("戳一戳", r.pokes, ["u3"])

    r = parse("〔贴:3:赞〕", ctx(), ALL_ON)
    check("贴表情", r.reactions,
          [{"message_id": "m3", "emoji_id": "76", "name": "赞"}])

    r = parse("〔表情:76〕", ctx(), dict(ALL_ON, face_mode="component"))
    check("纯数字当表情 ID", r.faces, [{"name": "76", "id": 76}])

    print("小玩法（骰子/猜拳）")

    r = parse("来一把〔骰子:2d6〕", ctx(), ALL_ON)
    check("骰子表达式", r.dice, ["2d6"])
    check("骰子标签被清掉", r.text, "来一把")

    r = parse("〔骰子:20〕〔骰子:1〕", ctx(), ALL_ON)
    check("多组骰子", r.dice, ["20", "1"])

    r = parse("〔骰子〕空", ctx(), ALL_ON)
    check("空骰子表达式记 misses", r.misses[0]["tag"], "dice")
    check("空骰子不产出", r.dice, [])
    check("空骰子标签被清掉", r.text, "空")

    r = parse("来〔猜拳〕", ctx(), ALL_ON)
    check("猜拳邀请（无参数）", r.rps, [""])
    check("猜拳标签被清掉", r.text, "来")

    r = parse("〔猜拳:石头〕", ctx(), ALL_ON)
    check("猜拳文字出拳", r.rps, ["石头"])

    r = parse("〔rps:剪刀〕", ctx(), ALL_ON)
    check("猜拳英文关键词", r.rps, ["剪刀"])

    r = parse("〔骰子:2d6〕〔猜拳〕", ctx(), ALL_ON)
    check("骰子+猜拳同屏共存", (r.dice, r.rps), (["2d6"], [""]))

    off = {"enabled": {"quote": False, "sticker": True, "face": True,
                       "at": True, "react": True, "poke": True,
                       "dice": False, "rps": False}}
    r = parse("〔骰子:2d6〕〔猜拳〕关掉了", ctx(), off)
    check("关掉的玩法不处理不清洗", r.text, "〔骰子:2d6〕〔猜拳〕关掉了")
    check("关掉的玩法不产出", (r.dice, r.rps), ([], []))

    r = parse("〔引用:1〕\n\n\n下面空了好几行  \n", ctx(), ALL_ON)
    check("空行和行尾空格被收拾干净", r.text, "下面空了好几行")

    r = parse("normal text, no tags", ctx(), ALL_ON)
    check("没有标签时原文不动", r.text, "normal text, no tags")
    check("没有标签时不算 touched", r.touched, False)

    print("名字匹配")
    cands = {"无语": ["翻白眼", "醉了"], "摸头": []}
    check("精确", match_name("无语", cands), "无语")
    check("别名", match_name("翻白眼", cands), "无语")
    check("大小写空格无关", match_name(" 摸 头 ", cands), "摸头")
    check("模糊", match_name("摸头杀", cands, fuzzy=True), "摸头")
    check("关掉模糊就不猜", match_name("完全不像", cands, fuzzy=False), None)

    print("表情包库")
    tmp = tempfile.mkdtemp(prefix="qt_test_")
    try:
        store = StickerStore(tmp)
        png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
        check("上传后入库", store.add_bytes(png, "开心.png"), "开心")
        check("可用列表", list(store.available().keys()), ["开心"])
        store.update("开心", {"aliases": "高兴, 乐", "desc": "咧嘴笑"})
        hit = store.resolve("高兴")
        check("别名能查到", hit and hit["name"], "开心")
        check("清单带描述", store.prompt_list("names_with_desc"), "开心(开心)")
        hit = store.resolve("开心(咧嘴笑)")
        check("清单里的带描述名字能解析", hit and hit["name"], "开心")
        hit = store.resolve("开心（咧嘴笑）")
        check("全角括号描述也能解析", hit and hit["name"], "开心")
        hit = store.resolve("Image_999(咧嘴笑)")
        check("只有描述相同也能兜底", hit and hit["name"], "开心")
        r = parse("测试〔表情包:开心(咧嘴笑)〕", {"resolve_sticker": store.resolve}, ALL_ON)
        check("带括号描述的表情包端到端", [s["name"] for s in r.stickers], ["开心"])
        check("带括号描述的标签被清掉", r.text, "测试")
        check("改名", store.update("开心", {"name": "大笑"}), "大笑")
        store.update("大笑", {"enabled": False})
        check("停用后不可用", store.available(), {})
        store.update("大笑", {"enabled": True})

        with open(os.path.join(store.dir, "手动放的.png"), "wb") as f:
            f.write(png)
        added, missing = store.sync()
        check("扫描收录手动放的图片", added, 1)
        check("扫描没有误报缺失", missing, 0)

        store2 = StickerStore(tmp)
        check("索引持久化", sorted(store2.data["stickers"]), ["大笑", "手动放的"])
        store2.delete("大笑")
        check("删除", "大笑" in store2.data["stickers"], False)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print("语法检查")
    import py_compile
    here = os.path.dirname(os.path.abspath(__file__))
    outdir = tempfile.mkdtemp(prefix="qt_pyc_")
    try:
        for fn in ("main.py", "tag_engine.py", "sticker_store.py"):
            try:
                py_compile.compile(os.path.join(here, fn), doraise=True,
                                   cfile=os.path.join(outdir, fn + "c"))
                check(fn, True, True)
            except Exception as e:
                check(fn, str(e), "编译通过")
    finally:
        shutil.rmtree(outdir, ignore_errors=True)

    print(f"\n通过 {PASS}，失败 {FAIL}")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
