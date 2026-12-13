# -*- coding: utf-8 -*-
"""底层通用：图片读写 / 索引色 / 工程数据模型 / 撤销栈 / 界面配色。

（由 image_utils.py、models.py、undo.py、bor_undo.py、bor_style.py 合并而来）"""

import copy
import os
import sys
import tempfile
import uuid
from PIL import Image, ImageChops
from collections import namedtuple

from PyQt5.QtCore import (Qt)
from PyQt5.QtGui import (QColor, QImage)



# ====================================================================
# 原 image_utils.py
# ====================================================================

def clamp(v, lo, hi):
    """把 v 夹在 [lo, hi] 之间（画布缩放 / 裁剪 / 颜色分量都在用）。"""
    return max(lo, min(hi, v))



def load(path):
    """加载图片（取第 1 帧），并脱离文件句柄。"""
    with Image.open(path) as im0:
        try:
            im0.seek(0)
        except EOFError:
            pass
        im0.load()
        return im0.copy()   # copy 会保留 info（含 transparency）


def image_size(path):
    with Image.open(path) as im:
        return im.size


def openbor_rgba(im):
    """按 OpenBOR 的 8 位图规则转成 RGBA：**调色板第 1 个色（index 0）就是透明色**。

    判据是“第 1 个色有没有被设成透明”，不是“整张色表里有没有透明色”：
    很多素材要么压根没写 transparency 标志，要么把它写在了别的索引上，
    结果 index 0 的那块底色会糊成一整片纯色。这里一律把 index 0 抠掉
    （同时保留文件自己声明的那个透明索引），**只影响显示，不改色表、不写回文件**。
    """
    if im is None:
        return None
    if im.mode != "P":
        return im.convert("RGBA")
    rgba = im.convert("RGBA")
    lut = [255] * 256
    lut[0] = 0                                    # index 0 恒透明
    t = im.info.get("transparency")
    if isinstance(t, int) and 0 <= t <= 255:
        lut[t] = 0                                # 文件里声明的也照旧透明
    elif isinstance(t, bytes):
        for i, a in enumerate(t[:256]):
            if a < 128:
                lut[i] = 0
    try:
        idx = Image.frombytes("L", im.size, im.tobytes())
        rgba.putalpha(idx.point(lut))
    except Exception:
        pass
    return rgba


def palette_colors(im):
    """索引图返回 (256 色列表, 透明索引或 None)；非索引图返回 None。"""
    if im.mode != "P":
        return None
    pal = im.getpalette() or []
    n = len(pal) // 3
    colors = [(pal[3 * i], pal[3 * i + 1], pal[3 * i + 2]) if i < n else (0, 0, 0)
              for i in range(256)]
    t = im.info.get("transparency")
    if isinstance(t, bytes):
        tidx = next((i for i, a in enumerate(t) if a < 128), None)
    elif isinstance(t, int):
        tidx = t
    else:
        tidx = None
    return colors, tidx


def pil_to_qimage(im):
    im = im.convert("RGBA")
    data = im.tobytes("raw", "RGBA")
    q = QImage(data, im.width, im.height, im.width * 4, QImage.Format_RGBA8888)
    return q.copy()


class ImageCache:
    def __init__(self):
        self._c = {}

    def clear(self):
        self._c.clear()

    def invalidate(self, path):
        """使某个文件的所有缓存失效（铅笔涂画后调用）。"""
        for k in [k for k in self._c if k[1] == path]:
            del self._c[k]

    def get(self, frame, project):
        w, h = frame.display_size()
        if frame.is_empty or frame.source_path is None:
            return transparent_qimage((w, h))
        pal = project.find_palette(frame.palette_id) if frame.palette_id else None
        key = ("n", frame.source_path, frame.palette_id,
               pal.version if pal else -1, frame.crop, frame.cleared)
        img = self._c.get(key)
        if img is None:
            if len(self._c) > 800:
                self._c.clear()
            try:
                img = render_frame(frame, pal)
            except Exception:  # 文件丢失等情况
                img = transparent_qimage((w, h))
            self._c[key] = img
        return img

    def get_iso(self, frame, project, color):
        """颜色隔离渲染（画布用）。"""
        w, h = frame.display_size()
        if frame.is_empty or frame.source_path is None:
            return transparent_qimage((w, h))
        pal = project.find_palette(frame.palette_id) if frame.palette_id else None
        key = ("iso", frame.source_path, frame.palette_id,
               pal.version if pal else -1, frame.crop, frame.cleared, color)
        img = self._c.get(key)
        if img is None:
            if len(self._c) > 800:
                self._c.clear()
            try:
                img = render_frame_isolated(frame, pal, color)
            except Exception:
                img = transparent_qimage((w, h))
            self._c[key] = img
        return img


def preview_qimage(path, palette=None, max_side=180):
    im = load(path)
    if im.mode == "P" and palette is not None:
        im = im.copy()
        apply_palette(im, palette)
    q = pil_to_qimage(im)
    if max(q.width(), q.height()) > max_side:
        q = q.scaled(max_side, max_side, Qt.KeepAspectRatio, Qt.FastTransformation)
    return q


# ====================================================================
# 原 models.py
# ====================================================================


# ====================================================================
# 原 bor_undo.py
# ====================================================================

State = namedtuple("State", "path text anim frame label kind")

ADD, DEL, MOD = "add", "del", "mod"


class BorUndo:
    """撤销 / 重做栈。

    - begin(label, kind) 记录“修改前”的状态
    - commit()           在一次编辑结束后把新状态入栈
    - set_current(state) 只更新当前状态（切换实体 / 动画这种非编辑动作）
    """

    def __init__(self, limit=100):
        self.limit = limit
        self._undo = []
        self._redo = []
        self._cur = None
        self._before = None       # begin() 之后、commit() 之前的暂存

    # ---- 状态 ----
    def clear(self, state=None):
        self._undo.clear()
        self._redo.clear()
        self._cur = state
        self._before = None

    def set_current(self, state):
        """非编辑动作（切换实体 / 动画）后更新当前状态，不入栈。"""
        self._cur = state

    @property
    def current(self):
        return self._cur

    def begin(self, state):
        if self._cur is None:
            self._cur = state
        self._before = state

    def commit(self, state):
        """一次编辑完成：把 begin() 记下的前态压入撤销栈。"""
        before = self._before
        self._before = None
        if before is None:
            self._cur = state
            return
        if before.path == state.path and before.text == state.text:
            self._cur = state          # 内容没变，不算一次编辑
            return
        self._undo.append(before)
        if len(self._undo) > self.limit:
            del self._undo[0]
        self._redo.clear()
        self._cur = state

    # ---- 回溯 ----
    def can_undo(self):
        return bool(self._undo)

    def can_redo(self):
        return bool(self._redo)

    def undo(self):
        if not self._undo:
            return None
        st = self._undo.pop()
        if self._cur is not None:
            self._redo.append(self._cur)
        self._cur = st
        self._before = None
        return st

    def redo(self):
        if not self._redo:
            return None
        st = self._redo.pop()
        if self._cur is not None:
            self._undo.append(self._cur)
        self._cur = st
        self._before = None
        return st

    def last_label(self, redo=False):
        st = self._redo[-1] if (redo and self._redo) else (
            self._undo[-1] if self._undo else None)
        return st.label if st else ""



# ====================================================================
# 原 bor_style.py
# ====================================================================

# ============================================================ 样式（浅色）
# 注意：不设置 min-height，高度一律由内容+padding 决定，避免文字被裁切。
QSS = """
#borRoot { background:#eceef1; }

QLabel { background:transparent; color:#2b2f36; }
QLabel[role="section"] { color:#6b7280; font-weight:bold; padding-top:4px; }
QLabel[role="dim"] { color:#8a919c; font-size:12px; }
QLabel[role="title"] { color:#1c1f26; font-size:14px; }
QLabel[role="warnText"] { color:#c07a1a; font-weight:bold; }
QLabel[role="unit"] { color:#3f4650; font-size:12px; }

QPushButton { background:#f6f7f9; border:1px solid #ccd1d8; border-radius:4px;
              padding:4px 12px; color:#2b2f36; }
QPushButton:hover { background:#eaeef4; border-color:#b9c2cd; }
QPushButton:pressed { background:#dfe5ee; }
QPushButton:disabled { background:#f0f1f4; color:#a0a6b0; border-color:#d8dce2; }
QPushButton:checked { background:#d5e4f7; border-color:#2f6db3; color:#1c4e8a; }
QPushButton#primaryBtn { background:#2f6db3; border:1px solid #2f6db3;
                         color:#ffffff; font-weight:bold; }
QPushButton#primaryBtn:hover { background:#3a7cc4; }
QPushButton#primaryBtn:pressed { background:#265d99; }
QPushButton#loopBtn:checked { background:#e3f3e8; border-color:#3fae5f;
                              color:#24743f; }

QLineEdit, QSpinBox, QComboBox, QPlainTextEdit, QTextEdit {
  background:#ffffff; border:1px solid #c9ced6; border-radius:3px;
  padding:3px 5px; color:#2b2f36;
  selection-background-color:#bcd6f5; }
QLineEdit:focus, QSpinBox:focus, QComboBox:focus,
QPlainTextEdit:focus, QTextEdit:focus { border-color:#2f6db3; }
QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled {
  background:#f0f1f4; color:#9aa1ab; border-color:#d8dce2; }
QLineEdit[readOnly="true"] { background:#f4f5f7; color:#6b7280; }
QComboBox::drop-down { border:none; width:20px; }
QComboBox QAbstractItemView { background:#ffffff; color:#2b2f36;
  border:1px solid #ccd1d8; selection-background-color:#3a7bd5; }

QCheckBox { color:#2b2f36; spacing:6px; background:transparent; }

QListWidget, QTreeWidget { background:#ffffff; border:1px solid #d9dce1;
  border-radius:4px; color:#2b2f36; outline:0;
  alternate-background-color:#f6f7f9; }
QListWidget::item, QTreeWidget::item { padding:3px 4px; }
QListWidget::item:selected, QTreeWidget::item:selected {
  background:#3a7bd5; color:#ffffff; }
QListWidget::item:hover:!selected, QTreeWidget::item:hover:!selected {
  background:#eef2f8; }
QHeaderView::section { background:#f4f5f7; color:#6b7280; border:none;
  border-bottom:1px solid #d9dce1; padding:4px 6px; }

QScrollArea { background:transparent; border:none; }
QScrollBar:vertical { background:transparent; width:10px; margin:0px; }
QScrollBar::handle:vertical { background:#c3c9d2; border-radius:5px;
  min-height:26px; }
QScrollBar::handle:vertical:hover { background:#a9b1bd; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height:0px; }
QScrollBar:horizontal { background:transparent; height:10px; margin:0px; }
QScrollBar::handle:horizontal { background:#c3c9d2; border-radius:5px;
  min-width:26px; }
QScrollBar::handle:horizontal:hover { background:#a9b1bd; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width:0px; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {
  background:none; }

QProgressBar { background:#ffffff; border:1px solid #d9dce1; border-radius:3px; }
QProgressBar::chunk { background:#2f6db3; border-radius:2px; }

QSplitter::handle { background:#dfe2e7; }
QSplitter::handle:horizontal { width:4px; }
QSplitter::handle:hover { background:#2f6db3; }

QToolTip { background:#ffffff; color:#2b2f36; border:1px solid #b9c2cd; }
"""

# 继承值标记（沿用名称 YELLOW_BG）：柔和琥珀底
YELLOW_BG = ("QLineEdit{background:#fff3cf;border:1px solid #d9b84a;"
             "color:#7a5b12;}")

# 列表错误 / 警告标记
ERR_BG = QColor(207, 75, 71)
ERR_FG = QColor(255, 255, 255)
WARN_BG = QColor(217, 167, 62)
WARN_FG = QColor(255, 255, 255)

MARK_COLORS = {"jumpframe": QColor(63, 174, 95),
               "dropframe": QColor(224, 149, 46),
               "landframe": QColor(58, 123, 213)}

# 框线可选色（只需最鲜艳的几种）
VIVID_COLORS = ["#ff2323", "#ff7a18", "#ffd21e", "#3ddc63",
                "#00e0ff", "#2f7bff", "#a45cff", "#ff4fd8", "#f2f4f8"]

# “展开更多”按钮：虚线蓝框，和普通按钮区分开
MORE_BTN_QSS = ("QPushButton{color:#2f6db3;background:#eef4fc;"
                "border:1px dashed #94b6df;border-radius:4px;padding:3px 10px;}"
                "QPushButton:hover{background:#ddebfb;border:1px solid #2f6db3;}"
                "QPushButton:pressed{background:#cfe1f7;}")

# 模式切换按钮（动画编辑 / 文本编辑 / 对照模式）
MODE_BTN_QSS = ("QPushButton{padding:3px 10px;}"
                "QPushButton:checked{background:#2f6db3;color:#ffffff;"
                "border:1px solid #2f6db3;font-weight:bold;}"
                "QPushButton:checked:hover{background:#3a7cc4;}")

# 对照模式里“文本跟随跳行”的闪光色（增=绿 / 删=红 / 改=黄）
FLASH_ADD = QColor(120, 220, 140)
FLASH_DEL = QColor(240, 120, 120)
FLASH_MOD = QColor(255, 226, 90)



# ====================================================================
# 兼容别名：合并前这些是独立模块，老代码按模块名调用的地方照旧可用
# ====================================================================
iu = sys.modules[__name__]

# 2026.12.12 起，索引图编辑专用的定义移到了 sprite_ui.py（FrameData /
# Palette / Project / Track / TempStore / UndoManager / 色表量化渲染等）。
# 老代码大量用 `iu.xxx` / `from core import xxx` 调用它们，这里把它们
# 原样再挂回 core 命名空间。两个导入方向都安全：
#  - core 先导：这里的 from-import 会先把 sprite_ui 完整加载；
#  - sprite_ui 先导：这里 ImportError 静默跳过，sprite_ui 尾部会
#    setattr 回填 core（见 sprite_ui.py 尾部）。
try:
    from sprite_ui import (DITHER_NONE, IMG_EXTS, ISO_ALPHA, FrameData,
                           Palette, Project, TempStore, Track, UndoManager,
                           apply_palette, bresenham, export_frame_image,
                           index_to_rgba, is_image, load_pal_file, load_rgba,
                           map_to_palette, quantize_to_indexed,
                           remap_to_palette, render_frame,
                           render_frame_isolated, save_pal_file,
                           transparent_qimage)
except ImportError:                                    # pragma: no cover
    pass
