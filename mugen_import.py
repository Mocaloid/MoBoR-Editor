# -*- coding: utf-8 -*-
"""MUGEN 角色 -> OpenBOR 角色文件夹 转换器（本功能唯一新增文件）。

设计要点（照 MUGEN / OpenBOR 的实际格式来，不靠猜）：
------------------------------------------------------------------
.DEF    INI 风格，[Info] / [Files] / [Arcade]；文件相对 .def 所在目录，
        `;` 是注释；st / st1..st9 / stcommon 都是状态文件。
.AIR    [Begin Action N] 里 `group,image, offx,offy, ticks [,flags]`；
        Clsn1=攻击框、Clsn2=身体/受击框，ClsnXDefault 是缺省框，
        Loopstart 标出循环起点；-1,0 是空帧。
.SFF    v1：ElecbyteSpr + 一串 32 字节节点，节点里嵌 PCX(RLE)，
        首图的 PCX 尾部 768 字节是**倒序**存的 256 色调色板（0x0C 开头），
        其余节点 samepal=1 复用前一张的调色板；ln=0 的 linked 节点
        复用 link 指向的那张图的像素，但用**自己的轴**。
        v2：28 字节节点 + 调色板表 + 数据段；压缩有 raw / RLE8 / RLE5 /
        LZ5 / PNG8 / PNG24 / PNG32（解码算法对齐 Ikemen-GO 的 image.go）。
        像素索引 0 恒为透明；v1 调色板顺序反转后与 .ACT 文件逐字节一致。
.ACT    768 字节，256 个 RGB；换色表 = 把索引 i 的颜色换成 ACT[i]。
.SND    16 字节节点（next/len/group/0/index/0）+ 一段 WAV 原文。
.CNS    [Data]/[Size]/[Velocity]/[Movement] 常量；[Statedef N] 里
        `anim = A` 把状态号映射到动作号；HitDef 给伤害、PlaySnd 给音效。
.CMD    [Command] 定义输入序列，[State -1] 的 ChangeState 把输入接到状态号。

坐标换算（这是转换最容易画歪的地方）：
    MUGEN：角色脚底 = (0,0)，x 向右、y 向上为负；AIR 的 offx/offy
    是加在 sprite 轴上的偏移。sprite 轴 (ax,ay) 是"图内左上角到脚底"。
    OpenBOR：帧图自带 offset（图内轴），bbox/attack1 用**图内绝对像素**。
    所以把所有帧画到同一张 W×H 画布上，轴统一放在 (AX, AY)：
        画布左上 = (AX - ax + offx, AY - ay + offy)
        Clsn 框   = (AX + x1, AY + y1, x2-x1, y2-y1)
    所有帧共用 `offset AX AY`。这也正是已有 1p-kim 的编排方式
    （kim_0-0.png 599x448 / offset 260 291 / kim_<group>-<image>.png）。

时间换算：OpenBOR delay 的单位是厘秒(10ms)，MUGEN 1 tick = 1/60 秒
    => delay = max(1, round(ticks * 5 / 3))。

产出：<out>/<name>/<name>.txt + <name>_<g>-<i>.png + 音效 wav +
      axis.txt / palette 图 / 转换报告.txt / 全部动作.txt / models.txt 片段。
      txt 里的动画名全部取 OpenBOR 保留名或编号族，编辑器能直接打开。

用法：
    编辑器里：OpenBOR 动画页左列的新按钮（本文件提供对话框）
    命令行：  python mugen_import.py --def X.def --out Y [--name N]
"""
#from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import shutil
import struct
import sys
from collections import Counter, defaultdict

from PIL import Image

# 复用上轮做的「不占透明槽」量化（定义已移到 sprite_ui.py）；
# 独立跑（脚本模式）时退回本地实现
try:
    from sprite_ui import remap_to_palette as _core_remap
except Exception:                                   # pragma: no cover
    _core_remap = None

TICK_MS = 1000.0 / 60.0          # MUGEN 一帧
BOR_DELAY_MS = 10.0              # OpenBOR delay 一个单位
DELAY_RATIO = TICK_MS / BOR_DELAY_MS   # 5/3

TRANSPARENT_RGB = (0, 0, 0)


class MugenError(Exception):
    pass


# ====================================================================
# 通用小工具
# ====================================================================
def _read_bytes(path):
    with open(path, "rb") as fp:
        return fp.read()


def _text(raw):
    """MUGEN 文本以 Shift-JIS 为主；解析只用 ASCII 关键字，用 latin-1
    保证任何字节都能读进来。显示名另做一次 cp932 还原。"""
    if isinstance(raw, bytes):
        return raw.decode("latin-1")
    return raw


def _has_kana(t):
    """含平假名 / 片假名 / 半角片假名。"""
    return any(("\u3040" <= c <= "\u30ff") or
               ("\uff66" <= c <= "\uff9d") for c in t)


def _pretty(s):
    """latin-1 读进来的字符串 -> 还原成可读文字。

    老 MUGEN 资源的编码很杂：Shift-JIS(cp932)、GBK(cp936)、UTF-8 都有。
    一律按 cp932 解会把 GBK 中文解成日文假名（Carol 的 name 就是
    "µçæ¤"→"ｵ鉞､"），所以逐个试，优先挑不含假名的那个。
    """
    if not s:
        return ""
    try:
        raw = s.encode("latin-1")
    except Exception:
        return s
    first = None
    for enc in ("cp932", "gbk", "utf-8"):
        try:
            t = raw.decode(enc)
        except Exception:
            continue
        if first is None:
            first = t
        if not _has_kana(t):
            return t
    return first if first is not None else s


def _strip_comment(line):
    """去掉 ; 注释（不在引号内的第一个分号）。"""
    q = None
    for i, ch in enumerate(line):
        if ch in "\"'":
            if q is None:
                q = ch
            elif q == ch:
                q = None
        elif ch == ";" and q is None:
            return line[:i]
    return line


def _sections(text):
    """INI / CNS / AIR 通用：返回 [(段名, [(key, value)...])]（保留顺序）。"""
    out = []
    sec, items = "", []
    for raw in _text(text).splitlines():
        line = _strip_comment(raw).strip()
        if not line:
            continue
        if line.startswith("[") and "]" in line:
            if sec or items:
                out.append((sec, items))
            head = line[1:line.index("]")].strip()
            sec, items = head, []
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            items.append((k.strip(), v.strip()))
        else:
            items.append(("", line))
    if sec or items:
        out.append((sec, items))
    return out


def _as_int(s, default=0):
    try:
        return int(float(str(s).strip()))
    except Exception:
        return default


def _as_float(s, default=0.0):
    try:
        return float(str(s).strip())
    except Exception:
        return default


def _find_file(base, name):
    """大小写不敏感地找 .def 里写的文件名；也兼容子目录。"""
    if not name:
        return None
    name = name.strip().strip('"')
    p = os.path.join(base, name.replace("\\", os.sep).replace("/", os.sep))
    if os.path.exists(p):
        return p
    low = os.path.normcase(os.path.abspath(p))
    for root, _dirs, files in os.walk(base):
        for f in files:
            if os.path.normcase(os.path.join(root, f)) == low:
                return os.path.join(root, f)
    # 再退一步：只按 basename 找
    bn = os.path.basename(name).lower()
    for root, _dirs, files in os.walk(base):
        for f in files:
            if f.lower() == bn:
                return os.path.join(root, f)
    return None


def _safe_name(s, fallback="mugen"):
    s = (s or "").strip().strip('"')
    s = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", s, flags=re.U)
    s = s.strip("._")
    return s[:40] or fallback


def default_entity_name(ch):
    """默认实体名优先用 .def 文件名（几乎总是 ASCII）。

    老资源的 [Info] name 常是 Shift-JIS/GBK 甚至乱码，直接拿来当
    文件夹名 / OpenBOR 实体名容易出问题；玩家可在对话框里改。
    """
    nm = (ch.def_info.name or "").strip().strip('"')
    base = os.path.splitext(os.path.basename(ch.def_info.path))[0]
    # 不用 str.isascii()：那是 Python 3.7 才加的，老环境（含打包用的
    # 解释器）可能还是 3.6，直接调会 AttributeError。
    if nm and all(ord(c) < 128 for c in nm) \
            and re.fullmatch(r"[\w.-]+", nm):
        return nm
    return base or "mugen"


# ====================================================================
# DEF
# ====================================================================
class DefInfo:
    def __init__(self, path):
        self.path = path
        self.base = os.path.dirname(os.path.abspath(path))
        self.info = {}
        self.files = {}
        self.pal_defaults = []
        self.other = {}
        secs = _sections(_read_bytes(path))
        self.section_names = [n for n, _ in secs]
        for name, items in secs:
            low = name.lower()
            kv = {k.lower(): v for k, v in items if k}
            if low == "info":
                self.info = kv
            elif low == "files":
                self.files = {k.lower(): v for k, v in items if k}
            elif low == "palette keymap":
                pass
            else:
                self.other[low] = kv
                if low == "scenedef":
                    # 剧情/结局用的 SceneDef 没有 [Files]，sff 写在
                    # [SceneDef] 的 spr= 里；并到 files 让 path_of 找得到。
                    for k, v in kv.items():
                        self.files.setdefault(k, v)
        self.name = _pretty(self.info.get("name", "") or
                            os.path.splitext(os.path.basename(path))[0])
        self.displayname = _pretty(self.info.get("displayname", "") or self.name)
        self.author = _pretty(self.info.get("author", ""))
        raw_pd = self.info.get("pal.defaults", "")
        if raw_pd:
            self.pal_defaults = [_as_int(x) for x in raw_pd.split(",")]

    def path_of(self, key):
        return _find_file(self.base, self.files.get(key.lower()))

    def state_files(self):
        out = []
        for k, v in self.files.items():
            if k == "st" or re.fullmatch(r"st\d+", k) or k == "stcommon":
                p = _find_file(self.base, v)
                if p:
                    out.append(p)
        return out

    def act_files(self):
        out = []
        for i in range(1, 13):
            p = self.path_of("pal%d" % i)
            if p:
                out.append(p)
        return out


# ====================================================================
# AIR
# ====================================================================
class Clsn:
    __slots__ = ("x1", "y1", "x2", "y2")

    def __init__(self, x1, y1, x2, y2):
        self.x1, self.y1, self.x2, self.y2 = x1, y1, x2, y2

    def union(self, o):
        self.x1 = min(self.x1, o.x1)
        self.y1 = min(self.y1, o.y1)
        self.x2 = max(self.x2, o.x2)
        self.y2 = max(self.y2, o.y2)
        return self


class AirFrame:
    __slots__ = ("group", "image", "ox", "oy", "ticks", "flags",
                 "clsn1", "clsn2", "loop_start")

    def __init__(self, group, image, ox, oy, ticks, flags):
        self.group, self.image = group, image
        self.ox, self.oy, self.ticks = ox, oy, ticks
        self.flags = flags
        self.clsn1, self.clsn2 = [], []
        self.loop_start = False

    @property
    def blank(self):
        return self.group < 0 or self.image < 0


class AirAction:
    def __init__(self, no):
        self.no = no
        self.frames = []
        self.loop_start = None      # 帧下标

    def __len__(self):
        return len(self.frames)


_FRAME_RE = re.compile(r"^\s*(-?\d+)\s*,\s*(-?\d+)\s*,", re.I)
_CLSN_RE = re.compile(r"^\s*Clsn([12])(\[(\d+)\])?\s*(:|=)\s*(.+)$", re.I)
_CLSN_DECL_RE = re.compile(r"^\s*Clsn([12])(Default)?\s*:\s*(\d+)\s*$", re.I)
_BEGIN_RE = re.compile(r"^\[Begin Action\s+(-?\d+)\s*\]", re.I)


def _parse_frame_line(line):
    code = _strip_comment(line).strip()
    parts = [p.strip() for p in code.split(",")]
    if len(parts) < 5:
        return None
    try:
        g, im = int(parts[0]), int(parts[1])
        ox, oy = _as_int(parts[2]), _as_int(parts[3])
        ticks = _as_int(parts[4], 1)
    except Exception:
        return None
    flags = [p.upper() for p in parts[5:] if p]
    return AirFrame(g, im, ox, oy, max(1, ticks), flags)


def read_air(path):
    actions = {}
    cur = None
    d1, d2 = [], []              # ClsnXDefault
    c1, c2 = [], []              # 当前 ClsnX
    tmp1, tmp2 = {}, {}          # 正在收集的 Clsn[i]
    loopstart_pending = False
    for raw in _text(_read_bytes(path)).splitlines():
        line = _strip_comment(raw).rstrip()
        s = line.strip()
        if not s:
            continue
        m = _BEGIN_RE.match(s)
        if m:
            no = int(m.group(1))
            cur = AirAction(no)
            actions[no] = cur
            d1 = d2 = []
            c1 = c2 = []
            tmp1 = tmp2 = {}
            loopstart_pending = False
            continue
        if cur is None:
            continue
        if s.lower().startswith("loopstart"):
            # 下一帧就是循环起点
            loopstart_pending = True
            continue
        md = _CLSN_DECL_RE.match(s)
        if md:
            kind = int(md.group(1))
            is_def = bool(md.group(2))
            n = int(md.group(3))
            if kind == 1:
                tmp1 = {}
                c1 = []
                if is_def:
                    d1 = []
            else:
                tmp2 = {}
                c2 = []
                if is_def:
                    d2 = []
            continue
        mc = _CLSN_RE.match(s)
        if mc:
            kind = int(mc.group(1))
            idx = int(mc.group(3)) if mc.group(3) else -1
            vals = [_as_int(x) for x in mc.group(5).split(",")]
            if len(vals) >= 4:
                box = Clsn(vals[0], vals[1], vals[2], vals[3])
                tgt = tmp1 if kind == 1 else tmp2
                if idx >= 0:
                    tgt[idx] = box
                else:
                    tgt[len(tgt)] = box
            # 把已收集的框刷进"当前值"
            def collect(tmp, default, is_def):
                if tmp:
                    boxes = [tmp[k] for k in sorted(tmp)]
                    return boxes, (boxes if is_def else None)
                return (list(default) if default else []), None
            if kind == 1:
                c1, nd = collect(tmp1, d1, md is not None and bool(md.group(2)))
                if nd:
                    d1 = nd
                tmp1 = {}
            else:
                c2, nd = collect(tmp2, d2, md is not None and bool(md.group(2)))
                if nd:
                    d2 = nd
                tmp2 = {}
            continue
        fr = _parse_frame_line(s)
        if fr is None:
            continue
        # Clsn 行写在一帧之前：没有当前框就用缺省框
        fr.clsn1 = list(c1) if c1 else list(d1)
        fr.clsn2 = list(c2) if c2 else list(d2)
        if loopstart_pending:
            fr.loop_start = True
            cur.loop_start = len(cur.frames)
            loopstart_pending = False
        cur.frames.append(fr)
        # 非 Default 的 Clsn 只对紧随其后的帧生效，之后回落到 Default
        c1, c2 = [], []
        tmp1 = tmp2 = {}
    return actions


# ====================================================================
# SFF
# ====================================================================
class Sprite:
    __slots__ = ("group", "image", "ax", "ay", "w", "h", "rgba", "pal",
                 "idx")

    def __init__(self, group, image, ax, ay, w, h, rgba, pal=None,
                 idx=None):
        self.group, self.image = group, image
        self.ax, self.ay = ax, ay
        self.w, self.h = w, h
        self.rgba = rgba            # PIL RGBA，index 0 已透明
        self.pal = pal or []        # 256 个 RGB，便于导出 .act
        self.idx = idx              # 原始索引字节；换 .ACT 时按索引换色


class SffArchive:
    def __init__(self, path):
        self.path = path
        self.version = 0
        self.sprites = {}           # (group, image) -> Sprite
        self.by_index = []          # 节点顺序（linked 用它找源）
        self.warnings = []
        self.palettes = []          # v2 的调色板表
        self.declared_sprites = 0   # SFF 头部声明的图数，用来核对有没有漏
        self._load()

    def get(self, g, i):
        return self.sprites.get((int(g), int(i)))

    # ---------------- v1 ----------------
    def _pcx_pixels(self, rle, w, h, bpl):
        out = bytearray()
        i, n = 0, len(rle)
        need = bpl * h
        while i < n and len(out) < need:
            c = rle[i]
            i += 1
            if c & 0xC0 == 0xC0:
                cnt = c & 0x3F
                if i >= n:
                    break
                v = rle[i]
                i += 1
                out += bytes([v]) * cnt
            else:
                out.append(c)
        out = bytes(out[:need])
        if bpl == w:
            return out
        return b"".join(out[y * bpl:y * bpl + w] for y in range(h))

    def _rgba_from_index(self, pix, w, h, pal, tag=""):
        """P 索引图 -> RGBA；索引 0 透明。全程 C 速度（point / putalpha）。

        有些角色（例如个别 SFF 里带残缺 PCX 的特效帧）像素数据会比
        w*h 短。PIL 的 Image.frombytes 会直接抛 "not enough image data"
        把整次导入打断 —— 这里补 0（透明索引）兜住，只记一条警告，
        坏帧顶多显示为缺几行，不影响其他 600+ 张图。
        """
        need = max(1, int(w)) * max(1, int(h))
        if len(pix) < need:
            self.warnings.append(
                "%s 像素数据不足（%d/%d），已补透明像素" %
                (tag or "SFF 节点", len(pix), need))
            pix = bytes(pix) + bytes(need - len(pix))
        elif len(pix) > need:
            pix = bytes(pix[:need])
        p = Image.frombytes("P", (w, h), pix)
        flat = []
        for c in pal[:256]:
            flat += [int(c[0]), int(c[1]), int(c[2])]
        flat += [0, 0, 0] * (256 - len(pal[:256]))
        p.putpalette(flat)
        # 注意：P 图 .point() 出来的还是 P 图，putalpha 只收 L/1。
        # 必须按**原始索引**造一张 L 图，不能 convert("L")（那会按亮度换算）。
        alpha = Image.frombytes("L", (w, h), pix).point(
            bytes([0] + [255] * 255))
        rgb = p.convert("RGBA")
        rgb.putalpha(alpha)
        return rgb

    def _load_v1(self, d):
        count = struct.unpack_from("<I", d, 0x14)[0]
        off = struct.unpack_from("<I", d, 0x18)[0]
        last_pal = [TRANSPARENT_RGB] * 256
        pals_by_idx = {}
        visited = set()
        self.declared_sprites = count
        for k in range(count):
            if off + 32 > len(d):
                self.warnings.append("SFF 节点 %d 越界" % k)
                break
            if off in visited:
                self.warnings.append("SFF 链表在第 %d 个节点成环，已停止" % k)
                break
            visited.add(off)
            nxt, ln = struct.unpack_from("<II", d, off)
            # v1 节点：x/y 有符号，group / image / link 是**无符号** u16。
            # 老代码 5 个全用 h，group 到 2 万多(>32767)会读成负数，
            # 文件名带负号、跟 AIR 帧对不上，甚至和别组撞号。
            ax, ay, g, im, link, samepal, _pad = struct.unpack_from(
                "<hhHHHBB", d, off + 8)
            blob = d[off + 32:off + 32 + ln]
            spr = None
            failed = False
            try:
                if ln == 0 and 0 <= link < len(self.by_index):
                    src = self.by_index[link]
                    spr = Sprite(g, im, ax, ay, src.w, src.h, src.rgba,
                                 src.pal, src.idx)
                elif len(blob) > 128 and blob[0] == 0x0A:
                    xmin, ymin, xmax, ymax = struct.unpack_from("<4H", blob, 4)
                    bpl = struct.unpack_from("<H", blob, 66)[0]
                    w = max(1, xmax - xmin + 1)
                    h = max(1, ymax - ymin + 1)
                    rle = blob[128:]
                    own = None
                    if len(rle) >= 769 and rle[-769] == 0x0C:
                        pal_bytes = rle[-768:]
                        rle = rle[:-769]
                        # SFF v1 的 PCX 调色板是**倒序**存的，翻转后 == .ACT
                        own = [tuple(pal_bytes[768 - (i + 1) * 3:
                                               768 - i * 3])
                               for i in range(256)]
                    if own:
                        last_pal = own
                        pals_by_idx[k] = own
                    elif samepal and 0 <= link < len(self.by_index):
                        last_pal = self.by_index[link].pal or last_pal
                    pix = self._pcx_pixels(rle, w, h, bpl)
                    spr = Sprite(g, im, ax, ay, w, h,
                                 self._rgba_from_index(
                                     pix, w, h, last_pal,
                                     "SFF 节点 %d,%d" % (g, im)),
                                 last_pal, pix)
                elif blob[:4] == b"\x89PNG":
                    im2 = Image.open(io.BytesIO(blob))
                    spr = Sprite(g, im, ax, ay, im2.width, im2.height,
                                 im2.convert("RGBA"), last_pal)
            except Exception as ex:
                # 一张坏帧不该让整个角色导不进来：占位 + 警告，继续下一张
                failed = True
                self.warnings.append(
                    "SFF 节点 %d (%d,%d) 解码失败，已用透明占位图代替：%s" %
                    (k, g, im, ex))
            if spr is None:
                spr = Sprite(g, im, ax, ay, 1, 1,
                             Image.new("RGBA", (1, 1), (0, 0, 0, 0)),
                             last_pal)
                if not failed:
                    self.warnings.append("SFF 节点 %d (%d,%d) 数据空/不认识" %
                                         (k, g, im))
            self.by_index.append(spr)
            self.sprites[(g, im)] = spr
            if nxt == 0:
                break
            # 优先按链表 next 走；个别 SFF 的 next 写错 / 回指时，改按
            # 「节点头 + 数据末尾」线性推进，免得后面几百张图整批丢掉。
            data_end = off + 32 + ln
            new_off = 0
            if (nxt not in visited and nxt + 32 <= len(d)
                    and nxt >= data_end):
                new_off = nxt
            elif data_end + 32 <= len(d):
                new_off = data_end
                if nxt != data_end:
                    self.warnings.append(
                        "SFF 节点 %d 的 next 异常(%d)，改按数据末尾推进" %
                        (k, nxt))
            if not new_off:
                break
            off = new_off

    # ---------------- v2 ----------------
    @staticmethod
    def _rle8(rle, size):
        p = bytearray(size)
        i = j = 0
        n = len(rle)
        while j < size and i < n:
            c = rle[i]
            if i < n - 1:
                i += 1
            cnt, d = 1, c
            if c & 0xC0 == 0x40:
                cnt = c & 0x3F
                if i >= n:
                    break
                d = rle[i]
                if i < n - 1:
                    i += 1
            for _ in range(cnt):
                if j < size:
                    p[j] = d
                    j += 1
        return bytes(p)

    @staticmethod
    def _rle5(rle, size):
        p = bytearray(size)
        i = j = 0
        n = len(rle)
        while j < size and i < n:
            rl = rle[i]
            if i < n - 1:
                i += 1
            cur = rle[i] if i < n else 0
            dl = cur & 0x7F
            c = 0
            if cur >> 7:
                if i < n - 1:
                    i += 1
                c = rle[i] if i < n else 0
            if i < n - 1:
                i += 1
            while True:
                if j < size:
                    p[j] = c & 0xFF
                    j += 1
                rl -= 1
                if rl < 0:
                    dl -= 1
                    if dl < 0:
                        break
                    b = rle[i] if i < n else 0
                    c = b & 0x1F
                    rl = b >> 5
                    if i < n - 1:
                        i += 1
        return bytes(p)

    @staticmethod
    def _lz5(rle, size):
        p = bytearray(size)
        n = len(rle)
        if not n:
            return bytes(p)
        i = 0

        def nb():
            nonlocal i
            v = rle[i] if i < n else 0
            if i < n - 1:
                i += 1
            return int(v)

        j = 0
        ct, cts, rb, rbc = nb(), 0, 0, 0
        while j < size:
            d = nb()
            if ct & (1 << cts):
                if d & 0x3F == 0:
                    d = (d << 2 | nb()) + 1
                    cnt = nb() + 2
                else:
                    rb |= ((d & 0xC0) >> rbc) & 0xFF
                    rbc += 2
                    cnt = d & 0x3F
                    if rbc < 8:
                        d = nb() + 1
                    else:
                        d = rb + 1
                        rb, rbc = 0, 0
                while True:
                    if j < size:
                        src = j - d
                        p[j] = p[src] if 0 <= src < size else 0
                        j += 1
                    cnt -= 1
                    if cnt < 0:
                        break
            else:
                if d & 0xE0 == 0:
                    cnt = nb() + 8
                else:
                    cnt = d >> 5
                    d &= 0x1F
                for _ in range(cnt):
                    if j < size:
                        p[j] = d & 0xFF
                        j += 1
            cts += 1
            if cts >= 8:
                ct, cts = nb(), 0
        return bytes(p)

    def _load_v2_palettes(self, d, pal_list, npals, lofs):
        out = []
        for k in range(npals):
            o = pal_list + 16 * k
            if o + 16 > len(d):
                break
            grp, item, ncol, link, ofs, ln = struct.unpack_from(
                "<HHHHII", d, o)
            if ln == 0 and link < len(out):
                out.append(out[link])
                continue
            raw = d[lofs + ofs:lofs + ofs + ln]
            cols = []
            for q in range(0, len(raw) - 3, 4):
                r, g, b, a = raw[q], raw[q + 1], raw[q + 2], raw[q + 3]
                cols.append((r, g, b))
            while len(cols) < 256:
                cols.append(TRANSPARENT_RGB)
            out.append(cols[:256])
        while len(out) < 256:
            out.append([TRANSPARENT_RGB] * 256)
        self.palettes = out

    def _load_v2(self, d):
        sp_list, nspr = struct.unpack_from("<II", d, 0x24)
        pal_list, npals = struct.unpack_from("<II", d, 0x2C)
        lofs = struct.unpack_from("<I", d, 0x34)[0]
        tofs = struct.unpack_from("<I", d, 0x3C)[0]
        self.declared_sprites = nspr
        self._load_v2_palettes(d, pal_list, npals, lofs)

        def put(g, im, spr):
            # by_index 的下标就是 linked sprite 的 link 值，一个节点都不能跳，
            # 否则后面所有 link 都会指错图。
            self.by_index.append(spr)
            self.sprites[(g, im)] = spr

        def blank(g, im, ax, ay):
            return Sprite(g, im, ax, ay, 1, 1,
                          Image.new("RGBA", (1, 1), (0, 0, 0, 0)),
                          [TRANSPARENT_RGB] * 256)

        for k in range(nspr):
            o = sp_list + 28 * k
            if o + 28 > len(d):
                break
            (g, im, w, h, ax, ay, link, fmt, depth,
             ofs, ln, palno, loadmode) = struct.unpack_from(
                "<HHHHhhHBBIIHH", d, o)
            if fmt == 1 or ln == 0:
                if 0 <= link < len(self.by_index):
                    src = self.by_index[link]
                    put(g, im, Sprite(g, im, ax, ay, src.w, src.h,
                                      src.rgba, src.pal, src.idx))
                else:
                    self.warnings.append(
                        "SFF v2 linked 节点 %d,%d 指向无效 link %d，已占位" %
                        (g, im, link))
                    put(g, im, blank(g, im, ax, ay))
                continue
            base = lofs if (loadmode & 1) == 0 else tofs
            start = base + ofs
            if start < 0 or start + ln > len(d):
                self.warnings.append("SFF v2 数据越界 %d,%d，已占位" %
                                     (g, im))
                put(g, im, blank(g, im, ax, ay))
                continue
            if fmt == 0:
                body = d[start:start + ln]
                skip = 0
            else:
                body = d[start + 4:start + ln]
                skip = 4
            pal = self.palettes[palno] if palno < len(self.palettes) \
                else [TRANSPARENT_RGB] * 256
            rgba = None
            idx_bytes = None
            try:
                if fmt in (10, 11, 12):        # 内嵌 PNG
                    rgba = Image.open(io.BytesIO(body)).convert("RGBA")
                elif fmt == 0:
                    if depth >= 24:
                        bpp = 4 if depth == 32 else 3
                        need = w * h * bpp
                        buf = body[:need]
                        if len(buf) < need:      # 同样兜住 not enough image data
                            self.warnings.append(
                                "SFF v2 节点 %d,%d 像素数据不足(%d/%d)，"
                                "已补透明" % (g, im, len(buf), need))
                            buf = bytes(buf) + bytes(need - len(buf))
                        rgba = Image.frombytes(
                            "RGBA" if bpp == 4 else "RGB", (w, h),
                            buf).convert("RGBA")
                    else:
                        idx_bytes = body[:w * h]
                        rgba = self._rgba_from_index(
                            idx_bytes, w, h, pal,
                            "SFF v2 节点 %d,%d" % (g, im))
                elif fmt in (2, 3, 4):
                    size = w * h
                    if fmt == 2:
                        pix = self._rle8(body, size)
                    elif fmt == 3:
                        pix = self._rle5(body, size)
                    else:
                        pix = self._lz5(body, size)
                    idx_bytes = pix
                    rgba = self._rgba_from_index(
                        pix, w, h, pal, "SFF v2 节点 %d,%d" % (g, im))
                else:
                    self.warnings.append(
                        "SFF v2 未支持的压缩 %d (%d,%d)" % (fmt, g, im))
            except Exception as ex:
                self.warnings.append("SFF v2 解码失败 %d,%d: %s" %
                                     (g, im, ex))
            if rgba is None or rgba.size != (w, h):
                rgba = Image.new("RGBA", (max(1, w), max(1, h)),
                                 (0, 0, 0, 0))
            spr = Sprite(g, im, ax, ay, w, h, rgba, pal, idx_bytes)
            put(g, im, spr)

    def _load(self):
        d = _read_bytes(self.path)
        if d[:11] != b"ElecbyteSpr":
            raise MugenError("不是 SFF 文件：%s" % self.path)
        self.version = d[15]
        if self.version == 1:
            self._load_v1(d)
        elif self.version == 2:
            self._load_v2(d)
        else:
            raise MugenError("不认识的 SFF 版本：%s" % self.version)
        if not self.sprites:
            raise MugenError("SFF 里一张图都没有：%s" % self.path)


# ====================================================================
# ACT / SND
# ====================================================================
def read_act(path):
    raw = _read_bytes(path)
    if len(raw) < 768:
        raise MugenError("ACT 文件太短：%s" % path)
    if len(raw) >= 1024 and len(raw) % 4 == 0:
        step = 4                      # 2.01 的 RGBA ACT
    else:
        step = 3
    return [tuple(raw[i * step:i * step + 3]) for i in range(256)]


class SndArchive:
    def __init__(self, path):
        self.path = path
        self.sounds = {}            # (group, index) -> bytes
        self.warnings = []
        if not path or not os.path.exists(path):
            return
        d = _read_bytes(path)
        if d[:11] != b"ElecbyteSnd":
            self.warnings.append("不是 SND 文件：%s" % path)
            return
        n, first = struct.unpack_from("<II", d, 16)
        off = first
        for k in range(n):
            if off + 16 > len(d):
                break
            nxt, ln = struct.unpack_from("<II", d, off)
            grp = struct.unpack_from("<H", d, off + 8)[0]
            idx = struct.unpack_from("<H", d, off + 12)[0]
            body = d[off + 16:off + 16 + ln]
            if body[:4] == b"RIFF":
                self.sounds[(grp, idx)] = body
            else:
                self.warnings.append("SND 节点 %d,%d 不是 WAV" % (grp, idx))
            if nxt <= off or nxt > len(d):
                break
            off = nxt

    def key(self, g, i):
        return (g, i)

    def has(self, g, i):
        return (g, i) in self.sounds


# ====================================================================
# CNS / CMD
# ====================================================================
class StateDef:
    def __init__(self, no):
        self.no = no
        self.anim = None
        self.props = {}
        self.controllers = []       # [(type, {key: value})]

    def damage(self):
        for typ, kv in self.controllers:
            if typ == "hitdef" and "damage" in kv:
                m = re.search(r"\d+", kv["damage"])
                return int(m.group()) if m else None
        return None

    def sounds(self):
        """[(frame_hint, group, index)]；frame_hint 是 time 或 animelem。"""
        out = []
        for typ, kv in self.controllers:
            if typ not in ("playsnd", "playsample"):
                continue
            m = re.match(r"\s*(\d+)\s*,\s*(\d+)", kv.get("value", ""))
            if not m:
                continue
            g, i = int(m.group(1)), int(m.group(2))
            hint = kv.get("_frame", 0)
            out.append((hint, g, i))
        return out


class CnsData:
    def __init__(self, paths):
        self.constants = {}
        self.states = {}
        self.warnings = []
        for p in paths:
            self._read(p)

    def _read(self, path):
        try:
            secs = _sections(_read_bytes(path))
        except Exception as ex:
            self.warnings.append("读不了 %s: %s" % (path, ex))
            return
        cur = None
        ctrl = None
        for name, items in secs:
            low = name.lower()
            if low in ("data", "size", "velocity", "movement"):
                for k, v in items:
                    if k:
                        self.constants[k.lower()] = v
                cur = None
                ctrl = None
                continue
            m = re.match(r"statedef\s+(-?\d+)", low)
            if m:
                no = int(m.group(1))
                cur = StateDef(no)
                self.states[no] = cur
                ctrl = None
                for k, v in items:
                    if k:
                        cur.props[k.lower()] = v
                        if k.lower() == "anim":
                            cur.anim = _as_int(v, None)
                continue
            if low.startswith("state ") or low.startswith("state-"):
                if cur is None:
                    continue
                kv = {k.lower(): v for k, v in items if k}
                typ = kv.get("type", "").lower()
                if typ == "changestate":
                    continue
                # 从 trigger 里抠出帧号：animelem = N（1 基）或 time = N
                hint = 0
                for k, v in kv.items():
                    if not k.startswith("trigger"):
                        continue
                    mm = re.search(r"animelem\s*=\s*(\d+)", v, re.I)
                    if mm:
                        hint = ("elem", max(0, int(mm.group(1)) - 1))
                        break
                    mm = re.search(r"\btime\s*=\s*(\d+)", v, re.I)
                    if mm:
                        hint = ("time", int(mm.group(1)))
                kv["_frame"] = hint
                cur.controllers.append((typ, kv))
                continue
            # 其它段（如 [State ...] 之外的）忽略

    def anim_of(self, state_no, air):
        """状态号 -> AIR 动作号。优先显式 anim，其次 ChangeAnim 的纯数字值，
        再退回 state_no 本身（common states 就是这么约定的）。"""
        st = self.states.get(state_no)
        if st:
            if st.anim is not None and st.anim in air:
                return st.anim
            for typ, kv in st.controllers:
                if typ == "changeanim":
                    v = kv.get("value", "").strip()
                    if re.fullmatch(r"-?\d+", v) and int(v) in air:
                        return int(v)
            if st.anim is not None:
                return st.anim
        return state_no if state_no in air else None

    def damage_of(self, state_no):
        st = self.states.get(state_no)
        return st.damage() if st else None

    def sounds_of(self, state_no):
        st = self.states.get(state_no)
        return st.sounds() if st else []

    def hit_sounds(self, state_no):
        st = self.states.get(state_no)
        if not st:
            return []
        out = []
        for typ, kv in st.controllers:
            if typ != "hitdef":
                continue
            for key in ("hitsound", "guardsound"):
                v = kv.get(key, "")
                m = re.match(r"\s*s?(\d+)\s*,\s*(\d+)", v, re.I)
                if m:
                    out.append((int(m.group(1)), int(m.group(2))))
        return out


class CmdData:
    def __init__(self, path):
        self.commands = {}          # name -> [symbols]
        self.entries = []           # [(state_no, [command names])]
        self.warnings = []
        if not path or not os.path.exists(path):
            return
        secs = _sections(_read_bytes(path))
        cur_cmd = None
        cur_state = None
        for name, items in secs:
            low = name.lower()
            kv = {k.lower(): v for k, v in items if k}
            if low == "command":
                nm = kv.get("name", "").strip().strip('"')
                seq = [x.strip() for x in kv.get("command", "").split(",")]
                if nm:
                    self.commands[nm] = seq
                continue
            if low.startswith("state -1") or low.startswith("state-1"):
                typ = kv.get("type", "").lower()
                val = _as_int(kv.get("value"), None)
                cmds = []
                for k, v in kv.items():
                    if not k.startswith("trigger"):
                        continue
                    for m in re.finditer(r'command\s*=\s*"([^"]+)"', v, re.I):
                        cmds.append(m.group(1))
                if typ == "changestate" and val is not None:
                    self.entries.append((val, cmds))
                continue
        # 去重：同名 state 只留第一条
        seen = set()
        uniq = []
        for st, cmds in self.entries:
            if st in seen:
                continue
            seen.add(st)
            uniq.append((st, cmds))
        self.entries = uniq


# ====================================================================
# 角色整体
# ====================================================================
class MugenChar:
    def __init__(self, def_path):
        self.def_info = DefInfo(def_path)
        self.warnings = []
        air_p = self.def_info.path_of("anim")
        sff_p = (self.def_info.path_of("sprite") or
                 self.def_info.path_of("spr"))
        snd_p = self.def_info.path_of("sound")
        cmd_p = self.def_info.path_of("cmd")
        cns_p = self.def_info.path_of("cns")
        if not sff_p:
            raise MugenError("DEF 里找不到 sprite(.sff) 文件")
        if not air_p:
            # SceneDef（结局/剧情）把 [Begin Action] 直接写在 .def 里，
            # 没有单独的 .air；实在没有动作定义也不该硬失败 ——
            # 空的动画计划照样能把 SFF 里所有图提取出来。
            if any(re.match(r"begin\s+action", n, re.I)
                   for n in self.def_info.section_names):
                air_p = def_path
            else:
                self.warnings.append(
                    "DEF 里没有 anim(.air) 动作定义，动画编排为空；"
                    "SFF 图片仍会全部导出")
        self.air_path, self.sff_path = air_p, sff_p
        self.air = read_air(air_p) if air_p else {}
        self.sff = SffArchive(sff_p)
        self.snd = SndArchive(snd_p)
        self.acts = []
        for p in self.def_info.act_files():
            try:
                self.acts.append((p, read_act(p)))
            except Exception as ex:
                self.warnings.append("ACT %s: %s" % (p, ex))
        self.cns = CnsData(self.def_info.state_files() +
                           ([cns_p] if cns_p else []))
        self.cmd = CmdData(cmd_p)
        self.warnings.extend(self.sff.warnings)
        self.warnings.extend(self.snd.warnings)
        self.warnings.extend(self.cns.warnings)

    def summary(self):
        return ("名称 %s / 作者 %s\nSFF v%d：%d 张图；AIR：%d 个动作；"
                "SND：%d 个音效；ACT：%d 套色表；CNS：%d 个状态；"
                "CMD：%d 条指令 / %d 个招式入口" %
                (self.def_info.name, self.def_info.author or "-",
                 self.sff.version, len(self.sff.by_index), len(self.air),
                 len(self.snd.sounds), len(self.acts),
                 len(self.cns.states), len(self.cmd.commands),
                 len(self.cmd.entries)))


# ====================================================================
# 转换计划
# ====================================================================
class AnimSpec:
    def __init__(self, name, action_no, frames, loop, note=""):
        self.name = name
        self.action_no = action_no
        self.frames = frames         # [AirFrame]
        self.loop = loop
        self.note = note
        self.state_no = None
        self.sounds = {}             # frame_index -> snd key
        self.damage = None
        self.special_com = None      # special 的输入序列

    def __repr__(self):
        return "<AnimSpec %s <- %s (%d frames)>" % (
            self.name, self.action_no, len(self.frames))


# MUGEN 保留状态号 -> OpenBOR 动画名（按 MUGEN common states 的约定）
_STD_MAP = [
    ("idle",      [0],            True),
    ("walk",      [20],           True),
    ("backwalk",  [21],           True),
    ("run",       [100],          True),
    ("turn",      [5, 6],         False),
    ("duck",      [10],           False),
    ("ducking",   [11],           True),
    ("duckrise",  [12],           False),
    ("jump",      [41, 40],       False),
    ("jumpland",  [47, 50, 52],   False),
    ("block",     [120],          False),
    ("blockpain", [150],          False),
    ("pain",      [5000],         False),
    ("pain2",     [5010],         False),
    ("fall",      [5030, 5050],   False),
    ("rise",      [5120, 5035],   False),
    ("death",     [5150, 5110, 5100], False),
    ("victory",   [190, 195, 180], False),
]

_DIR_MAP = {"B": "b", "DB": None, "D": "d", "DF": None,
            "F": "f", "UF": None, "U": "u", "UB": None}
_BTN_MAP = {"a": "a", "b": "a2", "c": "a3",
            "x": "a", "y": "a2", "z": "a3"}


def _cmd_tokens(seq):
    """[Command] 的符号列表 -> 去掉 ~ / $ 前缀、拆开 a+b 的纯 token。"""
    out = []
    for raw in seq:
        s = raw.strip().lstrip("~/>$")
        out.extend(s.replace("+", " ").split())
    return out


def _token_kind(tok):
    """区分 MUGEN 的方向与按钮，返回 ('dir', val) / ('btn', val) / None。

    MUGEN 约定方向大写（B/D/F/U/DB/DF/…）、按钮小写（a/b/c/x/y/z）。
    「B」=后方向，「b」=B 键，二者只差大小写；若一律 upper() 再查表，
    B 键会被当成「后」写进 com，b 招式也会被误判成方向招式。
    """
    t = tok.strip()
    if t == t.upper() and t.upper() in _DIR_MAP:      # 标准：大写方向
        return "dir", _DIR_MAP[t.upper()]
    if t.lower() in _BTN_MAP:                          # 标准：小写按钮
        return "btn", _BTN_MAP[t.lower()]
    if t.upper() in _DIR_MAP:                          # 兼容小写方向写法
        return "dir", _DIR_MAP[t.upper()]
    return None


def _com_symbols(cmd_data, names):
    """MUGEN [Command] 序列 -> OpenBOR com 键序列。
    只保留纯方向（斜向是过渡，丢掉）+ 按钮；OpenBOR 不认斜向。"""
    out = []
    for nm in names:
        seq = cmd_data.commands.get(nm)
        if not seq:
            continue
        for tok in _cmd_tokens(seq):
            k = _token_kind(tok)
            if k and k[1]:
                out.append(k[1])
        break       # 一个招式只取第一条命令定义
    return out


def _is_simple_button(cmd_data, names):
    for nm in names:
        seq = cmd_data.commands.get(nm)
        if not seq:
            continue
        kinds = [_token_kind(t) for t in _cmd_tokens(seq)]
        dirs = [k for k in kinds if k and k[0] == "dir"]
        btns = [k for k in kinds if k and k[0] == "btn"]
        return not dirs and len(btns) <= 1
    return False


def build_plan(ch):
    """排版：先固定动作，再普通攻击链，再必杀，最后等待/选人。"""
    air, cns, cmd = ch.air, ch.cns, ch.cmd
    plan = []
    used_actions = set()

    def add(name, no, loop=False, note="", tail=None):
        if no is None or no not in air:
            return None
        fr = list(air[no].frames)
        if tail and len(fr) > tail:
            fr = fr[-tail:]
        sp = AnimSpec(name, no, fr, loop, note)
        if air[no].loop_start is not None:
            sp.loop = True
        plan.append(sp)
        used_actions.add(no)
        return sp

    for name, cands, loop in _STD_MAP:
        for c in cands:
            if c in air:
                sp = add(name, c, loop, "标准状态 %d" % c)
                if sp:
                    sp.state_no = c
                    sp.sounds = _collect_sounds(cns, c, fr=None)
                    sp.damage = cns.damage_of(c)
                break

    # 招式入口：cmd 的 ChangeState -> 状态号 -> 动作号
    basics, specials = [], []
    for state_no, names in cmd.entries:
        if state_no < 200 or state_no in (0, 20, 21, 40, 50, 100, 105, 120):
            continue
        act_no = cns.anim_of(state_no, air)
        if act_no is None or act_no not in air:
            continue
        simple = _is_simple_button(cmd, names)
        if 200 <= state_no < 700 or simple:
            basics.append((state_no, act_no, names))
        else:
            specials.append((state_no, act_no, names))
    # 没在 cmd 里登记、但 AIR 里有 200..699 的普通攻击也补进来
    for a in sorted(n for n in air if 200 <= n < 700):
        if not any(a == act for _s, act, _n in basics):
            basics.append((a, a, []))

    for i, (state_no, act_no, names) in enumerate(sorted(basics)):
        name = "attack" if i == 0 else "attack%d" % (i + 1)
        sp = add(name, act_no, False, "MUGEN 状态 %d" % state_no)
        if sp:
            sp.state_no = state_no
            sp.damage = cns.damage_of(state_no)
            sp.sounds = _collect_sounds(cns, state_no, None)

    for i, (state_no, act_no, names) in enumerate(sorted(specials)):
        name = "freespecial" if i == 0 else "freespecial%d" % (i + 1)
        sp = add(name, act_no, False, "MUGEN 状态 %d" % state_no)
        if sp:
            sp.state_no = state_no
            sp.damage = cns.damage_of(state_no)
            sp.sounds = _collect_sounds(cns, state_no, None)
            sp.special_com = _com_symbols(cmd, names)
            if not sp.special_com:
                sp.special_com = None

    # 等待 / 选人：复用 idle（已有转换角色的惯例）
    if 0 in air:
        for name in ("waiting", "select"):
            sp = add(name, 0, True, "由 idle 复用")
            if sp:
                sp.state_no = 0

    return plan


def _collect_sounds(cns, state_no, fr):
    """把 PlaySnd 的 time / animelem 提示折算成帧下标。"""
    out = {}
    for hint, g, i in cns.sounds_of(state_no):
        if isinstance(hint, tuple) and hint[0] == "elem":
            out[hint[1]] = (g, i)
        elif isinstance(hint, tuple) and hint[0] == "time":
            out["time:%d" % hint[1]] = (g, i)
        else:
            out[0] = (g, i)
    if fr:
        # time 提示按累计 tick 找帧（在生成时用，见 Generator）
        pass
    return out


# ====================================================================
# 生成器
# ====================================================================
class Options:
    def __init__(self):
        self.name = ""
        self.out_dir = ""
        self.palette_index = 0      # 0 = SFF 自带；>=1 用第 N 个 ACT
        self.delay_scale = DELAY_RATIO
        self.damage_div = 10.0      # life/10 = health，damage/10 = 伤害
        self.speed_mul = 4.0        # MUGEN walk.fwd -> OpenBOR speed
        self.margin = 16
        self.attack_merge = "union"     # union / largest / each
        self.export_all = True
        self.write_models_line = True
        self.register = True
        self.generate_extras = True
        self.enabled = {}           # anim name -> bool


def _nearest_color(rgb, colors, cache):
    key = tuple(rgb[:3])
    if key in cache:
        return cache[key]
    r, g, b = key
    best, bd = 0, 1 << 60
    for i, c in enumerate(colors):
        if i == 0:
            continue
        d = (c[0] - r) ** 2 + (c[1] - g) ** 2 + (c[2] - b) ** 2
        if d < bd:
            bd, best = d, i
            if not d:
                break
    cache[key] = best
    return best


def _flat_palette(colors):
    flat = []
    for c in colors:
        flat += [int(c[0]), int(c[1]), int(c[2])]
    flat += [0, 0, 0] * (256 - len(colors))
    return flat[:768]


def _to_shared(rgba, colors, cache):
    """RGBA -> 共用色表的 P 图（0 号 = 透明）。优先用 core 的实现。"""
    if _core_remap is not None:
        try:
            q = _core_remap(rgba, colors, 0)
            q.putpalette(_flat_palette(colors))
            q.info["transparency"] = 0
            return q
        except Exception:
            pass
    # 本地兜底：直接按 RGB 找最近色，透明像素写 0
    rgb = rgba.convert("RGB")
    a = rgba.getchannel("A")
    data = list(rgb.getdata())
    al = list(a.getdata())
    idx = [0 if av < 128 else _nearest_color(c, colors, cache)
           for c, av in zip(data, al)]
    q = Image.new("P", rgba.size)
    q.putdata(idx)
    q.putpalette(_flat_palette(colors))
    q.info["transparency"] = 0
    return q


class Generator:
    def __init__(self, ch, plan, opt, progress=None):
        self.ch, self.plan, self.opt = ch, plan, opt
        self.progress = progress or (lambda a, b, msg: None)
        self.warnings = []
        self._crop_warned = set()   # 同一张图被裁多次只报一次
        self.cache = {}
        self.colors = []
        self.canvas = (1, 1)
        self.axis = (0, 0)
        self.snd_files = {}
        self.frame_files = {}
        self.all_sprite_files = {}   # (g,i) -> 原始图文件名（export_all）
        self.txt_path = ""
        self.report_path = ""
        self.name = _safe_name(opt.name or default_entity_name(ch))
        self.folder = os.path.join(opt.out_dir, self.name)

    # ---------- 色表 ----------
    def _apply_act(self, pal, act):
        """MUGEN 换色表：索引 i 的颜色换成 ACT[i]（0 号仍是透明）。"""
        return [act[i] if i < len(act) else pal[i] for i in range(256)]

    def _palette_for(self, spr):
        pal = spr.pal or [TRANSPARENT_RGB] * 256
        idx = self.opt.palette_index
        if idx and 1 <= idx <= len(self.ch.acts):
            pal = self._apply_act(pal, self.ch.acts[idx - 1][1])
        return pal

    def _build_colors(self, sprites):
        """收集所有不透明像素用到的颜色，按用量取前 255 个 + 透明色。"""
        weight = Counter()
        for spr in sprites:
            im = spr.rgba
            try:
                cols = im.getcolors(maxcolors=1 << 20) or []
            except Exception:
                cols = []
            for cnt, c in cols:
                if len(c) >= 4 and c[3] < 128:
                    continue
                weight[tuple(c[:3])] += cnt
        ordered = [c for c, _n in weight.most_common(255)]
        self.colors = [TRANSPARENT_RGB] + ordered
        if len(weight) > 255:
            self.warnings.append("原图共 %d 种颜色，超过索引图上限，"
                                 "按像素用量保留了 255 色" % len(weight))

    # ---------- 画布 ----------
    def _collect_used(self):
        used = {}        # (g,i,flip) -> True
        frames = []
        for sp in self.plan:
            if not self.opt.enabled.get(sp.name, True):
                continue
            for fr in sp.frames:
                frames.append(fr)
                if not fr.blank:
                    flip = "H" in fr.flags
                    used[(fr.group, fr.image, flip)] = True
        if self.opt.export_all:
            for (g, i), _spr in self.ch.sff.sprites.items():
                used[(g, i, False)] = True
        return used, frames

    def _compute_canvas(self, used, frames):
        min_l = min_t = 0
        max_r = max_b = 0
        for fr in frames:
            if fr.blank:
                continue
            spr = self.ch.sff.get(fr.group, fr.image)
            if spr is None:
                continue
            flip = "H" in fr.flags
            ax = (spr.w - spr.ax) if flip else spr.ax
            ay = (spr.h - spr.ay) if "V" in fr.flags else spr.ay
            l = -ax + fr.ox
            t = -ay + fr.oy
            r = l + spr.w
            b = t + spr.h
            min_l, min_t = min(min_l, l), min(min_t, t)
            max_r, max_b = max(max_r, r), max(max_b, b)
        # export_all 会把 SFF 里**每一张**图都铺到同一画布上（用自身轴、
        # 无 AIR 偏移、无翻转，见 run() 里的伪帧）。这些没被 txt 引用的图
        # 也必须参与边界计算，否则头像 / 特效 / 备用动作会整片越界被裁。
        if self.opt.export_all:
            for spr in self.ch.sff.by_index:
                l, t = -spr.ax, -spr.ay
                min_l, min_t = min(min_l, l), min(min_t, t)
                max_r = max(max_r, l + spr.w)
                max_b = max(max_b, t + spr.h)
        m = max(1, int(self.opt.margin))
        ax = m - min_l
        ay = m - min_t
        w = max(1, ax + max_r + m)
        h = max(1, ay + max_b + m)
        self.axis = (ax, ay)
        self.canvas = (w, h)

    # ---------- 导出图片 ----------
    def _sprite_rgba(self, spr, pal):
        """把 ACT 换色应用上去，返回 RGBA。

        必须按 SFF 的**原始索引字节**查新色表，不能拿 RGB 反查原色表：
        原色表里常有多个索引是同一个 RGB（黑、透明格尤其多），RGB 反查
        会把它们全挤到第一个索引上，ACT 换色就丢色 / 串色了。
        """
        if not pal or pal == spr.pal:
            return spr.rgba
        if spr.idx is None:
            # 内嵌 PNG / 24bit 之类本身没有索引信息，ACT 换不上色，
            # 保持原样（这种情况下换色表对这张图无意义）。
            return spr.rgba
        w, h = spr.w, spr.h
        pix = spr.idx
        if len(pix) < w * h:               # 容忍解码不足，补透明索引 0
            pix = pix + bytes(w * h - len(pix))
        pix = pix[:w * h]
        p = Image.frombytes("P", (w, h), pix)
        p.putpalette(_flat_palette(pal))
        rgb = p.convert("RGBA")
        # 索引 0 恒为透明：按原始索引造 L 图，不能 convert("L")
        alpha = Image.frombytes("L", (w, h), pix).point(
            bytes([0] + [255] * 255))
        rgb.putalpha(alpha)
        return rgb

    def _make_frame(self, fr, path, spr=None):
        """spr 由调用方直接给时优先用它（SFF 里存在 (g,i) 重复节点，
        按编号查表只会拿到最后一张，必须按节点对象导出）。"""
        w, h = self.canvas
        ax, ay = self.axis
        canvas = Image.new("P", (w, h), 0)
        if spr is None and not fr.blank:
            spr = self.ch.sff.get(fr.group, fr.image)
        if spr is not None:
            flip = "H" in fr.flags
            sx = (spr.w - spr.ax) if flip else spr.ax
            sy = (spr.h - spr.ay) if "V" in fr.flags else spr.ay
            left, top = ax - sx + fr.ox, ay - sy + fr.oy
            rgba = self._sprite_rgba(spr, self._palette_for(spr))
            tile = _to_shared(rgba, self.colors, self.cache)
            if flip:
                tile = tile.transpose(Image.FLIP_LEFT_RIGHT)
            if "V" in fr.flags:
                tile = tile.transpose(Image.FLIP_TOP_BOTTOM)
            # 越界就裁一块贴进去，别让一张特效把整批导出弄崩
            if left < 0 or top < 0 or left + tile.width > w or \
                    top + tile.height > h:
                x0, y0 = max(0, left), max(0, top)
                x1, y1 = min(w, left + tile.width), min(h, top + tile.height)
                if x1 > x0 and y1 > y0:
                    sub = tile.crop((x0 - left, y0 - top,
                                     x1 - left, y1 - top))
                    canvas.paste(sub, (x0, y0))
                key = (fr.group, fr.image)
                if key not in self._crop_warned:
                    self._crop_warned.add(key)
                    self.warnings.append(
                        "帧 %d,%d 超出画布，已裁剪" % (fr.group, fr.image))
            else:
                canvas.paste(tile, (left, top))
        canvas.putpalette(_flat_palette(self.colors))
        canvas.info["transparency"] = 0
        canvas.save(path, transparency=0)
        return path

    def _frame_name(self, fr):
        flip = "_h" if "H" in fr.flags else ""
        flip += "_v" if "V" in fr.flags else ""
        return "%s_%d-%d%s.png" % (self.name, fr.group, fr.image, flip)

    # ---------- 音效 ----------
    def _snd_name(self, g, i):
        return "%s_s%d-%d.wav" % (self.name, g, i)

    def _export_sounds(self):
        for (g, i), body in self.ch.snd.sounds.items():
            path = os.path.join(self.folder, self._snd_name(g, i))
            with open(path, "wb") as fp:
                fp.write(body)
            self.snd_files[(g, i)] = "data/chars/%s/%s" % (
                self.name, os.path.basename(path))

    def _snd_path(self, g, i):
        return self.snd_files.get((g, i))

    # ---------- txt ----------
    def _clsn_union(self, boxes):
        if not boxes:
            return None
        u = Clsn(boxes[0].x1, boxes[0].y1, boxes[0].x2, boxes[0].y2)
        for b in boxes[1:]:
            u.union(b)
        return u

    def _clsn_largest(self, boxes):
        if not boxes:
            return None
        return max(boxes, key=lambda b: (b.x2 - b.x1) * (b.y2 - b.y1))

    def _fallback_bbox(self, fr):
        """没有 Clsn2 时按 alpha 包围盒兜底。

        返回值必须和 Clsn 一样是**相对脚底**的坐标：_anim_lines 会统一
        再 + (ax, ay) 换算成图内绝对像素。这里若直接算成绝对坐标，
        轴偏移会被加两次，bbox 会飞到画布外面去。
        """
        spr = None if fr.blank else self.ch.sff.get(fr.group, fr.image)
        if spr is None:
            return None
        bb = spr.rgba.getchannel("A").getbbox()
        if not bb:
            return None
        ax, ay = self.axis
        sx = (spr.w - spr.ax) if "H" in fr.flags else spr.ax
        sy = (spr.h - spr.ay) if "V" in fr.flags else spr.ay
        l, t = ax - sx + fr.ox, ay - sy + fr.oy
        return Clsn(l + bb[0] - ax, t + bb[1] - ay,
                    l + bb[2] - ax, t + bb[3] - ay)

    def _clamp_box(self, x, y, w, h):
        """把框夹进画布：MUGEN 的 Clsn 偶尔比导出的画布还大。"""
        cw, ch = self.canvas
        x = min(max(0, int(x)), max(0, cw - 1))
        y = min(max(0, int(y)), max(0, ch - 1))
        w = max(0, min(int(w), cw - x))
        h = max(0, min(int(h), ch - y))
        return (x, y, w, h)

    def _frame_sounds(self, sp, fi, fr):
        """返回该帧要写的音效路径（可能多个，OpenBOR 一帧一个 sound）。"""
        keys = []
        raw = sp.sounds or {}
        # time: 提示要按累计 tick 折算
        cum = 0
        for j, f in enumerate(sp.frames):
            for k, v in list(raw.items()):
                if isinstance(k, str) and k.startswith("time:"):
                    t = int(k.split(":")[1])
                    if cum <= t < cum + max(1, f.ticks):
                        if j == fi:
                            keys.append(v)
            cum += max(1, f.ticks)
        if fi in raw and not isinstance(raw[fi], str):
            keys.append(raw[fi])
        # HitDef 的 hitsound 挂到有攻击框的帧
        if fr.clsn1 and sp.state_no:
            for g, i in self.ch.cns.hit_sounds(sp.state_no):
                keys.append((g, i))
        out = []
        for k in keys:
            p = self._snd_path(k[0], k[1])
            if p:
                out.append(p)
            else:
                self.warnings.append("音效 %d,%d 在 SND 里找不到" % k)
        return out[:1]              # 一帧只写一个 sound

    def _anim_lines(self, sp):
        ax, ay = self.axis
        lines = ["anim %s" % sp.name]
        n = len(sp.frames)
        if n == 0:
            return []
        if sp.loop:
            s = 0
            for i, f in enumerate(sp.frames):
                if f.loop_start:
                    s = i
                    break
            lines.append("\tloop\t1 %d %d" % (s, n - 1))
        if sp.name == "fall" and n > 1:
            lines.append("\tlandframe\t%d 0" % (n - 1))
        last = {"delay": None, "offset": None, "bbox": None,
                "attack": None, "sound": None}
        scale = max(0.01, float(self.opt.delay_scale))
        dmg_div = max(0.01, float(self.opt.damage_div))
        for fi, fr in enumerate(sp.frames):
            delay = max(1, int(round(fr.ticks * scale)))
            if delay != last["delay"]:
                lines.append("\tdelay\t%d" % delay)
                last["delay"] = delay
            off = (ax, ay)
            if off != last["offset"]:
                lines.append("\toffset\t%d %d" % off)
                last["offset"] = off

            boxes2 = fr.clsn2
            u = self._clsn_union(boxes2) if boxes2 else self._fallback_bbox(fr)
            if u is not None:
                bx, by, bw, bh = self._clamp_box(
                    ax + u.x1, ay + u.y1,
                    u.x2 - u.x1, u.y2 - u.y1)
                bb = (bx, by, bw, bh, 0)
                if bb != last["bbox"]:
                    lines.append("\tbbox\t%d %d %d %d %d" % bb)
                    last["bbox"] = bb

            atk = None
            if fr.clsn1:
                if self.opt.attack_merge == "largest":
                    a = self._clsn_largest(fr.clsn1)
                    boxes1 = [a] if a else []
                elif self.opt.attack_merge == "each":
                    boxes1 = fr.clsn1
                else:
                    a = self._clsn_union(fr.clsn1)
                    boxes1 = [a] if a else []
                dmg = sp.damage
                base = max(1, int(round((dmg or 20) / dmg_div))) if dmg \
                    else 5
                for bi, b in enumerate(boxes1[:4]):
                    cmd = "attack%d" % (bi + 1)
                    vx, vy, vw, vh = self._clamp_box(
                        ax + b.x1, ay + b.y1,
                        b.x2 - b.x1, b.y2 - b.y1)
                    vals = (vx, vy, vw, vh,
                            base, 0, 1, 0, 8, 12)
                    lines.append("\t%s\t%d %d %d %d %d %d %d %d %d %d"
                                 % ((cmd,) + vals))
                atk = tuple(boxes1)
            elif last["attack"] is not None:
                lines.append("\tattack\t0")
            last["attack"] = atk

            snds = self._frame_sounds(sp, fi, fr)
            if snds and snds[0] != last["sound"]:
                lines.append("\tsound\t%s" % snds[0])
                last["sound"] = snds[0]

            fname = self._frame_name(fr)
            path = os.path.join(self.folder, fname)
            # 按「本轮已生成」缓存，不能按「文件已存在」：重复导入同一个
            # 角色时画布/色表可能变了，旧尺寸的 PNG 必须重画，否则 txt 里
            # 的 offset / bbox 会和图片对不上。
            if fname not in self.frame_files:
                self._make_frame(fr, path)
            lines.append("\tframe\tdata/chars/%s/%s" % (self.name, fname))
            self.frame_files[fname] = True
        lines.append("")
        return lines

    def _header_lines(self):
        ch, opt = self.ch, self.opt
        c = ch.cns.constants
        life = _as_float(c.get("life"), 1000)
        power = _as_float(c.get("power"), 1000)
        walk = abs(_as_float(c.get("velocity.walk.fwd",
                                  c.get("walk.fwd")), 3.0))
        jump_y = abs(_as_float(c.get("velocity.jump.neu",
                                    c.get("jump.neu")), 8.0))
        yaccel = max(0.01, _as_float(c.get("movement.yaccel",
                                           c.get("yaccel")), 0.4))
        h_mugen = jump_y * jump_y / (2 * yaccel)
        jumpheight = max(1, int(round(math.sqrt(max(1.0, h_mugen) / 5.0))))
        speed = max(1, int(round(walk * float(opt.speed_mul))))
        health = max(1, int(round(life / max(0.01, float(opt.damage_div)))))
        mp = max(1, int(round(power / max(0.01, float(opt.damage_div)))))
        lines = []
        lines.append("# 由 mugen_import.py 从 %s 生成" %
                     os.path.basename(ch.def_info.path))
        lines.append("# 源角色：%s / %s" %
                     (ch.def_info.displayname, ch.def_info.author or "-"))
        lines.append("name\t\t%s" % self.name)
        lines.append("type\t\tplayer")
        lines.append("health\t\t%d" % health)
        lines.append("mp\t\t%d" % mp)
        lines.append("mprate\t\t1")
        lines.append("speed\t\t%d" % speed)
        lines.append("jumpheight\t%d" % jumpheight)
        lines.append("gfxshadow\t1")
        lines.append("combostyle\t1")
        ico = self._export_icon()
        if ico:
            lines.append("icon\t\t%s" % ico)
        die = self._die_sound()
        if die:
            lines.append("diesound\t%s" % die)
        atk_n = sum(1 for sp in self.plan
                    if sp.name.startswith("attack") and
                    self.opt.enabled.get(sp.name, True))
        if atk_n > 1:
            lines.append("atchain\t%s" %
                         " ".join(str(i + 1) for i in range(atk_n)))
        for sp in self.plan:
            if sp.special_com and self.opt.enabled.get(sp.name, True):
                seq = " ".join(sp.special_com)
                lines.append("com\t\t%s %s" % (seq, sp.name))
        lines.append("")
        return lines

    def _export_icon(self):
        spr = self.ch.sff.get(9000, 0)
        if spr is None:
            return None
        path = os.path.join(self.folder, "%s_ico.png" % self.name)
        q = _to_shared(spr.rgba, self.colors, self.cache)
        q.save(path, transparency=0)
        return "data/chars/%s/%s_ico.png" % (self.name, self.name)

    def _die_sound(self):
        for st in (5150, 5110, 5100, 5050):
            for _hint, g, i in self.ch.cns.sounds_of(st):
                p = self._snd_path(g, i)
                if p:
                    return p
        return None

    def _write_palette_image(self):
        """给 `palette` 命令用：16x16 的 256 色索引图。"""
        im = Image.new("P", (16, 16))
        im.putdata(list(range(256)))
        im.putpalette(_flat_palette(self.colors))
        im.info["transparency"] = 0
        p = os.path.join(self.folder, "%s_pal.png" % self.name)
        im.save(p, transparency=0)
        return "data/chars/%s/%s_pal.png" % (self.name, self.name)

    def _write_extras(self, used_actions):
        # 复制 ACT 备用色表
        for i, (src, _cols) in enumerate(self.ch.acts, 1):
            try:
                shutil.copyfile(src, os.path.join(
                    self.folder, "%s_pal%d.act" % (self.name, i)))
            except Exception:
                pass
        with open(os.path.join(self.folder, "axis.txt"), "w",
                  encoding="utf-8") as fp:
            fp.write("X axis: %d\nY axis: %d\n" % self.axis)
        # 全部动作清单（方便手工补动画）
        with open(os.path.join(self.folder, "全部动作.txt"), "w",
                  encoding="utf-8") as fp:
            fp.write("# MUGEN 动作号 -> 本目录导出的图片\n")
            fp.write("# 画布 %d x %d，轴 (%d,%d)\n\n" %
                     (self.canvas[0], self.canvas[1],
                      self.axis[0], self.axis[1]))
            for no in sorted(self.ch.air):
                a = self.ch.air[no]
                names = " ".join(self._frame_name(f) for f in a.frames)
                fp.write("[%d] %d 帧%s\n  %s\n" %
                         (no, len(a.frames),
                          "  Loopstart=%d" % a.loop_start
                          if a.loop_start is not None else "", names))

    def _write_report(self, used_actions):
        ch, opt = self.ch, self.opt
        lines = []
        lines.append("MUGEN -> OpenBOR 转换报告")
        lines.append("=" * 60)
        lines.append(ch.summary())
        lines.append("")
        lines.append("输出目录：%s" % self.folder)
        lines.append("画布：%d x %d；统一 offset：%d %d；共用色表：%d 色"
                     "（第 0 格透明）" %
                     (self.canvas[0], self.canvas[1],
                      self.axis[0], self.axis[1], len(self.colors)))
        lines.append("时间：1 MUGEN tick(1/60s) = %.4f OpenBOR delay(10ms)"
                     % float(opt.delay_scale))
        lines.append("")
        lines.append("动画编排：")
        lines.append("%-18s %-10s %-6s %-6s %s" %
                     ("OpenBOR", "MUGEN动作", "帧数", "循环", "备注"))
        for sp in self.plan:
            ok = self.opt.enabled.get(sp.name, True)
            lines.append("%-18s %-10s %-6d %-6s %s%s" %
                         (sp.name, sp.action_no, len(sp.frames),
                          "是" if sp.loop else "否", sp.note,
                          "" if ok else "  [未生成]"))
        lines.append("")
        sff = self.ch.sff
        lines.append("生成文件：txt 帧图 %d 张 / SFF 原始图 %d 张 / "
                     "音效 %d 个 / 1 个实体 txt" %
                     (len(self.frame_files), len(self.all_sprite_files),
                      len(self.snd_files)))
        nodes = len(sff.by_index)
        dup = nodes - len(sff.sprites)
        lines.append("SFF 覆盖核对：头部声明 %d 个节点，实际解析 %d 个"
                     "（其中 %d 个组号重复，用 _dupN 区分），已导出 %d 张%s" %
                     (sff.declared_sprites, nodes, dup,
                      len(self.all_sprite_files),
                      "" if nodes == len(self.all_sprite_files)
                      else "  ← 有遗漏！"))
        if sff.declared_sprites and nodes < sff.declared_sprites:
            lines.append("注意：头部声明的节点数比解析出的多，详情见下方"
                         "警告；已解析的节点仍全部导出了。")
        lines.append("")
        lines.append("all_ 前缀 = SFF 原始图（用自身轴、无偏移无翻转，"
                     "不写进 txt），用于手工补动画 / 找 flash 打击特效帧；"
                     "txt 引用的帧图仍是 %s_组号-图号.png。" % self.name)
        if opt.write_models_line:
            req = models_requirements(self.plan, opt.enabled)
            lines.append("")
            lines.append("把下面几行加进 data/models.txt 即可注册：")
            # 编号动画上限是 models.txt 的全局设置，不写在实体 txt 里；
            # MUGEN 角色招式多，默认 maxattacks=4 / maxfreespecials=8 不够，
            # 不抬高的话编辑器会报「超出上限」、引擎也不认后面的动画。
            for key in ("maxattacks", "maxfreespecials"):
                if key in req:
                    lines.append("%s\t%d" % (key, req[key]))
            lines.append("load\t%s\tdata/chars/%s/%s.txt" %
                         (self.name, self.name, self.name))
        lines.append("")
        lines.append("仍需手工调的部分（MUGEN 的表达式没法直译）：")
        lines.append("- 伤害/击退/硬直：damage 里的 fvar/ifelse 表达式只取了"
                     "首个数字，attack1 的 pause/z 用了通用值")
        lines.append("- 位移：velset / VelAdd / 惯性 / 空中取消没有搬运，"
                     "需要按手感补 move / jumpmove / cancel")
        lines.append("- 必杀输入：斜向(DF/DB/UF/UB)按过渡键略去，"
                     "a/b/c/x/y/z 映射到 a/a2/a3，组合键只取第一个")
        lines.append("- fall / rise / death：不同角色的 common states "
                     "差异大，落地帧与起身分段可能需要微调")
        if self.warnings:
            lines.append("")
            lines.append("警告（%d 条）：" % len(self.warnings))
            for w in self.warnings[:80]:
                lines.append("  - " + w)
        p = os.path.join(self.folder, "转换报告.txt")
        with open(p, "w", encoding="utf-8") as fp:
            fp.write("\n".join(lines))
        self.report_path = p

    # ---------- 主流程 ----------
    def run(self):
        os.makedirs(self.folder, exist_ok=True)
        used, frames = self._collect_used()
        self.progress(0, 6, "分析图像…")
        sprites = []
        seen = set()
        for fr in frames:
            if fr.blank:
                continue
            spr = self.ch.sff.get(fr.group, fr.image)
            if spr and id(spr) not in seen:
                seen.add(id(spr))
                sprites.append(spr)
        if self.opt.export_all:
            for spr in self.ch.sff.by_index:
                if id(spr) not in seen:
                    seen.add(id(spr))
                    sprites.append(spr)
        self._build_colors(sprites)
        self._compute_canvas(used, frames)
        self.progress(1, 6, "导出音效…")
        self._export_sounds()
        pal_path = self._write_palette_image()
        self.progress(2, 6, "排版动画…")
        active = [sp for sp in self.plan
                  if self.opt.enabled.get(sp.name, True)]
        lines = self._header_lines()
        # palette 指令放在 header 末尾（不覆盖 com / atchain）
        lines.insert(1, "palette\t%s" % pal_path)
        for i, sp in enumerate(active):
            self.progress(3, 6, "生成 %s…" % sp.name)
            lines.extend(self._anim_lines(sp))
        self.txt_path = os.path.join(self.folder, self.name + ".txt")
        with open(self.txt_path, "w", encoding="utf-8", newline="\n") as fp:
            fp.write("\n".join(lines).rstrip() + "\n")
        self.progress(4, 6, "导出 SFF 全部图像…")
        if self.opt.export_all:
            # SFF 里**每一张**图都单独导出一份原始图（自身轴、无 AIR 偏移、
            # 无翻转），用 all_ 前缀和 txt 帧图分开。击打闪光 flash 帧、
            # 备用动作、2 万多的大组号、658 这类冷门编号，即使 txt 完全
            # 不引用也照样落到文件夹里；不再因为和帧图同名而跳过。
            # 遍历 by_index（**每一个节点**），不能用 sprites 字典：
            # 不少角色有同 (组号,图号) 的重复节点，字典只留最后一张，
            # 前面的图就永远导不出来了。重复的加 _dupN 后缀区分。
            name_count = {}
            for k, spr in enumerate(self.ch.sff.by_index):
                base = "%s_all_%d-%d" % (self.name, spr.group, spr.image)
                n = name_count.get(base, 0)
                name_count[base] = n + 1
                fname = base + ("" if n == 0 else "_dup%d" % n) + ".png"
                fr = AirFrame(spr.group, spr.image, 0, 0, 1, [])
                self._make_frame(fr, os.path.join(self.folder, fname),
                                 spr=spr)
                self.all_sprite_files[k] = fname
        self.progress(5, 6, "写报告…")
        used_actions = sorted({sp.action_no for sp in active})
        self._write_extras(used_actions)
        self._write_report(used_actions)
        self.progress(6, 6, "完成")
        return self.txt_path


# ====================================================================
# models.txt 注册
# ====================================================================
def models_requirements(plan, enabled=None):
    """算这个角色需要的编号动画上限。

    OpenBOR 把 maxattacks / maxfreespecials 写在 **models.txt**（全局），
    不是实体 txt 的 header；编辑器 bor_data 默认 4 / 8。MUGEN 角色动辄
    十几个招式，不抬高上限就会报「超出上限 / Invalid animation name」。
    """
    enabled = enabled or {}
    need = {"maxattacks": 0, "maxfreespecials": 0}
    for sp in plan:
        if not enabled.get(sp.name, True):
            continue
        m = re.match(r"^(attack|freespecial)(\d*)$", sp.name.lower())
        if not m:
            continue
        num = int(m.group(2)) if m.group(2) else 1
        key = "maxattacks" if m.group(1) == "attack" \
            else "maxfreespecials"
        need[key] = max(need[key], num)
    return {k: v for k, v in need.items() if v > 0}


def register_in_models(models_path, name, rel, requirements=None):
    """把实体注册进 models.txt，并按需抬高编号动画上限。

    上限「只升不降」，不会影响目录里已有的其他角色。返回 (ok, changes)。
    """
    requirements = requirements or {}
    if not os.path.isfile(models_path):
        return False, ["models.txt 不存在：%s" % models_path]
    try:
        with open(models_path, "r", encoding="utf-8",
                  errors="replace") as fp:
            lines = fp.read().splitlines()
    except Exception as ex:
        return False, ["读不了 models.txt：%s" % ex]

    def code_of(raw):
        c = raw.strip()
        for mark in ("#", "//", ";"):
            if mark in c:
                c = c.split(mark, 1)[0]
        return c.strip().split()

    changes = []
    for key, want in sorted(requirements.items()):
        cur, idx = None, None
        for i, raw in enumerate(lines):
            t = code_of(raw)
            if len(t) >= 2 and t[0].lower() == key:
                try:
                    cur, idx = int(t[1]), i
                except ValueError:
                    pass
                break
        if cur is not None and cur >= want:
            continue
        line = "%s\t%d" % (key, want)
        if idx is not None:
            lines[idx] = line
            changes.append("%s %d -> %d" % (key, cur, want))
        else:
            lines.append(line)
            changes.append("%s -> %d" % (key, want))

    exists = any(len(code_of(r)) >= 3 and
                 code_of(r)[0].lower() in ("load", "know") and
                 code_of(r)[1].lower() == name.lower()
                 for r in lines)
    if not exists:
        lines.append("load\t%s\t%s" %
                     (name, str(rel).replace("\\", "/")))
        changes.append("load %s" % name)

    if changes:
        try:
            with open(models_path, "w", encoding="utf-8",
                      newline="\n") as fp:
                fp.write("\n".join(lines).rstrip() + "\n")
        except Exception as ex:
            return False, ["写不了 models.txt：%s" % ex]
    return True, changes


# ====================================================================
# 对话框（UI 也放在这个新文件里，现有文件只加一个按钮）
# ====================================================================
from PyQt5.QtCore import Qt                                     # noqa: E402
from PyQt5.QtWidgets import (QAbstractItemView, QCheckBox,     # noqa: E402
                             QComboBox, QDialog, QDoubleSpinBox,
                             QFileDialog, QFormLayout, QGroupBox,
                             QHBoxLayout, QHeaderView, QLabel,
                             QLineEdit, QMessageBox, QProgressBar,
                             QPushButton, QSpinBox, QTableWidget,
                             QTableWidgetItem, QVBoxLayout, QWidget)
from PyQt5.QtGui import QFont, QColor                            # noqa: E402


class MugenImportDialog(QDialog):
    """选 .def -> 看解析结果与动画编排 -> 生成角色文件夹。"""

    def __init__(self, parent=None, data_dir=""):
        super().__init__(parent)
        self.data_dir = data_dir or ""
        self.char = None
        self.plan = []
        self.opt = Options()
        self.result = None          # (name, txt_path)
        self.gen = None             # 生成完的 Generator，UI 注册时用
        self.models_requirements = {}   # 需要写进 models.txt 的上限
        self.setWindowTitle("导入 MUGEN 角色")
        self.resize(760, 680)
        v = QVBoxLayout(self)

        row = QHBoxLayout()
        self.ed_def = QLineEdit()
        self.ed_def.setPlaceholderText("选择 MUGEN 角色的 .def 文件")
        btn_pick = QPushButton("浏览…")
        btn_pick.clicked.connect(self._pick)
        row.addWidget(QLabel("DEF:"))
        row.addWidget(self.ed_def, 1)
        row.addWidget(btn_pick)
        v.addLayout(row)

        self.lbl_info = QLabel("（未载入）")
        self.lbl_info.setWordWrap(True)
        self.lbl_info.setProperty("role", "dim")
        v.addWidget(self.lbl_info)

        box = QGroupBox("转换设置")
        f = QFormLayout(box)
        self.ed_out = QLineEdit()
        self.ed_out.setPlaceholderText("输出根目录（默认 data/chars）")
        f.addRow("输出根目录:", self.ed_out)
        self.ed_name = QLineEdit()
        f.addRow("实体名 / 文件夹名:", self.ed_name)
        self.cmb_pal = QComboBox()
        f.addRow("色表:", self.cmb_pal)
        self.sp_delay = QDoubleSpinBox()
        self.sp_delay.setRange(0.2, 10.0)
        self.sp_delay.setSingleStep(0.1)
        self.sp_delay.setValue(round(DELAY_RATIO, 3))
        self.sp_delay.setToolTip("1 MUGEN tick 换多少 OpenBOR delay；"
                                 "默认 5/3 ≈ 1.667")
        f.addRow("时间系数:", self.sp_delay)
        self.sp_dmg = QDoubleSpinBox()
        self.sp_dmg.setRange(0.1, 1000.0)
        self.sp_dmg.setValue(10.0)
        f.addRow("生命/伤害除数:", self.sp_dmg)
        self.sp_speed = QDoubleSpinBox()
        self.sp_speed.setRange(0.1, 100.0)
        self.sp_speed.setValue(4.0)
        f.addRow("速度系数:", self.sp_speed)
        self.sp_margin = QSpinBox()
        self.sp_margin.setRange(0, 256)
        self.sp_margin.setValue(16)
        f.addRow("画布留白(px):", self.sp_margin)
        self.cmb_atk = QComboBox()
        self.cmb_atk.addItems(["并集（安全，推荐）", "最大框", "逐框（可能多次命中）"])
        f.addRow("多个攻击框:", self.cmb_atk)
        self.ck_all = QCheckBox("导出 SFF 里全部图像（未被引用的也导出）")
        self.ck_all.setChecked(True)
        f.addRow("", self.ck_all)
        self.ck_extras = QCheckBox("生成 waiting / select 等附加动画")
        self.ck_extras.setChecked(True)
        f.addRow("", self.ck_extras)
        self.ck_reg = QCheckBox("生成后在 models.txt 注册（可选）")
        self.ck_reg.setChecked(True)
        f.addRow("", self.ck_reg)
        v.addWidget(box)

        v.addWidget(QLabel("动画编排（取消勾选就不生成这个动画）："))
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(
            ["生成", "OpenBOR 动画", "MUGEN 动作", "帧数", "备注"])
        self.table.horizontalHeader().setSectionResizeMode(
            4, QHeaderView.Stretch)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        v.addWidget(self.table, 1)

        self.prog = QProgressBar()
        self.prog.setVisible(False)
        self.prog.setTextVisible(True)
        v.addWidget(self.prog)

        brow = QHBoxLayout()
        self.btn_parse = QPushButton("重新解析")
        self.btn_parse.clicked.connect(self._load)
        self.btn_gen = QPushButton("生成角色文件夹")
        self.btn_gen.setEnabled(False)
        self.btn_gen.clicked.connect(self._generate)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        brow.addStretch(1)
        brow.addWidget(self.btn_parse)
        brow.addWidget(self.btn_gen)
        brow.addWidget(btn_cancel)
        v.addLayout(brow)

        if self.data_dir:
            self.ed_out.setText(os.path.join(self.data_dir, "chars"))

    def _pick(self):
        start = self.data_dir or os.path.dirname(self.ed_def.text())
        p, _ = QFileDialog.getOpenFileName(
            self, "选择 MUGEN 角色 .def", start,
            "MUGEN 定义 (*.def);;所有文件 (*.*)")
        if p:
            self.ed_def.setText(p)
            self._load()

    def _load(self):
        p = self.ed_def.text().strip()
        if not p or not os.path.exists(p):
            QMessageBox.information(self, "导入 MUGEN 角色", "先选一个 .def 文件")
            return
        try:
            self.char = MugenChar(p)
            self.plan = build_plan(self.char)
        except Exception as ex:
            self.char = None
            self.plan = []
            self.btn_gen.setEnabled(False)
            QMessageBox.warning(self, "解析失败", str(ex))
            return
        nm = _safe_name(default_entity_name(self.char))
        self.ed_name.setText(nm)
        if not self.ed_out.text().strip():
            self.ed_out.setText(
                os.path.join(self.data_dir or os.path.dirname(p), "chars"))
        self.cmb_pal.clear()
        self.cmb_pal.addItem("SFF 自带色表", 0)
        for i, (src, _cols) in enumerate(self.char.acts, 1):
            self.cmb_pal.addItem(os.path.basename(src), i)
        if self.char.def_info.pal_defaults:
            i = self.char.def_info.pal_defaults[0]
            if 0 < i <= len(self.char.acts):
                self.cmb_pal.setCurrentIndex(i)
        self.lbl_info.setText(self.char.summary())
        self._fill_table()
        self.btn_gen.setEnabled(True)

    def _fill_table(self):
        self.table.setRowCount(0)
        for sp in self.plan:
            r = self.table.rowCount()
            self.table.insertRow(r)
            ck = QTableWidgetItem()
            ck.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            ck.setCheckState(Qt.Checked)
            self.table.setItem(r, 0, ck)
            for c, val in enumerate((sp.name, str(sp.action_no),
                                     str(len(sp.frames)), sp.note), 1):
                it = QTableWidgetItem(val)
                self.table.setItem(r, c, it)
        self.table.resizeColumnToContents(0)
        self.table.resizeColumnToContents(1)
        self.table.resizeColumnToContents(2)
        self.table.resizeColumnToContents(3)

    def _collect_options(self):
        o = self.opt
        o.name = _safe_name(self.ed_name.text() or
                            (self.char.def_info.name if self.char else ""))
        o.out_dir = self.ed_out.text().strip() or os.path.join(
            self.data_dir or ".", "chars")
        o.palette_index = self.cmb_pal.currentData() or 0
        o.delay_scale = self.sp_delay.value()
        o.damage_div = self.sp_dmg.value()
        o.speed_mul = self.sp_speed.value()
        o.margin = self.sp_margin.value()
        o.attack_merge = ("union", "largest", "each")[
            max(0, self.cmb_atk.currentIndex())]
        o.export_all = self.ck_all.isChecked()
        o.generate_extras = self.ck_extras.isChecked()
        o.register = self.ck_reg.isChecked()
        o.enabled = {}
        for r in range(self.table.rowCount()):
            it = self.table.item(r, 0)
            nm = self.table.item(r, 1).text()
            o.enabled[nm] = (it is not None and
                             it.checkState() == Qt.Checked)
        if not o.generate_extras:
            for nm in ("waiting", "select", "victory"):
                o.enabled[nm] = False

    def _on_progress(self, cur, total, msg):
        self.prog.setMaximum(total)
        self.prog.setValue(cur)
        self.prog.setFormat(msg)
        QApplication.processEvents()

    def _generate(self):
        if not self.char:
            return
        self._collect_options()
        out = os.path.join(self.opt.out_dir, self.opt.name)
        if os.path.isdir(out) and os.listdir(out):
            r = QMessageBox.question(
                self, "导入 MUGEN 角色",
                "目录已经存在且不为空：\n%s\n继续会覆盖同名文件，确定？" % out,
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if r != QMessageBox.Yes:
                return
        self.prog.setVisible(True)
        self.btn_gen.setEnabled(False)
        try:
            gen = Generator(self.char, self.plan, self.opt,
                            progress=self._on_progress)
            txt = gen.run()
        except Exception as ex:
            self.btn_gen.setEnabled(True)
            QMessageBox.warning(self, "生成失败", str(ex))
            return
        self.gen = gen
        self.models_requirements = models_requirements(
            self.plan, self.opt.enabled)
        self.result = (self.opt.name, txt)
        self.opt.register = self.ck_reg.isChecked()
        QMessageBox.information(
            self, "导入 MUGEN 角色",
            "已生成：\n%s\n\n"
            "txt 帧图 %d 张、SFF 原始图 %d 张、音效 %d 个。\n"
            "细节见目录里的《转换报告.txt》。" %
            (txt, len(gen.frame_files), len(gen.all_sprite_files),
             len(gen.snd_files)))
        self.accept()


# QApplication 在对话框的进度回调里用，单独导入避免顶层依赖顺序问题
from PyQt5.QtWidgets import QApplication                        # noqa: E402


# ====================================================================
# 命令行（无 UI，便于批量 / 自测）
# ====================================================================
def cli_main(argv=None):
    ap = argparse.ArgumentParser(description="MUGEN 角色 -> OpenBOR 角色文件夹")
    ap.add_argument("--def", dest="def_path", required=True)
    ap.add_argument("--out", dest="out_dir", required=True)
    ap.add_argument("--name", default="")
    ap.add_argument("--palette", type=int, default=0)
    ap.add_argument("--delay", type=float, default=DELAY_RATIO)
    ap.add_argument("--damage-div", type=float, default=10.0)
    ap.add_argument("--speed", type=float, default=4.0)
    ap.add_argument("--no-all", action="store_true",
                    help="只导出被 txt 引用的图像")
    args = ap.parse_args(argv)
    ch = MugenChar(args.def_path)
    plan = build_plan(ch)
    opt = Options()
    opt.name = args.name
    opt.out_dir = args.out_dir
    opt.palette_index = args.palette
    opt.delay_scale = args.delay
    opt.damage_div = args.damage_div
    opt.speed_mul = args.speed
    opt.export_all = not args.no_all
    gen = Generator(ch, plan, opt)
    txt = gen.run()
    print(ch.summary())
    print("画布", gen.canvas, "轴", gen.axis, "色数", len(gen.colors))
    print("动画", len(plan), "帧图", len(gen.frame_files),
          "SFF原始图", len(gen.all_sprite_files),
          "音效", len(gen.snd_files))
    print("SFF 覆盖：头部声明 %d / 实际解析 %d / 已导出 %d" %
          (ch.sff.declared_sprites, len(ch.sff.by_index),
           len(gen.all_sprite_files)))
    print("txt:", txt)
    print("报告:", gen.report_path)
    if gen.warnings:
        print("警告 %d 条，例：" % len(gen.warnings))
        for w in gen.warnings[:8]:
            print("  -", w)
    return 0


if __name__ == "__main__":
    sys.exit(cli_main())
