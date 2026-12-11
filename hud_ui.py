# -*- coding: utf-8 -*-
"""界面设置（HUD）：编辑 levels.txt 的 HUD 位置 / 尺寸 + lifebar.txt 的颜色。

- 左侧：预览实体（models.txt）、画布预览（血量 / 背景色）、血条尺寸
  （lbarsize / mpbarsize / olbarsize）、血条颜色（lifebar.txt）、玩家 HUD 位置
  （p{#}life / icon / mp / lifex / lifen / score）、敌方 HUD 位置
  （e{#}life / icon / name）。
- 右侧：按 video.txt 尺寸画一张假屏幕，实时预览血条 / MP 条 / 头像 / 名字 / 分数
  的位置与颜色；组件可直接拖动，拖动时左侧数值同步。

改动**不自动落盘**，右上角会显示「● 未保存」，点「保存」或 Ctrl+S 写回
levels.txt / lifebar.txt；Ctrl+Z / Ctrl+Shift+Z 撤销重做（快照带两份文本）。
"""
import os

from PyQt5.QtCore import QPointF, QRectF, QSize, Qt, QTimer
from PyQt5.QtGui import QColor, QIcon, QImage, QPainter, QPen
from PyQt5.QtWidgets import (QCheckBox, QColorDialog, QComboBox, QGridLayout,
                             QGroupBox, QHBoxLayout, QLabel, QMessageBox,
                             QProgressBar, QPushButton, QScrollArea, QSlider,
                             QSpinBox, QSplitter, QVBoxLayout, QWidget)

import bor_data as bl
from bor_view import make_btn
from core import QSS, iu

# ---- 玩家 / 敌方 HUD 元素规格：(中文名, 命令模板{n}, 参数个数, 是否带 font) ----
PLAYER_ELEMS = [
    ("血条位置", "p{n}life", 2, False),
    ("头像位置", "p{n}icon", 2, False),
    ("MP 条位置", "p{n}mp", 2, False),
    ("× 位置", "p{n}lifex", 2, True),
    ("命数位置", "p{n}lifen", 2, True),
]
# 玩家名字 / 分数（score）：x1 y1 名字、x2 y2 连线、x3 y3 分数、font
SCORE_FIELDS = ["名字X", "名字Y", "杠X", "杠Y", "分数X", "分数Y", "字体"]
ENEMY_ELEMS = [
    ("敌方血条", "e{n}life", 2, False),
    ("敌方头像", "e{n}icon", 2, False),
    ("敌方名字", "e{n}name", 2, True),
]

# 实体 txt 里 HUD 重定义字段 → 左侧控件模板的映射（显示实体定义的位置数值）
_OVERRIDE_MAP = {
    "player": {"p{n}life": "lifeposition",
               "p{n}icon": "iconposition",
               "p{n}score": "nameposition"},
    "enemy": {"e{n}life": "lifeposition",
              "e{n}icon": "iconposition",
              "e{n}name": "nameposition"},
}

BAR_SIZE_CMDS = [
    ("血条", "lbarsize"),
    ("MP 条", "mpbarsize"),
    ("敌方血条", "olbarsize"),
]

# 位置/尺寸输入框的紧凑宽度（像素），避免 HUD 设置页控件普遍过宽。
_SPIN_W = 52
_SPIN_W_SMALL = 44

# 锁定/解锁图标（画布可拖动组件的 lock 按钮）
_ICO_LOCK = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "ico", "icons8-lock.png")
_ICO_UNLOCK = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "ico", "icons8-unlock.png")

COLOR_CMDS = [
    ("阴影/框", "blackbox", (0, 0, 0)),
    ("外框", "whitebox", (255, 255, 255)),
    ("color25", "color25", (255, 0, 0)),
    ("color50", "color50", (255, 128, 0)),
    ("color100", "color100", (0, 255, 0)),
    ("color200", "color200", (0, 192, 255)),
    ("color300", "color300", (0, 96, 255)),
    ("color400", "color400", (255, 255, 0)),
    ("color500", "color500", (255, 0, 255)),
    ("MP 颜色", "colormagic", (0, 120, 255)),
    ("MP 溢出", "colormagic2", (0, 255, 255)),
]

_LIFEBAR_CMDS = {c for _, c, _ in COLOR_CMDS}

# timeloc 默认位置（levels.txt 没写时引擎用这个）：x y w h noborder
# timeloc 默认位置（levels.txt 没写时引擎用这个）：x y w h noborder font
# font 默认 3（font4.gif）；引擎里第 6 参数缺省/为 -1 时都回落到 3。
TIMELOC_DEFAULT = (149, 4, 21, 20, 0, 3)

# 实体 Header（type/icon/name）缓存：按 (路径, mtime, size) 缓存，避免每次进
# HUD 页都对几百个实体 txt 重新读盘（初次进入会卡很久的主要原因之一）。
_ENT_HEADER_CACHE = {}

# 实体 HUD 重定义字段（lifebarstatus/lifeposition/nameposition/iconposition）
# 懒加载缓存：只在切换实体时读，同样按 (路径, mtime, size) 缓存。
_ENT_OVERRIDE_CACHE = {}


def _ints(args, n, default=0):
    out = []
    for i in range(n):
        out.append(bl._i(args[i]) if i < len(args) else default)
    return out


class GameFont:
    """OpenBOR 位图字体（data/font.gif、font2.gif … font8.gif）。

    字形按 16×16 网格排布（256 个字符，ASCII 码即格号）；透明色 = 调色板
    第 0 色。字体索引映射：0=font.gif、1=font2.gif …（和手册一致）。
    """

    GRID = 16

    def __init__(self, path):
        self.qimg = None
        self.gw = self.gh = 0
        self._glyph_w = {}
        if path and os.path.isfile(path):
            try:
                rgba = iu.openbor_rgba(iu.load(path))
                self.qimg = iu.pil_to_qimage(rgba)
                self.gw = max(1, self.qimg.width() // self.GRID)
                self.gh = max(1, self.qimg.height() // self.GRID)
                self._compute_widths(rgba)
            except Exception:
                self.qimg = None

    def _compute_widths(self, rgba):
        """每个字形按实际非透明像素宽度（OpenBOR 字体不是等宽的）。"""
        self._glyph_w = {}
        for idx in range(self.GRID * self.GRID):
            row, col = idx // self.GRID, idx % self.GRID
            maxx = -1
            for y in range(row * self.gh, (row + 1) * self.gh):
                for x in range(col * self.gw, (col + 1) * self.gw):
                    r, g, b, a = rgba.getpixel((x, y))
                    if a > 0:
                        maxx = max(maxx, x - col * self.gw)
            self._glyph_w[idx] = maxx + 1 if maxx >= 0 else self.gw // 2

    @staticmethod
    def _idx(ch):
        """字符 → 字体格号：ASCII 直查；字母统一大写；下划线当空格。"""
        if ch == '_':
            return 32
        return ord(ch.upper())

    def valid(self):
        return self.qimg is not None and self.gw > 0 and self.gh > 0

    def text_w(self, text):
        if not self.valid() or not text:
            return 0
        return sum(self._glyph_w.get(self._idx(ch), self.gw) for ch in text)

    def draw(self, p, x, y, text):
        if not self.valid() or not text:
            return
        cur = x
        for ch in text:
            idx = self._idx(ch)
            if idx < 0 or idx >= self.GRID * self.GRID:
                idx = 32
            w = self._glyph_w.get(idx, self.gw)
            sx = (idx % self.GRID) * self.gw
            sy = (idx // self.GRID) * self.gh
            p.drawImage(QRectF(cur, y, w, self.gh),
                        self.qimg, QRectF(sx, sy, w, self.gh))
            cur += w


class HudModel:
    """读取 / 写回 levels.txt 与 lifebar.txt 里的 HUD 行。"""

    def __init__(self):
        self.levels = None
        self.levels_path = ""
        self.lifebar_lines = []
        self.lifebar_path = ""

    def load(self, data_dir):
        self.levels_path = os.path.join(data_dir, "levels.txt") if data_dir else ""
        self.lifebar_path = os.path.join(data_dir, "lifebar.txt") if data_dir else ""
        self.levels = None
        if self.levels_path and os.path.isfile(self.levels_path):
            self.levels = bl.LevelsTxt(self.levels_path)
        self.lifebar_lines = []
        if self.lifebar_path and os.path.isfile(self.lifebar_path):
            with open(self.lifebar_path, "r", encoding="utf-8",
                      errors="replace") as fp:
                self.lifebar_lines = [bl.Line(x) for x in fp.read().splitlines()]

    def save(self):
        if self.levels is not None and self.levels_path:
            self.levels.save(self.levels_path)
        if self.lifebar_path:
            text = "\n".join(ln.raw for ln in self.lifebar_lines)
            if text and not text.endswith("\n"):
                text += "\n"
            if text or os.path.isfile(self.lifebar_path):
                with open(self.lifebar_path, "w", encoding="utf-8") as fp:
                    fp.write(text)

    def _preamble_idx(self):
        if self.levels is None:
            return 0
        idx = len(self.levels.lines)
        for i, ln in enumerate(self.levels.lines):
            if ln.cmd() in ("set", "branch", "scene", "next", "end", "z", "file"):
                idx = i
                break
        j = idx - 1
        while j >= 0 and self.levels.lines[j].is_blank():
            j -= 1
        return j + 1

    def get_levels(self, cmd):
        if self.levels is None:
            return None
        for ln in self.levels.lines:
            if ln.cmd() == cmd:
                return ln.args()
        return None

    def set_levels(self, cmd, args):
        if self.levels is None:
            return
        a = [str(x) for x in args]
        for ln in self.levels.lines:
            if ln.cmd() == cmd:
                bl.write_line(ln, cmd, a)
                self.levels._parse()
                return
        self.levels.lines.insert(self._preamble_idx(), bl.Line(bl.canon(cmd, a, " ")))
        self.levels._parse()

    def get_lifebar(self, cmd):
        for ln in self.lifebar_lines:
            if ln.cmd() == cmd:
                return ln.args()
        return None

    def set_lifebar(self, cmd, args):
        a = [str(x) for x in args]
        for ln in self.lifebar_lines:
            if ln.cmd() == cmd:
                bl.write_line(ln, cmd, a)
                return
        self.lifebar_lines.append(bl.Line(bl.canon(cmd, a, " ")))


class HudCanvas(QWidget):
    """假屏幕预览：按 video.txt 尺寸画 HUD；组件可拖动。"""

    def __init__(self, panel):
        super().__init__()
        self.panel = panel
        self.setMinimumSize(360, 260)
        self.setMouseTracking(True)
        self.bg_color = QColor(24, 26, 32)
        self._scale = 1.0
        self._ox = self._oy = 0.0
        self.zoom = 1.0              # 缩放 0.1 ~ 1.0（只缩放，不拖动画布）
        self._comp_rects = {}        # key -> (cmd, [idx0, idx1], QRectF)
        self._comp_ent = {}          # key -> (which, field) 实体重定义组件
        self._cmap = {}              # lifebar 颜色映射（paintEvent 里预取）
        self._drag = None            # (key, cmd, [idx0, idx1], dx, dy)
        self.sel_key = None          # 当前选中的组件 key（画选中框用）
        self._fonts = {}
        self._icons = {}

    # ---- 坐标 ----
    def _screen_size(self):
        dd = self.panel.data_dir()
        roots = [dd, os.path.dirname(dd), os.path.dirname(os.path.dirname(dd))]
        roots = [r for r in roots if r]
        return bl.read_video_txt(roots)[:2]

    def _screen_shift(self):
        """计时器/图标类 HUD 的 (hShift, vShift) 偏移（OpenBOR videomodes）。"""
        dd = self.panel.data_dir()
        roots = [dd, os.path.dirname(dd), os.path.dirname(os.path.dirname(dd))]
        roots = [r for r in roots if r]
        return bl.read_video_shift(roots)

    def _to_screen(self, pos):
        return QPointF((pos.x() - self._ox) / self._scale,
                       (pos.y() - self._oy) / self._scale)

    # ---- 字体 / 图标 ----
    def _font_path(self, idx):
        dd = self.panel.data_dir()
        if not dd:
            return ""
        base = "font.gif" if idx <= 0 else "font%d.gif" % (idx + 1)
        # OpenBOR 的字体在 data/sprites/ 下（不是 data 根目录）；
        # 先找 sprites，再退回 data 根目录（个别 mod 会把字体放根目录）。
        for d in (os.path.join(dd, "sprites"), dd):
            p = os.path.join(d, base)
            if os.path.isfile(p):
                return p
        return os.path.join(dd, "sprites", base)

    def _font(self, idx):
        key = (self.panel.data_dir(), idx)
        f = self._fonts.get(key)
        if f is None:
            f = GameFont(self._font_path(idx))
            self._fonts[key] = f
        return f

    def _icon(self, name):
        meta = self.panel._ent_meta.get(name) if name else None
        path = meta[1] if meta else ""
        if not path:
            return None
        p = bl.resolve_path(self.panel.root_dirs, path)
        if not p:
            return None
        img = self._icons.get(p)
        if img is None:
            try:
                img = iu.pil_to_qimage(iu.openbor_rgba(iu.load(p)))
            except Exception:
                img = None
            self._icons[p] = img
        return img

    def _display_name(self, name):
        meta = self.panel._ent_meta.get(name) if name else None
        return (meta[2] if meta and meta[2] else (name or ""))

    def _lb_color_map(self):
        """一次性取全部 lifebar 颜色（避免逐像素线性扫 lifebar_lines）。"""
        m = self.panel.model
        d = {}
        for _name, cmd, default in COLOR_CMDS:
            args = m.get_lifebar(cmd)
            rgb = _ints(args, 3, default[0]) if args is not None else default
            d[cmd] = QColor(rgb[0], rgb[1], rgb[2])
        return d

    def _fill_color(self, value, percent):
        """填充色（用 self._cmap，paintEvent 里预取好）。percent=True：value 是
        0~100 百分比（color25=0-20% … color300=81-100%）；否则 value 是血量值
        （≤25 color25 … ≤500 color500）。"""
        cmap = self._cmap
        if percent:
            if value <= 20:
                return cmap["color25"]
            if value <= 40:
                return cmap["color50"]
            if value <= 60:
                return cmap["color100"]
            if value <= 80:
                return cmap["color200"]
            return cmap["color300"]
        for th, cmd in ((25, "color25"), (50, "color50"), (100, "color100"),
                        (200, "color200"), (300, "color300"), (400, "color400"),
                        (500, "color500")):
            if value <= th:
                return cmap[cmd]
        return cmap["color500"]

    # ---- 绘制 ----
    def paintEvent(self, _e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(34, 38, 44))
        p.setRenderHint(QPainter.Antialiasing, True)
        dd = self.panel.data_dir()
        if not dd or self.panel.model.levels is None:
            p.setPen(QColor(150, 156, 164))
            p.drawText(self.rect(), Qt.AlignCenter,
                       "先在动画编辑页导入 data 目录，或在关卡编辑页载入 levels.txt")
            p.end()
            return
        self._comp_rects = {}
        self._comp_ent = {}
        self._cmap = self._lb_color_map()      # 一次取齐颜色，画条时复用
        sw, sh = self._screen_size()
        scale = min((self.width() - 16) / sw, (self.height() - 16) / sh)
        scale *= max(0.1, min(1.0, self.zoom))   # 缩放（0.1~1.0）
        self._scale = scale
        self._ox = (self.width() - sw * scale) / 2
        self._oy = (self.height() - sh * scale) / 2
        p.save()
        p.translate(self._ox, self._oy)
        p.scale(scale, scale)
        p.fillRect(QRectF(0, 0, sw, sh), self.bg_color)
        p.setPen(QPen(QColor(70, 76, 86), 1))
        p.drawRect(QRectF(0, 0, sw - 1, sh - 1))

        m = self.panel.model
        pn = self.panel.player_no()
        en = self.panel.enemy_no()
        hp = self.panel.player_health()
        he = self.panel.enemy_health()
        mpv = self.panel.player_mp()

        lb = _ints(m.get_levels("lbarsize") or [], 9, 0)
        lb_w = lb[0] if lb[0] else 100
        lb_h = lb[1] if lb[1] else 5
        lb_type = lb[3]
        mpb = _ints(m.get_levels("mpbarsize") or [], 9, 0)
        mp_w = mpb[0] if mpb[0] else 100
        mp_h = mpb[1] if mpb[1] else 5
        ol = _ints(m.get_levels("olbarsize") or [], 9, 0)
        ol_w = ol[0] if ol[0] else 100
        ol_h = ol[1] if ol[1] else 5

        white = self._cmap["whitebox"]
        black = self._cmap["blackbox"]
        magic = self._cmap["colormagic"]
        magic2 = self._cmap["colormagic2"]

        def record(key, cmd, idx, rect, ent=None):
            self._comp_rects[key] = (cmd, idx, QRectF(rect))
            if ent is not None:
                self._comp_ent[key] = ent

        def fill_rect(rect, color):
            p.setPen(Qt.NoPen)
            p.setBrush(QColor(color))
            p.drawRect(rect)

        def empty_rect(rect, noborder):
            if not noborder:
                fill_rect(rect.translated(1.0, 1.0), black)   # 阴影
            fill_rect(rect, QColor(30, 32, 36, 220))          # 空条底色
            if not noborder:
                p.setPen(QPen(QColor(white), 1))
                p.setBrush(Qt.NoBrush)
                p.drawRect(rect)

        def draw_bar(x, y, w, h, value, typ, ori, noborder, color_abs, color_pct):
            """画血条；返回外框。typ=0 绝对数值（1 血量=1 像素，超长在**原位置**
            回绕叠加：未满整条单色；满后底层颜色锁定、上层在原位置继续增长），
            typ=1 比例（value=0~100%）；ori=0 横排自左向右、1 竖排自下向上。"""
            if w <= 0 or h <= 0:
                return QRectF(x, y, w, h)
            if ori == 1:                        # 竖排：h 宽、w 高，自下向上
                total = QRectF(x, y, h, w)
                empty_rect(total, noborder)
                if typ == 0:
                    n, cap = int(value), int(w)
                    if n <= 0:
                        pass
                    elif n < cap:
                        fill_rect(QRectF(x, y + (w - n), h, n), color_abs(n))
                    else:
                        rem, wraps = n % cap, n // cap
                        if cap - rem > 0:       # 顶部：被锁定的底层
                            fill_rect(QRectF(x, y, h, cap - rem),
                                      color_abs(wraps * cap))
                        if rem > 0:             # 底部：继续增长的顶层
                            fill_rect(QRectF(x, y + (cap - rem), h, rem),
                                      color_abs(n))
                else:
                    fh = w * (value / 100.0)
                    fh = max(0.0, min(float(w), fh))
                    if fh > 0:
                        fill_rect(QRectF(x, y + (w - fh), h, fh), color_pct(value))
                return total
            total = QRectF(x, y, w, h)          # 横排：w 宽、h 高，自左向右
            empty_rect(total, noborder)
            if typ == 0:
                n, cap = int(value), int(w)
                if n <= 0:
                    pass
                elif n < cap:
                    fill_rect(QRectF(x, y, n, h), color_abs(n))
                else:
                    rem, wraps = n % cap, n // cap
                    if cap - rem > 0:           # 右侧：被锁定的底层
                        fill_rect(QRectF(x + rem, y, cap - rem, h),
                                  color_abs(wraps * cap))
                    if rem > 0:                 # 左侧：继续增长的顶层
                        fill_rect(QRectF(x, y, rem, h), color_abs(n))
            else:
                fw = w * (value / 100.0)
                fw = max(0.0, min(float(w), fw))
                if fw > 0:
                    fill_rect(QRectF(x, y, fw, h), color_pct(value))
            return total

        def icon_box(x, y, img, fallback_text, fallback_color, cmd, key):
            if img is not None:
                w, h = img.width(), img.height()
                p.drawImage(QRectF(x, y, w, h), img)
                record(key, cmd, (0, 1), QRectF(x, y, w, h))
            else:
                fill_rect(QRectF(x, y, 16, 16),
                          QColor(fallback_color[0], fallback_color[1],
                                 fallback_color[2]))
                p.setPen(QPen(QColor(white), 1))
                p.setBrush(Qt.NoBrush)
                p.drawRect(QRectF(x, y, 16, 16))
                p.setPen(QColor(0, 0, 0))
                p.drawText(QRectF(x, y, 16, 16), Qt.AlignCenter, fallback_text)
                record(key, cmd, (0, 1), QRectF(x, y, 16, 16))

        def ov_box(rect):
            """品红虚线框：标记实体 txt 里重定义了血条/头像/名字。"""
            pen = QPen(QColor(255, 0, 255), 1.5)
            pen.setStyle(Qt.DashLine)
            p.setPen(pen)
            p.setBrush(Qt.NoBrush)
            p.drawRect(QRectF(rect).adjusted(-2, -2, 2, 2))

        # ---- 玩家 HUD ----
        life = _ints(m.get_levels("p%dlife" % pn) or [], 2)
        ic = _ints(m.get_levels("p%dicon" % pn) or [], 2)
        mp = _ints(m.get_levels("p%dmp" % pn) or [], 2)
        lifex = _ints(m.get_levels("p%dlifex" % pn) or [], 3)
        lifen = _ints(m.get_levels("p%dlifen" % pn) or [], 3)
        score = _ints(m.get_levels("p%dscore" % pn) or [], 7)

        p_ent = self.panel._player_ent_name
        p_ov = self.panel._ent_overrides.get("player", {})
        # 血条：实体 txt 里有 lifebarstatus 就用它（boss 血条），否则用默认 p{#}life
        if "lifebarstatus" in p_ov:
            ls = _ints(p_ov["lifebarstatus"], 9, 0)
            lw = ls[0] if ls[0] else 100
            lh = ls[1] if ls[1] else 5
            lp = _ints(p_ov["lifeposition"], 2, 0) if p_ov.get("lifeposition") else life
            life_rect = draw_bar(lp[0], lp[1], lw, lh, hp, ls[3], ls[4], ls[2],
                                 lambda v: self._fill_color(v, False),
                                 lambda pct: self._fill_color(pct, True))
            ov_box(life_rect)
            record("p_life", "p%dlife" % pn, (0, 1), life_rect,
                   ent=("player", "lifeposition"))
        else:
            life_rect = draw_bar(life[0], life[1], lb_w, lb_h, hp,
                                 lb_type, lb[4], lb[2],
                                 lambda v: self._fill_color(v, False),
                                 lambda pct: self._fill_color(pct, True))
            record("p_life", "p%dlife" % pn, (0, 1), life_rect)

        # 头像：有 iconposition 就画在重定义位置（品红框），否则默认 p{#}icon
        if "iconposition" in p_ov:
            ip = _ints(p_ov["iconposition"], 2, 0)
            icon_box(ip[0], ip[1], self._icon(p_ent), "P%d" % pn, (90, 170, 255),
                     "p%dicon" % pn, "p_icon")
            ov_box(QRectF(ip[0], ip[1], 16, 16))
            self._comp_ent["p_icon"] = ("player", "iconposition")
        else:
            icon_box(ic[0], ic[1], self._icon(p_ent), "P%d" % pn, (90, 170, 255),
                     "p%dicon" % pn, "p_icon")

        mp_type = mpb[3]
        mp_rect = draw_bar(mp[0], mp[1], mp_w, mp_h, mpv,
                           mp_type, mpb[4], mpb[2],
                           lambda v: magic2 if v > mp_w else magic,
                           lambda pct: magic)
        record("p_mp", "p%dmp" % pn, (0, 1), mp_rect)

        f_lifex = self._font(lifex[2] if len(lifex) > 2 else 0)
        f_lifen = self._font(lifen[2] if len(lifen) > 2 else 0)
        f_score = self._font(score[6] if len(score) > 6 else 0)
        p.setPen(QColor(230, 230, 230))

        def draw_text(font, x, y, text, key=None, cmd=None, idx=None):
            if font.valid():
                font.draw(p, x, y, text)
                if key:
                    record(key, cmd, idx, QRectF(x, y, font.text_w(text), font.gh))
            else:
                p.drawText(QRectF(x, y, 120, 14),
                           Qt.AlignLeft | Qt.AlignVCenter, text)
                if key:
                    record(key, cmd, idx, QRectF(x, y, 120, 14))

        draw_text(f_lifex, lifex[0], lifex[1], "x",
                  "p_lifex", "p%dlifex" % pn, (0, 1))
        draw_text(f_lifen, lifen[0], lifen[1], "3",
                  "p_lifen", "p%dlifen" % pn, (0, 1))
        name_txt = self._display_name(p_ent) or ("PLAYER%d" % pn)
        # 名字：有 nameposition 就画在重定义位置（品红框），否则默认 p{#}score
        if "nameposition" in p_ov:
            np_ = _ints(p_ov["nameposition"], 2, 0)
            draw_text(f_score, np_[0], np_[1], name_txt,
                      "p_name", "p%dscore" % pn, (0, 1))
            ov_box(QRectF(np_[0], np_[1], f_score.text_w(name_txt), f_score.gh))
            self._comp_ent["p_name"] = ("player", "nameposition")
        elif score[0] or score[1]:
            draw_text(f_score, score[0], score[1], name_txt,
                      "p_name", "p%dscore" % pn, (0, 1))
        if score[2] or score[3]:
            draw_text(f_score, score[2], score[3], "-")
        if score[4] or score[5]:
            draw_text(f_score, score[4], score[5], "000000",
                      "p_score", "p%dscore" % pn, (4, 5))

        # ---- 敌方 HUD ----
        el = _ints(m.get_levels("e%dlife" % en) or [], 2)
        ei = _ints(m.get_levels("e%dicon" % en) or [], 2)
        ename = _ints(m.get_levels("e%dname" % en) or [], 3)
        e_ent = self.panel._enemy_ent_name
        e_ov = self.panel._ent_overrides.get("enemy", {})
        if "lifebarstatus" in e_ov:
            ls = _ints(e_ov["lifebarstatus"], 9, 0)
            lw = ls[0] if ls[0] else 100
            lh = ls[1] if ls[1] else 5
            lp = _ints(e_ov["lifeposition"], 2, 0) if e_ov.get("lifeposition") else el
            e_rect = draw_bar(lp[0], lp[1], lw, lh, he, ls[3], ls[4], ls[2],
                              lambda v: self._fill_color(v, False),
                              lambda pct: self._fill_color(pct, True))
            ov_box(e_rect)
            record("e_life", "e%dlife" % en, (0, 1), e_rect,
                   ent=("enemy", "lifeposition"))
        else:
            e_rect = draw_bar(el[0], el[1], ol_w, ol_h, he,
                              ol[3], ol[4], ol[2],
                              lambda v: self._fill_color(v, False),
                              lambda pct: self._fill_color(pct, True))
            record("e_life", "e%dlife" % en, (0, 1), e_rect)
        if "iconposition" in e_ov:
            ip = _ints(e_ov["iconposition"], 2, 0)
            icon_box(ip[0], ip[1], self._icon(e_ent), "E%d" % en, (255, 120, 90),
                     "e%dicon" % en, "e_icon")
            ov_box(QRectF(ip[0], ip[1], 16, 16))
            self._comp_ent["e_icon"] = ("enemy", "iconposition")
        else:
            icon_box(ei[0], ei[1], self._icon(e_ent), "E%d" % en, (255, 120, 90),
                     "e%dicon" % en, "e_icon")
        f_ename = self._font(ename[2] if len(ename) > 2 else 0)
        e_name_txt = self._display_name(e_ent) or "ENEMY"
        if "nameposition" in e_ov:
            np_ = _ints(e_ov["nameposition"], 2, 0)
            draw_text(f_ename, np_[0], np_[1], e_name_txt,
                      "e_name", "e%dname" % en, (0, 1))
            ov_box(QRectF(np_[0], np_[1], f_ename.text_w(e_name_txt), f_ename.gh))
            self._comp_ent["e_name"] = ("enemy", "nameposition")
        else:
            draw_text(f_ename, ename[0], ename[1], e_name_txt,
                      "e_name", "e%dname" % en, (0, 1))

        # ---- 计时器（timeloc）----
        tl_raw = m.get_levels("timeloc")
        tl = _ints(tl_raw, 6, 0) if tl_raw is not None else list(TIMELOC_DEFAULT)
        hshift, _vshift = self._screen_shift()
        tx, ty, tw, th = tl[0] + hshift, tl[1], tl[2], tl[3]
        noborder = bool(tl[4])
        font_idx = tl[5] if tl[5] >= 0 else 3   # 第 6 参数：字体（缺省/负→3）
        f_timer = self._font(font_idx)
        text = "99"
        text_w = f_timer.text_w(text) if f_timer.valid() else 24
        text_h = f_timer.gh if f_timer.valid() else 17
        # 边框在 (x, y)；文本在边框左上角 +2（引擎 font_printf 也是 +2，不居中）
        if not noborder and tw > 0 and th > 0:
            p.setPen(QPen(QColor(white), 1))
            p.setBrush(Qt.NoBrush)
            p.drawRect(QRectF(tx, ty, tw, th))
        if f_timer.valid():
            f_timer.draw(p, tx + 2, ty + 2, text)
        else:
            p.setPen(QColor(230, 230, 230))
            p.drawText(QRectF(tx, ty, tw, th), Qt.AlignCenter, text)
        record("timer", "timeloc", (0, 1),
               QRectF(tx, ty, max(text_w, tw), max(text_h, th)))

        p.restore()

        # 选中框（画在 widget 坐标，恒定 2px，方便看边界）
        if self.sel_key in self._comp_rects:
            _c, _i, srect = self._comp_rects[self.sel_key]
            wr = QRectF(self._ox + srect.x() * scale,
                        self._oy + srect.y() * scale,
                        srect.width() * scale, srect.height() * scale)
            p.setPen(QPen(QColor(255, 170, 0), 2))
            p.setBrush(Qt.NoBrush)
            p.drawRect(wr.adjusted(-2, -2, 2, 2))
        p.end()

    # ---- 拖动 ----
    def _hit(self, pos):
        spos = self._to_screen(pos)
        locks = self.panel._locks
        for key, (cmd, idx, rect) in self._comp_rects.items():
            if locks.get(key):
                continue            # 锁住的组件不可被选中（也不挡下层组件）
            if rect.contains(spos):
                return key, cmd, idx, rect
        return None

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            return
        hit = self._hit(e.pos())
        if hit is None:
            self._drag = None
            self.sel_key = None
            self.update()
            return
        key, cmd, idx, rect = hit
        spos = self._to_screen(e.pos())
        self._drag = (key, cmd, idx, spos.x() - rect.x(), spos.y() - rect.y())
        self.sel_key = key
        self.panel._snapshot()          # 一次拖动只记一步撤销
        self.setCursor(Qt.ClosedHandCursor)
        self.update()

    def mouseMoveEvent(self, e):
        if self._drag is None:
            # 悬停提示：可拖动的组件变手型
            over = self._hit(e.pos()) is not None
            self.setCursor(Qt.OpenHandCursor if over else Qt.ArrowCursor)
            return
        key, cmd, idx, dx, dy = self._drag
        spos = self._to_screen(e.pos())
        ent = self._comp_ent.get(key)
        if ent is not None:
            self.panel.apply_ent_drag(ent[0], ent[1],
                                      int(spos.x() - dx), int(spos.y() - dy))
        else:
            self.panel.apply_drag(cmd, idx, int(spos.x() - dx), int(spos.y() - dy))

    def mouseReleaseEvent(self, e):
        self._drag = None
        self.setCursor(Qt.ArrowCursor)

    def wheelEvent(self, e):
        """Ctrl + 滚轮缩放画布（10% ~ 100%）；只缩放，不拖动画布。"""
        if e.modifiers() & Qt.ControlModifier:
            step = 0.05
            if e.angleDelta().y() > 0:
                self.zoom = min(1.0, self.zoom + step)
            else:
                self.zoom = max(0.1, self.zoom - step)
            self.update()
            e.accept()
        else:
            super().wheelEvent(e)


class HudPanel(QWidget):
    """界面设置标签页。"""

    def __init__(self, main=None):
        super().__init__()
        self.main = main
        self.bor = None
        self.model = HudModel()
        self._undo = []
        self._redo = []
        self._saved_snap = None
        self._loading = False
        self._spin_rows = {}
        self._color_btns = {}
        self._ent_meta = {}            # 实体名 -> (type, icon_path, display_name)
        self._ent_paths = {}           # 实体名 -> txt 绝对路径
        self._ent_overrides = {"player": {}, "enemy": {}}
        self._ent_pending = {}         # path -> {field: args} 待写回实体 txt 的重定义改动
        self._locks = {}               # 组件 key -> 是否锁定
        self._lock_btns = {}           # 组件 key -> lock 按钮
        self._lock_spins = {}          # 组件 key -> 对应左侧输入框（锁定后禁用）
        self._player_ent_name = ""
        self._enemy_ent_name = ""
        self.setObjectName("borRoot")
        self.setStyleSheet(QSS)
        self._build()

    # ---------------- 对外数据 ----------------
    def data_dir(self):
        if self.bor is not None and getattr(self.bor, "data_dir", ""):
            return self.bor.data_dir
        lp = getattr(self.main, "level_panel", None)
        if lp is not None and getattr(lp, "levels_path", ""):
            return os.path.dirname(lp.levels_path)
        return ""

    @property
    def root_dirs(self):
        out = []
        dd = self.data_dir()
        if dd:
            out += [dd, os.path.dirname(dd), os.path.dirname(os.path.dirname(dd))]
        if self.bor is not None and getattr(self.bor, "root_dirs", None):
            out += list(self.bor.root_dirs)
        seen, res = set(), []
        for d in out:
            if d and os.path.isabs(d):
                k = os.path.normcase(os.path.abspath(d))
                if k not in seen:
                    seen.add(k)
                    res.append(d)
        return res

    def player_no(self):
        return self.cmb_player.currentIndex() + 1

    def enemy_no(self):
        return self.cmb_enemy.currentIndex() + 1

    def player_health(self):
        return self.sld_health_p.value()

    def enemy_health(self):
        return self.sld_health_e.value()

    def player_mp(self):
        return self.sld_mp.value()

    def status_tip(self, msg):
        m = getattr(self.main, "statusBar", None)
        if callable(m):
            m().showMessage(msg, 4000)

    # ---------------- 自动同步 ----------------
    def auto_sync(self):
        dd = self.data_dir()
        if not dd:
            return
        cur = self.model.levels_path and os.path.dirname(self.model.levels_path)
        if not cur or os.path.abspath(cur) != os.path.abspath(dd):
            self.load_data(dd)

    def load_data(self, dd):
        self._loading = True
        try:
            self.model.load(dd)
            self._ent_meta = {}
            self._ent_paths = {}
        finally:
            self._loading = False
        self._undo = []
        self._redo = []
        self._saved_snap = self._cur_snap()
        # 先快速刷新页面（血条尺寸/颜色/计时器等），实体列表放到后台分块加载，
        # 避免第一次进 HUD 页时长时间卡顿打断操作节奏。
        self._refresh_all()
        self._start_entity_scan()

    def _start_entity_scan(self):
        """锁控件 + 进度条，分块读实体 Header（不卡 UI）。"""
        ents = list(getattr(self.bor, "entities", []) or [])
        self._ent_scan_ents = ents
        self._ent_scan_i = 0
        self._ent_scan_player = []
        self._ent_scan_enemy = []
        self._set_loading_ui(True, len(ents))
        if ents:
            QTimer.singleShot(0, self._entity_scan_chunk)
        else:
            self._finish_entity_scan()

    def _entity_scan_chunk(self):
        chunk = 40
        n = len(self._ent_scan_ents)
        while self._ent_scan_i < n and chunk > 0:
            name, path, _issues = self._ent_scan_ents[self._ent_scan_i]
            self._ent_scan_i += 1
            chunk -= 1
            typ, icon, dname = self._ent_header(path)
            self._ent_meta[name] = (typ, icon, dname)
            self._ent_paths[name] = path
            if typ == "player":
                self._ent_scan_player.append(name)
            elif typ in ("enemy", "obstacle", "item"):
                self._ent_scan_enemy.append(name)
        self.progress.setValue(self._ent_scan_i)
        if self._ent_scan_i < n:
            QTimer.singleShot(0, self._entity_scan_chunk)
        else:
            self._finish_entity_scan()

    def _finish_entity_scan(self):
        self._repopulate(self.cmb_player_ent, self._ent_scan_player,
                         self._player_ent_name)
        self._repopulate(self.cmb_enemy_ent, self._ent_scan_enemy,
                         self._enemy_ent_name)
        self._player_ent_name = self.cmb_player_ent.currentText() or ""
        self._enemy_ent_name = self.cmb_enemy_ent.currentText() or ""
        self._load_ent_overrides(self._player_ent_name, "player")
        self._load_ent_overrides(self._enemy_ent_name, "enemy")
        self._refresh_player_elems()
        self._refresh_enemy_elems()
        self._set_loading_ui(False)
        self.canvas.update()

    def _set_loading_ui(self, loading, total=0):
        if loading:
            self.form.setEnabled(False)
            self.progress.setRange(0, max(1, total))
            self.progress.setValue(0)
            self.progress.setVisible(True)
        else:
            self.form.setEnabled(True)
            self.progress.setVisible(False)

    # ---------------- 撤销 / 重做 ----------------
    @staticmethod
    def _deep_ent(d):
        """深拷贝一层：list/tuple 复制成 list，其它（如 nolife 的 int）原样。"""
        out = {}
        for f, v in (d or {}).items():
            out[f] = list(v) if isinstance(v, (list, tuple)) else v
        return out

    def _ent_snap(self):
        """实体重定义（内存 + 待写回）的可序列化快照。"""
        ov = {k: self._deep_ent(d) for k, d in self._ent_overrides.items()}
        pending = {p: self._deep_ent(d) for p, d in self._ent_pending.items()}
        return (ov, pending)

    def _cur_snap(self):
        return (self.model.levels.to_text() if self.model.levels is not None
                else "",
                "\n".join(ln.raw for ln in self.model.lifebar_lines),
                self._ent_snap())

    def _snapshot(self):
        if self.model.levels is None and not self.model.lifebar_lines \
                and not self._ent_pending:
            return
        cur = self._cur_snap()
        if self._undo and self._undo[-1] == cur:
            return
        self._undo.append(cur)
        if len(self._undo) > 100:
            self._undo.pop(0)
        self._redo.clear()

    def undo(self):
        if not self._undo:
            self.status_tip("没有可撤销的操作")
            return
        self._redo.append(self._cur_snap())
        self._restore(self._undo.pop())
        self.status_tip("已撤销（Ctrl+Shift+Z 重做）")

    def redo(self):
        if not self._redo:
            self.status_tip("没有可重做的操作")
            return
        self._undo.append(self._cur_snap())
        self._restore(self._redo.pop())
        self.status_tip("已重做")

    def _restore(self, snap):
        lt, lb, ent = snap
        self._loading = True
        try:
            if self.model.levels is not None and lt:
                self.model.levels.load_text(lt, self.model.levels.path)
            self.model.lifebar_lines = [bl.Line(x) for x in lb.splitlines()] \
                if lb else []
            ov, pending = ent
            self._ent_overrides = {k: self._deep_ent(d) for k, d in ov.items()}
            self._ent_pending = {p: self._deep_ent(d) for p, d in pending.items()}
        finally:
            self._loading = False
        self._refresh_all()
        self._refresh_dirty()
        self.canvas.update()

    # ---------------- 写回 ----------------
    def _apply(self, cmd, args, snap=True):
        """把一组参数写进内存模型（不落盘），标脏。"""
        if self._loading or not self.data_dir():
            return
        if snap:
            self._snapshot()
        if cmd in _LIFEBAR_CMDS:
            self.model.set_lifebar(cmd, args)
        else:
            self.model.set_levels(cmd, args)
        self._refresh_dirty()

    def apply_drag(self, cmd, idx, x, y):
        """画布拖动：更新模型 + 同步左侧数值（不重复压撤销栈）。"""
        if cmd == "timeloc":
            # timeloc 可能没写进 levels.txt（用默认值显示）：拖动时保留
            # 默认的宽/高/边框/字体，避免只写 x/y 导致计时器消失。
            base = self.model.get_levels(cmd)
            args = list(base) if base is not None else list(TIMELOC_DEFAULT)
            # 画布里计时器画在 hShift + x，写回模型要扣掉这个偏移
            hshift, _ = self.canvas._screen_shift()
            x = int(x) - hshift
        else:
            args = list(self.model.get_levels(cmd) or [])
        n = max(idx[0], idx[1]) + 1
        while len(args) < n:
            args.append("0")
        args[idx[0]] = str(int(x))
        args[idx[1]] = str(int(y))
        self._apply(cmd, args, snap=False)
        self._refresh_all()
        self.canvas.update()

    def apply_ent_drag(self, which, field, x, y):
        """拖动实体 txt 里重定义的 HUD 组件：改内存里的重定义字段，
        并在保存时写回实体 txt（不是 levels.txt）。同时同步左侧控件示数。"""
        ov = self._ent_overrides.setdefault(which, {})
        ov[field] = [str(int(x)), str(int(y))]
        name = self._player_ent_name if which == "player" else self._enemy_ent_name
        path = self._ent_paths.get(name)
        if path:
            self._ent_pending.setdefault(path, {})[field] = [str(int(x)), str(int(y))]
        # 同步左侧控件示数
        if which == "player":
            self._refresh_player_elems()
        else:
            self._refresh_enemy_elems()
        self._refresh_dirty()
        self.canvas.update()

    def _apply_color(self, cmd):
        old = self.model.get_lifebar(cmd)
        default = [d for _, cname, d in COLOR_CMDS if cname == cmd][0]
        rgb = _ints(old, 3, 0) if old is not None else default
        col = QColorDialog.getColor(QColor(rgb[0], rgb[1], rgb[2]), self,
                                    cmd + " 颜色")
        if not col.isValid():
            return
        self._apply(cmd, [col.red(), col.green(), col.blue()])
        self._refresh_color_btn(cmd)
        self.canvas.update()

    # ---------------- UI ----------------
    def _build(self):
        v = QVBoxLayout(self)
        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.btn_reload = make_btn("刷新", "重新读当前 data 目录下的 levels.txt / lifebar.txt",
                                   self._on_reload)
        self.btn_save = make_btn("保存", "把界面设置写回 levels.txt / lifebar.txt",
                                 self._on_save)
        bar.addWidget(self.btn_reload)
        bar.addWidget(self.btn_save)
        bar.addSpacing(10)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.progress.setFixedWidth(120)
        self.progress.setFixedHeight(14)
        self.progress.setTextVisible(True)
        self.progress.setStyleSheet(
            "QProgressBar::chunk { background-color: #4caf50; }")
        bar.addWidget(self.progress)
        bar.addSpacing(10)
        # 画布预览设置（和刷新/保存同一行）
        bar.addWidget(self._slider("玩家血量", "sld_health_p"))
        bar.addWidget(self._slider("敌方血量", "sld_health_e"))
        bar.addWidget(self._slider("MP", "sld_mp"))
        bar.addWidget(QLabel("背景"))
        self.btn_bg = QPushButton("改背景色")
        self.btn_bg.clicked.connect(self._on_bg_color)
        bar.addWidget(self.btn_bg)
        # 未保存标记：levels/lifebar 与实体重定义分别记录、分别显示，互不覆盖
        self.lbl_dirty = QLabel("")
        self.lbl_dirty.setFixedWidth(72)
        self.lbl_dirty.setAlignment(Qt.AlignCenter)
        self.lbl_dirty.setProperty("role", "warnText")
        bar.addWidget(self.lbl_dirty)
        self.lbl_dirty_ent = QLabel("")
        self.lbl_dirty_ent.setFixedWidth(104)
        self.lbl_dirty_ent.setAlignment(Qt.AlignCenter)
        bar.addWidget(self.lbl_dirty_ent)
        bar.addStretch(1)
        v.addLayout(bar)

        split = QSplitter(Qt.Horizontal)
        v.addWidget(split, 1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        form = QWidget()
        f = QVBoxLayout(form)
        f.setContentsMargins(6, 6, 6, 6)
        f.addWidget(self._build_entities())
        f.addWidget(self._build_sizes())
        f.addWidget(self._build_colors())
        f.addWidget(self._build_timer())
        f.addWidget(self._build_player())
        f.addWidget(self._build_enemy())
        f.addStretch(1)
        scroll.setWidget(form)
        split.addWidget(scroll)

        self.canvas = HudCanvas(self)
        split.addWidget(self.canvas)
        split.setSizes([520, 660])
        self.form = form

    def _build_entities(self):
        g = QGroupBox("预览实体（models.txt）")
        h = QHBoxLayout(g)
        h.addWidget(QLabel("玩家"))
        self.cmb_player_ent = QComboBox()
        self.cmb_player_ent.setMinimumWidth(140)
        self.cmb_player_ent.currentIndexChanged.connect(self._on_player_ent_sel)
        h.addWidget(self.cmb_player_ent, 1)
        h.addWidget(QLabel("敌方"))
        self.cmb_enemy_ent = QComboBox()
        self.cmb_enemy_ent.setMinimumWidth(140)
        self.cmb_enemy_ent.currentIndexChanged.connect(self._on_enemy_ent_sel)
        h.addWidget(self.cmb_enemy_ent, 1)
        return g

    def _slider(self, label, attr, mx=500, default=100):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(2)
        h.addWidget(QLabel(label))
        sl = QSlider(Qt.Horizontal)
        sl.setRange(0, mx)
        sl.setValue(default)
        sl.setFixedWidth(90)
        val = QLabel(str(default))
        val.setFixedWidth(32)
        val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        sl.valueChanged.connect(lambda v, l=val: l.setText(str(v)))
        sl.valueChanged.connect(lambda v: self.canvas.update())
        h.addWidget(sl)
        h.addWidget(val)
        setattr(self, attr, sl)
        return w

    def _mk_spins(self, tmpl, n, font=False):
        spins = []
        for _ in range(n):
            sp = QSpinBox()
            sp.setRange(-9999, 99999)
            sp.setFixedWidth(_SPIN_W)
            sp.valueChanged.connect(lambda v, t=tmpl: self._elem_changed(t))
            spins.append(sp)
        if font:
            spf = QSpinBox()
            spf.setRange(0, 9)
            spf.setFixedWidth(_SPIN_W_SMALL)
            spf.valueChanged.connect(lambda v, t=tmpl: self._elem_changed(t))
            spins.append(spf)
        return spins

    def _lock_btn(self, cid, spins=None):
        """可拖动组件的 lock/unlock 图标按钮。spins 关联后锁定即禁用。"""
        btn = QPushButton()
        btn.setCheckable(True)
        btn.setChecked(False)
        btn.setFixedSize(22, 22)
        btn.setIconSize(QSize(15, 15))
        btn.setToolTip("锁定/解锁：锁住后画布上该组件不可被选中，左侧数值也不能改")
        btn.setCursor(Qt.PointingHandCursor)
        btn.setIcon(QIcon(_ICO_LOCK))
        btn.toggled.connect(lambda v, k=cid: self._toggle_lock(k, v))
        self._lock_btns[cid] = btn
        if spins is not None:
            self._lock_spins[cid] = list(spins)
        return btn

    def _toggle_lock(self, cid, locked):
        self._locks[cid] = locked
        btn = self._lock_btns.get(cid)
        if btn is not None:
            btn.setIcon(QIcon(_ICO_UNLOCK if locked else _ICO_LOCK))
        for sp in self._lock_spins.get(cid, []):
            sp.setEnabled(not locked)
        canvas = getattr(self, "canvas", None)
        if canvas is not None:
            if canvas.sel_key == cid:
                canvas.sel_key = None
            canvas.update()

    def _on_bg_color(self):
        col = QColorDialog.getColor(self.canvas.bg_color, self, "画布背景色")
        if col.isValid():
            self.canvas.bg_color = col
            self.canvas.update()

    def _build_sizes(self):
        g = QGroupBox("血条尺寸（levels.txt）")
        v = QVBoxLayout(g)
        v.setSpacing(4)
        for name, cmd in BAR_SIZE_CMDS:
            row = QHBoxLayout()
            row.setSpacing(4)
            lab = QLabel(name)
            lab.setFixedWidth(48)
            row.addWidget(lab)
            row.addWidget(QLabel("宽"))
            sp_w = QSpinBox(); sp_w.setRange(0, 99999); sp_w.setFixedWidth(56)
            row.addWidget(sp_w)
            row.addWidget(QLabel("高"))
            sp_h = QSpinBox(); sp_h.setRange(0, 999); sp_h.setFixedWidth(44)
            row.addWidget(sp_h)
            chk_nb = QCheckBox("无边框")
            chk_type = QCheckBox("百分比")
            chk_ori = QCheckBox("竖排")
            for w in (sp_w, sp_h):
                w.valueChanged.connect(lambda v, c=cmd: self._bar_changed(c))
            for c in (chk_nb, chk_type, chk_ori):
                c.toggled.connect(lambda v, c=cmd: self._bar_changed(c))
            row.addWidget(chk_nb)
            row.addWidget(chk_type)
            row.addWidget(chk_ori)
            row.addStretch(1)
            v.addLayout(row)
            self._spin_rows[cmd] = (cmd, [sp_w, sp_h, chk_nb, chk_type, chk_ori])
        return g

    def _build_colors(self):
        g = QGroupBox("血条颜色（lifebar.txt）")
        grid = QGridLayout(g)
        grid.setHorizontalSpacing(6)
        for i, (name, cmd, default) in enumerate(COLOR_CMDS):
            row, col = divmod(i, 4)
            cell = QWidget()
            h = QHBoxLayout(cell)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(2)
            lab = QLabel(name)
            btn = QPushButton("")
            btn.setFixedSize(20, 20)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setToolTip("点击选择 " + cmd + " 颜色")
            btn.clicked.connect(lambda _=False, c=cmd: self._apply_color(c))
            h.addWidget(lab)
            h.addWidget(btn)
            h.addStretch(1)
            grid.addWidget(cell, row, col)
            self._color_btns[cmd] = btn
        return g

    def _build_timer(self):
        g = QGroupBox("计时器（timeloc）")
        h = QHBoxLayout(g)
        h.setSpacing(3)
        h.addWidget(QLabel("位置"))
        self._timer_spins = []
        for _ in range(2):
            sp = QSpinBox()
            sp.setRange(-9999, 99999)
            sp.setFixedWidth(_SPIN_W)
            sp.valueChanged.connect(lambda v: self._timer_changed())
            self._timer_spins.append(sp)
            h.addWidget(sp)
        h.addWidget(QLabel("宽"))
        self._timer_w = QSpinBox(); self._timer_w.setRange(0, 99999)
        self._timer_w.setFixedWidth(_SPIN_W_SMALL)
        h.addWidget(self._timer_w)
        h.addWidget(QLabel("高"))
        self._timer_h = QSpinBox(); self._timer_h.setRange(0, 99999)
        self._timer_h.setFixedWidth(_SPIN_W_SMALL)
        h.addWidget(self._timer_h)
        h.addWidget(QLabel("无边框"))
        self._timer_nb = QCheckBox()
        h.addWidget(self._timer_nb)
        h.addWidget(QLabel("字体"))
        self._timer_font = QSpinBox()
        self._timer_font.setRange(0, 7)
        self._timer_font.setFixedWidth(_SPIN_W_SMALL)
        self._timer_font.setToolTip("计时器字体（0=font.gif … 7=font8.gif；缺省 3）")
        h.addWidget(self._timer_font)
        for w in (self._timer_w, self._timer_h):
            w.valueChanged.connect(lambda v: self._timer_changed())
        self._timer_nb.toggled.connect(lambda v: self._timer_changed())
        self._timer_font.valueChanged.connect(lambda v: self._timer_changed())
        h.addWidget(self._lock_btn("timer",
                                   self._timer_spins + [self._timer_w, self._timer_h,
                                                        self._timer_nb, self._timer_font]))
        h.addStretch(1)
        return g

    def _timer_changed(self):
        if self._loading:
            return
        args = [str(s.value()) for s in self._timer_spins] + \
               [str(self._timer_w.value()), str(self._timer_h.value()),
                "1" if self._timer_nb.isChecked() else "0",
                str(self._timer_font.value())]
        self._apply("timeloc", args)
        self.canvas.update()

    def _refresh_timer(self):
        args = self.model.get_levels("timeloc")
        vals = _ints(args, 6, 0) if args is not None else list(TIMELOC_DEFAULT)
        self._set_spins(self._timer_spins, vals[:2])
        self._set_spins([self._timer_w, self._timer_h], vals[2:4])
        self._timer_nb.blockSignals(True)
        self._timer_nb.setChecked(bool(vals[4]))
        self._timer_nb.blockSignals(False)
        self._timer_font.blockSignals(True)
        self._timer_font.setValue(vals[5] if vals[5] >= 0 else 3)
        self._timer_font.blockSignals(False)

    def _build_player(self):
        g = QGroupBox("玩家 HUD 位置（levels.txt）")
        v = QVBoxLayout(g)
        v.setSpacing(3)
        h = QHBoxLayout()
        h.addWidget(QLabel("玩家："))
        self.cmb_player = QComboBox()
        for n in (1, 2, 3, 4):
            self.cmb_player.addItem("玩家 %d" % n)
        self.cmb_player.currentIndexChanged.connect(self._on_player_sel)
        h.addWidget(self.cmb_player)
        h.addStretch(1)
        v.addLayout(h)

        def pos_row(label, tmpl, cid, has_font=False):
            row = QHBoxLayout()
            row.setSpacing(3)
            lab = QLabel(label)
            lab.setFixedWidth(30)
            row.addWidget(lab)
            spins = self._mk_spins(tmpl, 2, has_font)
            row.addWidget(QLabel("X")); row.addWidget(spins[0])
            row.addWidget(QLabel("Y")); row.addWidget(spins[1])
            if has_font:
                row.addWidget(QLabel("字体")); row.addWidget(spins[2])
            row.addWidget(self._lock_btn(cid, spins))
            row.addStretch(1)
            self._spin_rows[tmpl] = (tmpl, spins)
            return row

        v.addLayout(pos_row("血条", "p{n}life", "p_life"))
        v.addLayout(pos_row("头像", "p{n}icon", "p_icon"))
        v.addLayout(pos_row("MP", "p{n}mp", "p_mp"))

        # × 和 命数 合并成一行
        row = QHBoxLayout()
        row.setSpacing(3)
        row.addWidget(QLabel("×"))
        lifex_spins = self._mk_spins("p{n}lifex", 2, True)
        row.addWidget(QLabel("X")); row.addWidget(lifex_spins[0])
        row.addWidget(QLabel("Y")); row.addWidget(lifex_spins[1])
        row.addWidget(QLabel("字体")); row.addWidget(lifex_spins[2])
        row.addWidget(self._lock_btn("p_lifex", lifex_spins))
        row.addSpacing(10)
        row.addWidget(QLabel("命数"))
        lifen_spins = self._mk_spins("p{n}lifen", 2, True)
        row.addWidget(QLabel("X")); row.addWidget(lifen_spins[0])
        row.addWidget(QLabel("Y")); row.addWidget(lifen_spins[1])
        row.addWidget(QLabel("字体")); row.addWidget(lifen_spins[2])
        row.addWidget(self._lock_btn("p_lifen", lifen_spins))
        row.addStretch(1)
        v.addLayout(row)
        self._spin_rows["p{n}lifex"] = ("p{n}lifex", lifex_spins)
        self._spin_rows["p{n}lifen"] = ("p{n}lifen", lifen_spins)

        # 名字 / 分数：名字锁跟在名字控件后、分数锁跟在分数控件后
        row = QHBoxLayout()
        row.setSpacing(3)
        row.addWidget(QLabel("名字"))
        sc_spins = []
        for j in range(7):
            sp = QSpinBox()
            sp.setRange(-9999, 99999)
            sp.setFixedWidth(_SPIN_W_SMALL)
            if j == 6:
                sp.setRange(0, 9)
            sp.setToolTip(SCORE_FIELDS[j])
            sp.valueChanged.connect(lambda v, t="p{n}score": self._elem_changed(t))
            sc_spins.append(sp)
        row.addWidget(sc_spins[0])   # 名字X
        row.addWidget(sc_spins[1])   # 名字Y
        row.addWidget(self._lock_btn("p_name", sc_spins[0:2]))
        row.addSpacing(8)
        row.addWidget(QLabel("杠"))
        row.addWidget(sc_spins[2])   # 杠X
        row.addWidget(sc_spins[3])   # 杠Y
        row.addSpacing(8)
        row.addWidget(QLabel("分数"))
        row.addWidget(sc_spins[4])   # 分数X
        row.addWidget(sc_spins[5])   # 分数Y
        row.addWidget(self._lock_btn("p_score", sc_spins[4:6]))
        row.addWidget(QLabel("字体"))
        row.addWidget(sc_spins[6])   # 字体
        row.addStretch(1)
        v.addLayout(row)
        self._spin_rows["p{n}score"] = ("p{n}score", sc_spins)
        return g

    def _build_enemy(self):
        g = QGroupBox("敌方 HUD 位置（levels.txt）")
        v = QVBoxLayout(g)
        v.setSpacing(3)
        h = QHBoxLayout()
        h.setSpacing(3)
        h.addWidget(QLabel("槽位"))
        self.cmb_enemy = QComboBox()
        for n in (1, 2, 3, 4):
            self.cmb_enemy.addItem(str(n))
        self.cmb_enemy.currentIndexChanged.connect(self._on_enemy_sel)
        h.addWidget(self.cmb_enemy)
        h.addStretch(1)
        v.addLayout(h)

        def pos_row(label, tmpl, cid, has_font=False):
            row = QHBoxLayout()
            row.setSpacing(3)
            lab = QLabel(label)
            lab.setFixedWidth(30)
            row.addWidget(lab)
            spins = self._mk_spins(tmpl, 2, has_font)
            row.addWidget(QLabel("X")); row.addWidget(spins[0])
            row.addWidget(QLabel("Y")); row.addWidget(spins[1])
            if has_font:
                row.addWidget(QLabel("字体")); row.addWidget(spins[2])
            row.addWidget(self._lock_btn(cid, spins))
            row.addStretch(1)
            self._spin_rows[tmpl] = (tmpl, spins)
            return row

        v.addLayout(pos_row("血条", "e{n}life", "e_life"))
        v.addLayout(pos_row("头像", "e{n}icon", "e_icon"))
        v.addLayout(pos_row("名字", "e{n}name", "e_name", True))
        return g

    # ---- 控件 -> 模型 ----
    def _bar_changed(self, cmd):
        spec, spins = self._spin_rows[cmd]
        w, h, nb, typ, ori = spins
        old = self.model.get_levels(cmd) or []
        vals = _ints(old, 9, 0)
        vals[0] = w.value(); vals[1] = h.value()
        vals[2] = 1 if nb.isChecked() else 0
        vals[3] = 1 if typ.isChecked() else 0
        vals[4] = 1 if ori.isChecked() else 0
        self._apply(cmd, vals)
        self._sync_slider_ranges()   # 类型（百分比/绝对）变了就同步滑块范围并折算
        self.canvas.update()

    def _elem_changed(self, tmpl):
        if self._loading:
            return
        spec, spins = self._spin_rows[tmpl]
        if tmpl.startswith("p{"):
            cmd = tmpl.format(n=self.player_no())
            which = "player"
        elif tmpl.startswith("e{"):
            cmd = tmpl.format(n=self.enemy_no())
            which = "enemy"
        else:
            cmd = tmpl
            which = None
        field = _OVERRIDE_MAP.get(which, {}).get(tmpl) if which else None
        ov = self._ent_overrides.get(which, {}) if which else {}
        if field and field in ov:
            # 实体重定义：前两个输入框写回实体 txt 字段（不是 levels.txt）
            self._snapshot()           # 记撤销
            ov[field] = [str(spins[0].value()), str(spins[1].value())]
            name = self._player_ent_name if which == "player" else self._enemy_ent_name
            path = self._ent_paths.get(name)
            if path:
                self._ent_pending.setdefault(path, {})[field] = \
                    [str(spins[0].value()), str(spins[1].value())]
            # score 行其余字段（杠/分数/字体）仍写回 levels.txt，保留其名字 X/Y
            if tmpl == "p{n}score" and len(spins) > 2:
                cur = self.model.get_levels(cmd) or []
                args = _ints(cur, 7, 0)
                for j in range(2, 7):
                    if j < len(spins):
                        args[j] = spins[j].value()
                self._apply(cmd, args, snap=False)
            self._refresh_dirty()
        else:
            self._apply(cmd, [s.value() for s in spins])
        self.canvas.update()

    def _on_player_sel(self):
        self._refresh_player_elems()
        self.canvas.update()

    def _on_enemy_sel(self):
        self._refresh_enemy_elems()
        self.canvas.update()

    def _on_player_ent_sel(self):
        new_name = self.cmb_player_ent.currentText() or ""
        if not self._confirm_switch(new_name, "player"):
            return
        self._player_ent_name = new_name
        self._load_ent_overrides(self._player_ent_name, "player")
        self._refresh_player_elems()
        self.canvas.update()

    def _on_enemy_ent_sel(self):
        new_name = self.cmb_enemy_ent.currentText() or ""
        if not self._confirm_switch(new_name, "enemy"):
            return
        self._enemy_ent_name = new_name
        self._load_ent_overrides(self._enemy_ent_name, "enemy")
        self._refresh_enemy_elems()
        self.canvas.update()

    def _confirm_switch(self, new_name, which):
        """切换预览实体前，若旧实体有未保存的重定义改动，弹窗确认。

        返回 True=继续切换；False=取消（还原下拉选择）。
        """
        old_name = self._player_ent_name if which == "player" else self._enemy_ent_name
        if not old_name or old_name == new_name:
            return True
        old_path = self._ent_paths.get(old_name)
        if not old_path or old_path not in self._ent_pending:
            return True
        box = QMessageBox(self)
        box.setWindowTitle("未保存的实体改动")
        box.setIcon(QMessageBox.Warning)
        box.setText(f"实体 “{old_name}” 有未保存的血条/名字/头像改动。")
        box.setInformativeText("切换前要怎么处理这些改动？")
        b_save = box.addButton("保存修改", QMessageBox.AcceptRole)
        b_discard = box.addButton("舍弃修改", QMessageBox.DestructiveRole)
        b_cancel = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(b_save)
        box.exec_()
        clicked = box.clickedButton()
        if clicked is b_cancel or clicked is None:
            combo = self.cmb_player_ent if which == "player" else self.cmb_enemy_ent
            combo.blockSignals(True)
            combo.setCurrentText(old_name)
            combo.blockSignals(False)
            return False
        if clicked is b_save:
            self._save_ent_overrides()
        else:   # 舍弃
            self._ent_pending.pop(old_path, None)
        self._refresh_dirty()
        return True

    # ---- 模型 -> 控件 ----
    @staticmethod
    def _ent_header(path):
        """只读实体 txt 的 Header 区（到第一个 anim 为止），返回 (type, icon, name)。

        避免对每个实体都完整解析（那会解析全部动画），第一次进 HUD 页时快很多；
        结果按 (路径, mtime, size) 缓存，第二次及以后直接命中缓存，不再读盘。
        """
        typ = icon = dname = ""
        if not path:
            return typ, icon, dname
        try:
            st = os.stat(path)
            key = (path, st.st_mtime, st.st_size)
        except OSError:
            return typ, icon, dname
        cached = _ENT_HEADER_CACHE.get(key)
        if cached is not None:
            return cached
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fp:
                for raw in fp:
                    code, _ = bl.split_comment(raw)
                    t = code.split()
                    if not t:
                        continue
                    c = t[0].lower()
                    if c == "anim":
                        break                     # Header 区结束
                    if c == "type" and not typ:
                        typ = (t[1] if len(t) > 1 else "").lower()
                    elif c == "icon" and not icon:
                        icon = t[1] if len(t) > 1 else ""
                    elif c == "name" and not dname:
                        dname = " ".join(t[1:])
        except Exception:
            pass
        if len(_ENT_HEADER_CACHE) > 4096:
            _ENT_HEADER_CACHE.clear()
        _ENT_HEADER_CACHE[key] = (typ, icon, dname)
        return typ, icon, dname

    @staticmethod
    def _ent_hud_overrides(path):
        """懒加载：只读实体 Header 里的 HUD 重定义字段（boss 血条 / 名字 / 头像）。

        返回 dict：可能含 lifebarstatus、lifeposition、nameposition、
        iconposition、nolife。只在切换到具体实体时调用，结果缓存。
        """
        if not path:
            return {}
        try:
            st = os.stat(path)
            key = (path, st.st_mtime, st.st_size)
        except OSError:
            return {}
        cached = _ENT_OVERRIDE_CACHE.get(key)
        if cached is not None:
            return cached
        ov = {}
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fp:
                for raw in fp:
                    code, _ = bl.split_comment(raw)
                    t = code.split()
                    if not t:
                        continue
                    c = t[0].lower()
                    if c == "anim":
                        break
                    if c == "lifebarstatus":
                        ov["lifebarstatus"] = list(t[1:])
                    elif c == "lifeposition":
                        ov["lifeposition"] = list(t[1:3])
                    elif c == "nameposition":
                        ov["nameposition"] = list(t[1:3])
                    elif c == "iconposition":
                        ov["iconposition"] = list(t[1:3])
                    elif c == "nolife" and len(t) > 1:
                        ov["nolife"] = bl._i(t[1], 0)
        except Exception:
            pass
        if len(_ENT_OVERRIDE_CACHE) > 4096:
            _ENT_OVERRIDE_CACHE.clear()
        _ENT_OVERRIDE_CACHE[key] = ov
        return ov

    def _load_ent_overrides(self, name, which):
        path = self._ent_paths.get(name) if name else None
        self._ent_overrides[which] = self._ent_hud_overrides(path)

    def _repopulate(self, combo, names, keep):
        combo.blockSignals(True)
        combo.clear()
        combo.addItems(names)
        if keep and keep in names:
            combo.setCurrentText(keep)
        combo.blockSignals(False)
        combo.blockSignals(True)
        combo.clear()
        combo.addItems(names)
        if keep and keep in names:
            combo.setCurrentText(keep)
        combo.blockSignals(False)

    def _refresh_all(self):
        self._loading = True
        try:
            self._refresh_sizes()
            self._sync_slider_ranges()
            for cmd in self._color_btns:
                self._refresh_color_btn(cmd)
            self._refresh_timer()
            self._refresh_player_elems()
            self._refresh_enemy_elems()
            self._refresh_dirty()
        finally:
            self._loading = False

    def _sync_slider_ranges(self):
        """血量/MP 滑块范围随血条类型切换：绝对数值 0~500、百分比 0~100。"""
        m = self.model
        lb = _ints(m.get_levels("lbarsize") or [], 9, 0)
        ol = _ints(m.get_levels("olbarsize") or [], 9, 0)
        mpb = _ints(m.get_levels("mpbarsize") or [], 9, 0)
        self._set_slider_range(self.sld_health_p, lb[3])
        self._set_slider_range(self.sld_health_e, ol[3])
        self._set_slider_range(self.sld_mp, mpb[3])

    def _set_slider_range(self, sl, typ):
        mx = 100 if typ == 1 else 500
        old_mx = sl.maximum()
        sl.blockSignals(True)
        if old_mx > 0 and old_mx != mx:
            # 滑块“位置”不变，数值按比例折算（250/500 → 50/100）
            ratio = sl.value() / old_mx
            sl.setRange(0, mx)
            sl.setValue(int(round(ratio * mx)))
        else:
            sl.setRange(0, mx)
        sl.blockSignals(False)

    def _refresh_sizes(self):
        for cmd, (spec, spins) in self._spin_rows.items():
            if spec in ("lbarsize", "mpbarsize", "olbarsize"):
                w, h, nb, typ, ori = spins
                old = self.model.get_levels(cmd)
                vals = _ints(old, 9, 0) if old is not None \
                    else [100, 5, 0, 0, 0, 0, 0, 0, 0]
                self._set_spins([w, h], [vals[0], vals[1]])
                nb.setChecked(bool(vals[2]))
                typ.setChecked(bool(vals[3]))
                ori.setChecked(bool(vals[4]))

    def _refresh_color_btn(self, cmd):
        btn = self._color_btns.get(cmd)
        if btn is None:
            return
        default = [d for _, cname, d in COLOR_CMDS if cname == cmd][0]
        old = self.model.get_lifebar(cmd)
        rgb = _ints(old, 3, 0) if old is not None else default
        btn.setStyleSheet(
            "QPushButton{background:rgb(%d,%d,%d);border:1px solid #888;"
            "border-radius:3px;}" % (rgb[0], rgb[1], rgb[2]))
        btn.setToolTip("%s (%d,%d,%d)" % (cmd, rgb[0], rgb[1], rgb[2]))

    def _refresh_player_elems(self):
        ov = self._ent_overrides.get("player", {})
        for tmpl, (spec, spins) in self._spin_rows.items():
            if not tmpl.startswith("p{"):
                continue
            cmd = tmpl.format(n=self.player_no())
            args = self.model.get_levels(cmd) or []
            vals = _ints(args, len(spins), 0)
            overridden = False
            field = _OVERRIDE_MAP["player"].get(tmpl)
            if field and field in ov:
                ovv = _ints(ov[field], 2, 0)
                vals[:2] = ovv[:2]
                overridden = True
            self._set_spins(spins, vals, overridden)

    def _refresh_enemy_elems(self):
        ov = self._ent_overrides.get("enemy", {})
        for tmpl, (spec, spins) in self._spin_rows.items():
            if not tmpl.startswith("e{"):
                continue
            cmd = tmpl.format(n=self.enemy_no())
            args = self.model.get_levels(cmd) or []
            vals = _ints(args, len(spins), 0)
            overridden = False
            field = _OVERRIDE_MAP["enemy"].get(tmpl)
            if field and field in ov:
                ovv = _ints(ov[field], 2, 0)
                vals[:2] = ovv[:2]
                overridden = True
            self._set_spins(spins, vals, overridden)

    def _set_spins(self, spins, vals, overridden=False):
        tip = "（实体 txt 重定义的位置）" if overridden else ""
        for i, sp in enumerate(spins):
            v = vals[i] if i < len(vals) else 0
            sp.blockSignals(True)
            sp.setValue(int(v))
            sp.blockSignals(False)
            sp.setStyleSheet(
                "QSpinBox { color: #ff4bd8; font-weight: bold; }"
                if overridden else "")
            sp.setToolTip(tip)

    def _refresh_dirty(self):
        cur = self._cur_snap()
        has_levels = self._saved_snap is not None and cur != self._saved_snap
        has_entity = bool(self._ent_pending)
        # levels/lifebar 未保存（黄色）
        if has_levels:
            self.lbl_dirty.setText("● 未保存")
            self.lbl_dirty.setStyleSheet("")
        else:
            self.lbl_dirty.setText("")
            self.lbl_dirty.setStyleSheet("")
        # 实体重定义未保存（洋红），与上面分开显示、互不覆盖
        if has_entity:
            self.lbl_dirty_ent.setText("● 未保存（实体）")
            self.lbl_dirty_ent.setStyleSheet(
                "color: #ff4bd8; font-weight: bold;")
        else:
            self.lbl_dirty_ent.setText("")
            self.lbl_dirty_ent.setStyleSheet("")

    # ---- 工具栏 ----
    def _on_reload(self):
        dd = self.data_dir()
        if not dd:
            self.status_tip("先在动画编辑页导入 data 目录（或在关卡编辑页载入 levels.txt）")
            return
        self.load_data(dd)
        self.status_tip("已重载界面设置")

    def _on_save(self):
        try:
            self.model.save()
            self._save_ent_overrides()
            self._saved_snap = self._cur_snap()
            self._refresh_dirty()
            self.status_tip("已写回界面设置")
        except Exception as ex:
            self.status_tip("保存失败：" + str(ex))

    def _save_ent_overrides(self):
        """把实体 txt 里重定义的血条/名字/头像位置改动写回实体 txt。"""
        if not self._ent_pending:
            return
        for path, fields in self._ent_pending.items():
            try:
                doc = bl.EntityDoc(path)
                for field, args in fields.items():
                    doc.header_set(field, [str(a) for a in args])
                doc.save(path)
            except Exception:
                continue
        self._ent_pending = {}

    def save_hotkey(self):
        self._on_save()
