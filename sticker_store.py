# -*- coding: utf-8 -*-
"""
sticker_store
=============
表情包库。图片文件和索引都放在 AstrBot 的 data 目录下，不放插件目录，
这样更新/重装插件不会把你攒的表情包冲掉。

目录结构::

    data/plugin_data/astrbot_plugin_quote_tag/
    ├─ stickers/          # 图片本体，文件名随意
    ├─ thumbs/            # WebUI 用的缩略图缓存，可以随时删
    └─ stickers.json      # 索引：名字、别名、描述、开关、使用次数

索引里的「名字」就是 LLM 要输出的那个名字(〔表情包:名字〕)，
所以起名要口语化、好联想，比如「无语」「摸头」「震惊」。

手动往 stickers/ 里丢图片也行，下次扫描会自动收录，
名字取文件名(去扩展名)。
"""

import base64
import json
import math
import os
import re
import shutil
import time
import zlib

try:
    from .tag_engine import match_name
except ImportError:  # pragma: no cover - 脱离包环境跑测试时
    from tag_engine import match_name

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
THUMB_MAX = 128
_SAFE_NAME = re.compile(r'[\\/:*?"<>|\r\n\t]')

# 同一个表达尽量归到一组，清单里每组只出一个代表，组内轮换。
# 关键词按长度优先匹配，避免「想」这种单字盖过「想你」。
STICKER_GROUPS = (
    ("装可怜", ("装可怜", "可怜", "委屈", "眼泪", "哭")),
    ("撒娇", ("撒娇", "黏人", "粘人", "不要走", "哼")),
    ("抱抱", ("抱抱", "贴贴", "抱")),
    ("亲亲", ("亲亲", "亲吻", "吻", "mua")),
    ("生气", ("生气", "凶", "训斥", "警告", "怒")),
    ("无语", ("无语", "沉默", "白眼", "汗")),
    ("晚安", ("晚安", "睡觉", "睡", "困")),
    ("想你", ("想你", "思念", "想")),
    ("可爱", ("可爱", "卖萌", "萌")),
    ("摸头", ("摸头", "摸")),
    ("开心", ("开心", "笑", "高兴", "欣喜")),
    ("害羞", ("害羞", "脸红", "羞")),
    ("吃醋", ("吃醋", "占有", "醋")),
    ("安慰", ("安慰", "别难过")),
    ("拒绝", ("拒绝", "不行", "不要")),
    ("等消息", ("等消息", "消息", "回复", "在吗")),
    ("亲密", ("亲密", "暧昧", "调情")),
)

QUERY_SYNONYMS = {
    "猫猫": "小猫",
    "猫咪": "小猫",
    "喵喵": "小猫",
    "狗狗": "小狗",
    "修勾": "小狗",
}


class StickerStore:
    def __init__(self, base_dir, logger=None):
        self.base = str(base_dir)
        self.dir = os.path.join(self.base, "stickers")
        self.thumb_dir = os.path.join(self.base, "thumbs")
        self.index_path = os.path.join(self.base, "stickers.json")
        self.log = logger
        self.data = {"version": 1, "stickers": {}}
        os.makedirs(self.dir, exist_ok=True)
        os.makedirs(self.thumb_dir, exist_ok=True)
        self._load()

    # ---------------- 持久化 ----------------

    def _load(self):
        if os.path.isfile(self.index_path):
            try:
                with open(self.index_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict) and isinstance(loaded.get("stickers"), dict):
                    self.data = loaded
            except Exception as e:
                self._warn(f"表情包索引读取失败，按空库处理: {e}")

    def save(self):
        try:
            tmp = self.index_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.index_path)
            return True
        except Exception as e:
            self._warn(f"表情包索引写入失败: {e}")
            return False

    def _warn(self, msg):
        if self.log:
            try:
                self.log.warning(f"[quote_tag] {msg}")
            except Exception:
                pass

    # ---------------- 扫描 / 同步 ----------------

    def sync(self, auto_import=True):
        """
        和磁盘对账，返回 (新增数, 失效数)。
        - 磁盘上有、索引里没有 -> 按文件名收录(auto_import 为真时)
        - 索引里有、磁盘上文件没了 -> 标记 missing，不直接删记录，
          免得你只是临时把图片挪走了就丢掉别名和描述
        """
        added = missing = 0
        stickers = self.data.setdefault("stickers", {})
        try:
            files = sorted(os.listdir(self.dir))
        except Exception as e:
            self._warn(f"表情包目录读取失败: {e}")
            return 0, 0

        known_files = {v.get("file") for v in stickers.values()}
        if auto_import:
            for fn in files:
                if os.path.splitext(fn)[1].lower() not in IMAGE_EXTS:
                    continue
                if fn in known_files:
                    continue
                name = self._unique_name(os.path.splitext(fn)[0])
                stickers[name] = {
                    "file": fn, "aliases": [], "desc": "",
                    "enabled": True, "uses": 0,
                    "added_at": int(time.time()),
                    "emotion": "", "scope": "owner",
                }
                added += 1

        for name, meta in stickers.items():
            exists = os.path.isfile(os.path.join(self.dir, meta.get("file", "")))
            was_missing = bool(meta.get("missing"))
            meta["missing"] = not exists
            if not exists and not was_missing:
                missing += 1
        if added or missing:
            self.save()
        return added, missing

    def _unique_name(self, base):
        base = (_SAFE_NAME.sub("", base) or "表情").strip()
        stickers = self.data.get("stickers", {})
        if base not in stickers:
            return base
        i = 2
        while f"{base}{i}" in stickers:
            i += 1
        return f"{base}{i}"

    # ---------------- 查询 ----------------

    @staticmethod
    def _scope_of(meta):
        scope = str((meta or {}).get("scope") or "owner").strip().lower()
        return scope if scope in ("owner", "private", "group", "all") else "owner"

    @classmethod
    def _scope_allows(cls, meta, audience):
        if not audience or audience == "all":
            return True
        scope = cls._scope_of(meta)
        if scope == "all":
            return True
        if scope == "owner":
            return audience == "owner"
        if scope == "private":
            return audience in ("owner", "private")
        if scope == "group":
            return audience == "group"
        return audience == "owner"

    def available(self, audience=None):
        """可用(启用且文件存在)的 {名字: meta}；audience 不为空时按使用范围过滤。"""
        out = {n: m for n, m in self.data.get("stickers", {}).items()
               if m.get("enabled", True) and not m.get("missing")}
        if audience and audience != "all":
            out = {
                n: m for n, m in out.items()
                if self._scope_allows(m, audience)
            }
        return out

    @staticmethod
    def _split_desc_suffix(name):
        """把提示词里的「名字(描述)」拆开；拆不出就只返回原文。"""
        text = str(name or "").strip()
        m = re.match(r"^(.*?)\s*[（(]([^（）()]*)[）)]\s*$", text)
        if not m:
            return text, ""
        base = m.group(1).strip() or text
        return base, m.group(2).strip()

    def resolve(self, name, fuzzy=True, audience="all"):
        """LLM 给的名字/表达 -> {"name","path"}，找不到或超出使用范围返回 None。"""
        q = str(name or "").strip()
        if not q:
            return None
        avail = self.available(audience)
        if not avail:
            return None
        cands = {n: m.get("aliases") or [] for n, m in avail.items()}
        base, desc = self._split_desc_suffix(q)
        queries = [q]
        if base and base != q:
            queries.append(base)

        # 先精确试：完整名字 -> 去掉(描述)后的名字；再按原逻辑做模糊。
        hit = None
        for query in queries:
            hit = match_name(query, cands, fuzzy=False)
            if hit:
                break
        if not hit:
            for query in queries:
                hit = match_name(query, cands, fuzzy=fuzzy)
                if hit:
                    break
        # 表情包清单的括号描述也可以当表达，兜底找一张同情绪的图。
        if not hit and desc:
            hit = self._resolve_by_meaning(desc, avail)
        if not hit:
            hit = self._resolve_by_meaning(q, avail)
        if not hit:
            return None
        return {"name": hit, "path": os.path.join(self.dir, avail[hit]["file"])}

    @staticmethod
    def _desc_group(desc):
        text = str(desc or "")
        if not text:
            return ""
        best, best_len = "", 0
        for label, words in STICKER_GROUPS:
            for w in words:
                if w and w in text and len(w) > best_len:
                    best, best_len = label, len(w)
        return best

    @classmethod
    def _group_of(cls, meta):
        emotion = str((meta or {}).get("emotion") or "").strip()
        return emotion or cls._desc_group((meta or {}).get("desc"))

    @staticmethod
    def _sticker_score(meta, now=None):
        now = time.time() if now is None else now
        try:
            uses = int(meta.get("uses") or 0)
        except Exception:
            uses = 0
        score = 1.0 + math.log1p(max(0, uses)) * 2.0
        try:
            last = float(meta.get("last_used") or 0)
        except Exception:
            last = 0.0
        if last > 0:
            score += max(0.0, 1.0 - (now - last) / (30 * 86400)) * 2.0
        try:
            added = float(meta.get("added_at") or 0)
        except Exception:
            added = 0.0
        if added > 0:
            score += max(0.0, 1.0 - (now - added) / (14 * 86400)) * 1.5
        return score

    @staticmethod
    def _bigrams(text):
        s = re.sub(r"[\W_]+", "", str(text or "").lower())
        if len(s) < 2:
            return {s} if s else set()
        return {s[i:i + 2] for i in range(len(s) - 1)}

    def _resolve_by_meaning(self, query, avail=None):
        q = str(query or "").strip()
        if len(q) < 2:
            return None
        q = QUERY_SYNONYMS.get(q, q)
        avail = avail or self.available()
        if not avail:
            return None
        label = self._desc_group(q)
        members = []
        if label:
            members = [
                (n, m) for n, m in avail.items()
                if self._group_of(m) == label
                or self._desc_group(m.get("desc")) == label
            ]
        if not members:
            members = [
                (n, m) for n, m in avail.items()
                if q in str(m.get("emotion") or "")
            ]
        if not members:
            q_bg = self._bigrams(q)
            min_overlap = 2 if len(q_bg) >= 3 else 1
            scored = []
            for n, m in avail.items():
                d = str(m.get("desc") or "")
                overlap = len(q_bg & self._bigrams(d))
                if overlap >= min_overlap:
                    scored.append((overlap, n, m))
            scored.sort(key=lambda x: (-x[0], -self._sticker_score(x[2])))
            members = [(n, m) for _, n, m in scored[:5]]
        if not members:
            return None
        members = sorted(members, key=lambda kv: -self._sticker_score(kv[1]))[:5]
        idx = (int(time.time() // 600) + zlib.crc32(q.encode("utf-8"))) % len(members)
        hit = members[idx][0]
        if self.log:
            try:
                self.log.info(f"[quote_tag] 表情包语义匹配: {q} -> {hit}")
            except Exception:
                pass
        return hit

    def prompt_list(self, style="names", limit=50, audience="all"):
        """生成注入提示词用的“常用表情包”清单。

        只展示每组的高分代表，组内按时间轮换；完整库仍可通过名字或表达解析。
        """
        avail = self.available(audience)
        if not avail or style == "off":
            return ""
        now = time.time()
        limit = max(1, int(limit or 50))
        scored = {n: self._sticker_score(m, now) for n, m in avail.items()}
        groups = {}
        for n, m in avail.items():
            label = self._group_of(m) or ("name:" + n)
            groups.setdefault(label, []).append((n, m))
        bucket = int(now // 600)
        picked = []
        for label, members in groups.items():
            group_score = max(scored[n] for n, _ in members)
            top = sorted(members, key=lambda kv: -scored[kv[0]])[:3]
            if not top:
                continue
            idx = (bucket + zlib.crc32(label.encode("utf-8"))) % len(top)
            n, m = top[idx]
            picked.append((n, m, group_score))
        picked.sort(key=lambda x: -x[2])
        items = picked[:limit]
        if style == "names_with_desc":
            parts = []
            for n, m, _ in items:
                d = str(m.get("emotion") or "").strip() or self._desc_group(m.get("desc"))
                if not d:
                    d = str(m.get("desc") or "").strip()[:24]
                if len(d) > 24:
                    d = d[:24]
                parts.append(f"{n}({d})" if d else n)
            return "、".join(parts)
        return "、".join(n for n, _, _ in items)

    def curate(self, keep=50):
        """按情绪分组，每组先留高分代表，再用剩余名额补高频；其余只禁用不删除。"""
        keep = max(1, int(keep or 50))
        stickers = self.data.setdefault("stickers", {})
        enabled = {
            n: m for n, m in stickers.items()
            if m.get("enabled", True) and not m.get("missing")
        }
        if len(enabled) <= keep:
            return {"kept": len(enabled), "disabled": 0, "changed": False}
        now = time.time()
        groups = {}
        for n, m in enabled.items():
            label = self._group_of(m) or "其他"
            groups.setdefault(label, []).append((n, m))
        for label in groups:
            groups[label].sort(key=lambda kv: -self._sticker_score(kv[1], now))
        kept = []
        for label, members in groups.items():
            kept.append(members[0])
        if len(kept) > keep:
            kept.sort(key=lambda kv: -self._sticker_score(kv[1], now))
            kept = kept[:keep]
        else:
            remaining = keep - len(kept)
            queues = []
            for label, members in groups.items():
                if len(members) > 1:
                    queues.append(
                        (self._sticker_score(members[0][1], now), list(members[1:]))
                    )
            queues.sort(key=lambda x: -x[0])
            while remaining > 0 and queues:
                progressed = False
                for _, q in queues:
                    if not q:
                        continue
                    kept.append(q.pop(0))
                    remaining -= 1
                    progressed = True
                    if remaining <= 0:
                        break
                if not progressed:
                    break
        keep_names = {n for n, _ in kept}
        disabled = 0
        for n, m in enabled.items():
            if n not in keep_names:
                m["enabled"] = False
                disabled += 1
        for n, m in kept:
            m["enabled"] = True
        self.save()
        return {
            "kept": len(keep_names),
            "disabled": disabled,
            "changed": bool(disabled),
        }

    def bump(self, name):
        m = self.data.get("stickers", {}).get(name)
        if m is not None:
            m["uses"] = int(m.get("uses") or 0) + 1
            m["last_used"] = int(time.time())

    # ---------------- 增删改(给 WebUI 用) ----------------

    def add_bytes(self, raw, filename, name=None):
        ext = os.path.splitext(filename or "")[1].lower()
        if ext not in IMAGE_EXTS:
            raise ValueError(f"不支持的图片格式: {ext or '(无扩展名)'}")
        stem = _SAFE_NAME.sub("", os.path.splitext(os.path.basename(filename))[0])
        name = self._unique_name(name or stem or "表情")
        fn = f"{int(time.time() * 1000)}_{stem or 'sticker'}{ext}"
        with open(os.path.join(self.dir, fn), "wb") as f:
            f.write(raw)
        self.data.setdefault("stickers", {})[name] = {
            "file": fn, "aliases": [], "desc": "", "enabled": True,
            "uses": 0, "added_at": int(time.time()), "missing": False,
            "emotion": "", "scope": "owner",
        }
        self.save()
        return name

    def update(self, name, patch):
        stickers = self.data.setdefault("stickers", {})
        if name not in stickers:
            raise KeyError(name)
        meta = stickers[name]
        if "aliases" in patch:
            raw = patch["aliases"]
            if isinstance(raw, str):
                raw = re.split(r"[,，\s]+", raw)
            meta["aliases"] = [a.strip() for a in (raw or []) if a and a.strip()]
        if "desc" in patch:
            meta["desc"] = str(patch["desc"] or "")[:200]
        if "emotion" in patch:
            meta["emotion"] = str(patch["emotion"] or "").strip()[:30]
        if "scope" in patch:
            scope = str(patch["scope"] or "owner").strip().lower()
            if scope not in ("owner", "private", "group", "all"):
                scope = "owner"
            meta["scope"] = scope
        if "enabled" in patch:
            meta["enabled"] = bool(patch["enabled"])
        new_name = (patch.get("name") or "").strip()
        if new_name and new_name != name:
            new_name = _SAFE_NAME.sub("", new_name)
            if new_name in stickers:
                raise ValueError(f"名字「{new_name}」已经被占用了")
            stickers[new_name] = stickers.pop(name)
            self._drop_thumb(name)
            name = new_name
        self.save()
        return name

    def delete(self, name, remove_file=True):
        stickers = self.data.setdefault("stickers", {})
        meta = stickers.pop(name, None)
        if meta is None:
            raise KeyError(name)
        if remove_file:
            try:
                p = os.path.join(self.dir, meta.get("file", ""))
                if os.path.isfile(p):
                    os.remove(p)
            except Exception as e:
                self._warn(f"删除表情包文件失败: {e}")
        self._drop_thumb(name)
        self.save()

    # ---------------- 智能去重 ----------------

    def _file_md5(self, path, cached=None):
        """按文件内容算 MD5。cached 传 (size, mtime, md5) 时，文件没变就直接用缓存，
        避免每次扫描都把整个表情包库读一遍。"""
        try:
            st = os.stat(path)
            size = st.st_size
            mtime = st.st_mtime
            if cached and cached[0] == size and abs(cached[1] - mtime) < 1e-6:
                return cached[2]
            with open(path, "rb") as f:
                import hashlib
                md5 = hashlib.md5()
                while True:
                    chunk = f.read(1024 * 1024)
                    if not chunk:
                        break
                    md5.update(chunk)
            return md5.hexdigest()
        except Exception as e:
            self._warn(f"计算文件 MD5 失败({path}): {e}")
            return None

    def scan_duplicates(self):
        """扫描表情包库，按文件内容(MD5)分组，找出内容相同的重复组。

        返回::

            [
              {
                "md5": "...",
                "size": 12345,
                "items": [
                  {"name": "无语", "file": "xxx.png", "uses": 3,
                   "enabled": True, "missing": False, "added_at": 123},
                  ...
                ],
              },
              ...
            ]

        只有 >=2 个表情包指向同一份内容的组才会返回。MD5 会写回索引缓存
        (meta["_md5"] = [size, mtime, md5])，下次扫描文件没变就直接命中缓存。
        """
        stickers = self.data.setdefault("stickers", {})
        groups = {}
        for name, meta in stickers.items():
            if meta.get("missing"):
                continue  # 文件都没了没法比内容
            path = os.path.join(self.dir, meta.get("file", ""))
            if not os.path.isfile(path):
                continue
            cached = meta.get("_md5")
            md5 = self._file_md5(path, cached)
            if not md5:
                continue
            if cached is None or cached[2] != md5:
                try:
                    st = os.stat(path)
                    meta["_md5"] = [st.st_size, st.st_mtime, md5]
                except Exception:
                    pass
            groups.setdefault(md5, []).append(name)

        out = []
        dirty = False
        for md5, names in groups.items():
            if len(names) < 2:
                continue
            items = []
            for name in names:
                m = stickers[name]
                items.append({
                    "name": name,
                    "file": m.get("file", ""),
                    "uses": int(m.get("uses") or 0),
                    "enabled": bool(m.get("enabled", True)),
                    "missing": bool(m.get("missing")),
                    "added_at": int(m.get("added_at") or 0),
                })
            items.sort(key=lambda it: (-int(it["uses"]), it["added_at"]))
            out.append({
                "md5": md5,
                "size": int(items[0].get("size") or 0),
                "items": items,
            })
        if dirty:
            self.save()
        out.sort(key=lambda g: -len(g["items"]))
        return out

    def resolve_duplicates(self, keep, remove):
        """去重：保留 keep 这个名字，删除 remove 列表里的名字。
        返回 (删除数, 删除的名字列表)。keep 必须存在于重复组里且不在 remove 中。"""
        stickers = self.data.setdefault("stickers", {})
        if keep not in stickers:
            raise KeyError(keep)
        if keep in remove:
            raise ValueError("保留项不能同时出现在删除列表里")
        removed = []
        for name in remove:
            if name == keep or name not in stickers:
                continue
            meta = stickers.pop(name, None)
            if meta is None:
                continue
            try:
                p = os.path.join(self.dir, meta.get("file", ""))
                if os.path.isfile(p):
                    os.remove(p)
            except Exception as e:
                self._warn(f"去重删除文件失败({name}): {e}")
            self._drop_thumb(name)
            removed.append(name)
        if removed:
            self.save()
        return len(removed), removed

    def _drop_thumb(self, name):
        try:
            p = self._thumb_path(name)
            if os.path.isfile(p):
                os.remove(p)
        except Exception:
            pass

    # ---------------- 缩略图 ----------------

    def _thumb_path(self, name):
        safe = re.sub(r"[^\w\u4e00-\u9fff]+", "_", name)[:40]
        return os.path.join(self.thumb_dir, f"{safe}.png")

    def thumb_data_url(self, name):
        """
        返回 data:image/... 的 base64 串，给 WebUI 的 <img> 用。
        有 Pillow 就压成 128px 的缩略图并缓存；没有 Pillow 就在文件够小的
        情况下直接回原图，再大就返回 None(页面显示占位符)。
        """
        meta = self.data.get("stickers", {}).get(name)
        if not meta:
            return None
        src = os.path.join(self.dir, meta.get("file", ""))
        if not os.path.isfile(src):
            return None

        cache = self._thumb_path(name)
        try:
            if os.path.isfile(cache) and os.path.getmtime(cache) >= os.path.getmtime(src):
                return _data_url(cache, "image/png")
        except Exception:
            pass

        try:
            from PIL import Image
            with Image.open(src) as im:
                im.seek(0) if getattr(im, "is_animated", False) else None
                im = im.convert("RGBA")
                im.thumbnail((THUMB_MAX, THUMB_MAX))
                im.save(cache, format="PNG")
            return _data_url(cache, "image/png")
        except Exception as e:
            self._warn(f"生成缩略图失败({name})，回退原图: {e}")

        try:
            if os.path.getsize(src) <= 400 * 1024:
                ext = os.path.splitext(src)[1].lower().lstrip(".")
                mime = "image/jpeg" if ext in ("jpg", "jpeg") else f"image/{ext}"
                return _data_url(src, mime)
        except Exception:
            pass
        return None

    # ---------------- 导出给 WebUI 的列表 ----------------

    def to_list(self):
        out = []
        for name, m in sorted(self.data.get("stickers", {}).items()):
            out.append({
                "name": name,
                "file": m.get("file", ""),
                "aliases": m.get("aliases") or [],
                "desc": m.get("desc") or "",
                "emotion": str(m.get("emotion") or "") or self._group_of(m),
                "scope": self._scope_of(m),
                "enabled": bool(m.get("enabled", True)),
                "missing": bool(m.get("missing")),
                "uses": int(m.get("uses") or 0),
                "added_at": int(m.get("added_at") or 0),
                "last_used": int(m.get("last_used") or 0),
            })
        return out

    def import_zip(self, raw_bytes, tmp_name="upload.zip"):
        """批量导入一个 zip 里的图片，返回新增的名字列表"""
        import io
        import zipfile
        added = []
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                fn = os.path.basename(info.filename)
                if not fn or os.path.splitext(fn)[1].lower() not in IMAGE_EXTS:
                    continue
                if info.file_size > 8 * 1024 * 1024:
                    continue
                try:
                    added.append(self.add_bytes(zf.read(info), fn))
                except Exception as e:
                    self._warn(f"zip 内 {fn} 导入失败: {e}")
        return added

    def backup_index(self):
        try:
            shutil.copyfile(self.index_path, self.index_path + ".bak")
        except Exception:
            pass


def _data_url(path, mime):
    with open(path, "rb") as f:
        return f"data:{mime};base64," + base64.b64encode(f.read()).decode("ascii")
