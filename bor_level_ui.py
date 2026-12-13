# -*- coding: utf-8 -*-
"""关卡编辑：levels.txt 列表 + 关卡场景画布 + 生成点编辑。

和动画编辑最大的不同：**画布的横轴是关卡长度（x），纵轴是画面深度 z**
（z 从屏幕顶往下数，levels.txt 里的 `z zmin zmax BGheight` 决定可走范围）。
生成点的 `coords x z a` 里 x 相对屏幕，真正的关卡位置 = `at` + x。
"""
import os
import difflib

from PyQt5.QtCore import QEvent, QPointF, QRect, QRectF, QSize, Qt, QTimer
from PyQt5.QtGui import (QBrush, QColor, QCursor, QFont, QFontMetrics,
                         QIcon, QImage, QMouseEvent,
                         QPainter, QPen, QPixmap, QPolygonF, QTextCursor)
from PyQt5.QtWidgets import (QAbstractItemView, QApplication, QCheckBox,
                             QColorDialog,
                             QComboBox, QDialog, QDialogButtonBox,
                             QFileDialog, QFormLayout, QGridLayout, QGroupBox, QHBoxLayout,
                             QHeaderView, QInputDialog, QLabel, QLineEdit,
                             QMenu, QMessageBox, QProgressBar,
                             QPushButton, QScrollArea, QSlider, QSpinBox, QSplitter,
                             QStyledItemDelegate,
                             QTableWidget, QTableWidgetItem, QTextEdit, QToolTip,
                             QTreeWidget, QTreeWidgetItem, QVBoxLayout,
                             QWidget)

import bor_data as bl
from bor_data import openbor
from bor_view import BorHighlighter, BorTextEdit, make_btn
from core import QSS, iu, FLASH_ADD, FLASH_DEL, FLASH_MOD

SCREEN_W = 320          # 画面兜底宽（真实尺寸看 video.txt → canvas.vw()）
SCREEN_H = 240          # 画面兜底高（真实尺寸看 video.txt → canvas.vh()）
COL_ROW_H = 44          # 按组排列模式：一行的高度（屏幕 px，文字为主）
NOGROUP = -1            # 「无组」伪组：排在任何 group 之前的那些实体
COL_TOP = 46            # 按组排列模式：第一行距画布顶的最小距离
                         # （实际取 max(COL_TOP, zmax线以下)，实体条排在场景画面下方）
COL_SIDE = 132          # 纵向卷轴的按组排列：左侧标记条栏的宽度
THUMB_W = 56            # 按组排列模式：辅助缩略图的最大宽
THUMB_H = 40            # 按组排列模式：辅助缩略图的最大高
ITEM_TH_W = 56          # 属性面板 item 缩略图的最大宽
ITEM_TH_H = 40          # 属性面板 item 缩略图的最大高
RULER_H = 18            # 4.10 底部标尺带高度（放在组信息标签下方）
SNAP_PX = 10.0          # 4.10 拖标签时吸到已有标签的屏幕距离阈值
DETACH_PX = 22.0        # 4.10 同 at 标签要拖多远才脱离原地
Z_BAND_COLOR = QColor(120, 220, 150)
WALL_COLOR = QColor(90, 170, 255)
HOLE_COLOR = QColor(255, 120, 110)
MARK_COLOR = QColor(255, 205, 90)
SEL_COLOR = QColor(255, 120, 60)
WARN_COLOR = QColor(255, 110, 90)       # z 越界
SEL_GROUP_COLOR = QColor(255, 214, 74)  # 底部轴上“当前只看这个组”的亮色
SEL_GROUP_EDGE = QColor(255, 255, 255)  # 那一格的粗边框
ERR_BG = QColor(255, 96, 96, 70)        # 文本编辑器里的错误行底色（红）
NOTE_BG = QColor(255, 205, 90, 60)      # 文本编辑器里的提醒行底色（黄）
MARK_DIM = QColor(120, 128, 138)        # 结构子段（scene/end…）的灰字
# 4.2 结构字段按类型着色：蓝 / 洋红 / 绿，一眼分清 next / end / scene
SUB_COLORS = {
    "next": QColor(96, 165, 250),
    "end": QColor(226, 120, 220),
    "scene": QColor(110, 210, 160),
}

# ---- 关卡文本编辑器的关键字配色（借 BorHighlighter 的三类颜色）----
LEVEL_OBJ_KWS = frozenset(
    "spawn group wait light shadow rock camera".split())
LEVEL_TER_KWS = frozenset("wall hole endhole".split())
LEVEL_FIELD_KWS = frozenset(
    "coords at health aggression item itemmap itemalias alias map flip "
    "boss 2pspawn 2pwait".split())


class LevelHighlighter(BorHighlighter):
    """关卡文件的着色：对象命令青色、属性/关卡设置蓝色、地形红色。

    只认行首第一个 token，其余都是参数——和实体文件的规则一致。
    """

    def _classify(self, word):
        w = word.lower()
        if w in LEVEL_TER_KWS:
            return "attack"            # 红色：wall / hole（挡路的家伙）
        if w in LEVEL_OBJ_KWS:
            return "anim"              # 青色：spawn / group / wait …
        if w in LEVEL_FIELD_KWS:
            return "header"            # 蓝色：coords / at / health …
        return None


# ============================================================ 关卡树拖动柄
class LevelTreeDelegate(QStyledItemDelegate):
    """在关卡条目 / 结构子段 / set 条目右端画 ≡；关卡信息子节点不显示。"""

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        if index.data(Qt.UserRole + 1) not in ("level", "sub", "set"):
            return
        r = QRect(option.rect)
        r.setLeft(r.right() - LevelTreeWidget.HANDLE_WIDTH + 1)
        painter.save()
        painter.setPen(QColor(105, 115, 125))
        painter.drawText(r, Qt.AlignCenter, "≡")
        painter.restore()


class LevelTreeWidget(QTreeWidget):
    """关卡树：按住条目右端 ≡ 才能拖动，拖放交给数据层排序。

    - 关卡条目：关卡级重排（可跨 set）
    - 结构子段（scene / next / end）：结构子段级重排
    - set：set 级重排（整块移动）
    拖放用**自绘插入线**指示落点，松手后才真正移动并写回 levels.txt。
    """

    HANDLE_WIDTH = 28
    DROP_COLOR = QColor(255, 140, 0)
    DRAG_KINDS = ("level", "sub", "set")

    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel
        self._press_handle = False
        self._drag = None              # (kind, payload)：拖动源
        self._drop_indicator = None    # (y, after)：自绘插入线的 y（viewport 坐标）
        self._drop_target = None       # (kind, payload, after)：当前落点
        self._level_delegate = LevelTreeDelegate(self)
        self.setItemDelegate(self._level_delegate)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDrop)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setDropIndicatorShown(False)

    def handle_rect(self, item):
        if item is None or item.data(0, Qt.UserRole + 1) not in self.DRAG_KINDS:
            return QRect()
        r = self.visualRect(self.indexFromItem(item, 0))
        if not r.isValid():
            return QRect()
        r.setLeft(r.right() - self.HANDLE_WIDTH + 1)
        return r

    def can_start_drag(self, item, pos):
        return self.handle_rect(item).contains(pos)

    def mousePressEvent(self, e):
        self._press_handle = bool(
            e.button() == Qt.LeftButton
            and self.can_start_drag(self.itemAt(e.pos()), e.pos()))
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if e.buttons() == Qt.NoButton:
            over = self.can_start_drag(self.itemAt(e.pos()), e.pos())
            self.viewport().setCursor(
                Qt.OpenHandCursor if over else Qt.ArrowCursor)
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._press_handle = False
        super().mouseReleaseEvent(e)

    def _payload(self, kind, data):
        if not data:
            return None
        if kind == "level":
            return data[1] if data[0] == "file" else None
        if kind == "sub":
            return data[1] if data[0] == "sub" else None
        if kind == "set":
            return data[1] if data[0] == "set" else None
        return None

    def startDrag(self, supported_actions):
        it = self.currentItem()
        kind = it.data(0, Qt.UserRole + 1) if it is not None else None
        if not self._press_handle or kind not in self.DRAG_KINDS:
            return
        payload = self._payload(kind, it.data(0, Qt.UserRole))
        if payload is None:
            return
        self._drag = (kind, payload)
        self._press_handle = False
        super().startDrag(supported_actions)
        self._drag = None
        self._drop_target = None
        self._drop_indicator = None
        self.viewport().update()

    # ---------------- 落点计算（自绘插入线） ----------------
    def _drag_item_at(self, pos):
        it = self.itemAt(pos)
        while it is not None and it.data(0, Qt.UserRole + 1) not in self.DRAG_KINDS:
            it = it.parent()
        if it is None:
            return None
        kind = it.data(0, Qt.UserRole + 1)
        data = it.data(0, Qt.UserRole)
        return it, kind, data

    def _update_drop(self, pos):
        self._drop_target = None
        self._drop_indicator = None
        if self._drag is None:
            return
        sk = self._drag[0]
        hit = self._drag_item_at(pos)
        if hit is None:
            return
        it, kind, data = hit
        # 目标类型校验
        if sk == "level":
            ok = kind == "level"
        elif sk == "sub":
            ok = kind in ("sub", "level")
        elif sk == "set":
            ok = kind == "set"
        else:
            ok = False
        if not ok:
            return
        payload = self._payload(kind, data)
        if payload is None:
            return
        r = self.visualRect(self.indexFromItem(it, 0))
        if not r.isValid():
            return
        after = pos.y() >= r.center().y()
        y = (r.top() + r.height()) if after else r.top()
        self._drop_target = (kind, payload, after)
        self._drop_indicator = (y, after)

    def dragEnterEvent(self, e):
        if self._drag is None or e.source() is not self:
            e.ignore()
            return
        super().dragEnterEvent(e)
        self._update_drop(e.pos())
        self.viewport().update()
        e.acceptProposedAction()

    def dragMoveEvent(self, e):
        if self._drag is None or e.source() is not self:
            e.ignore()
            return
        super().dragMoveEvent(e)
        self._update_drop(e.pos())
        self.viewport().update()
        e.acceptProposedAction()

    def dragLeaveEvent(self, e):
        self._drop_target = None
        self._drop_indicator = None
        self.viewport().update()
        super().dragLeaveEvent(e)

    def dropEvent(self, e):
        source = self._drag
        self._press_handle = False
        if source is None:
            self._drag = None
            self._drop_target = None
            self._drop_indicator = None
            self.viewport().update()
            e.ignore()
            return
        # 先算落点再清 _drag：_update_drop 依赖 self._drag 判断目标类型
        self._update_drop(e.pos())
        target = self._drop_target
        self._drag = None
        self._drop_target = None
        self._drop_indicator = None
        self.viewport().update()
        if target is None:
            e.ignore()
            return
        sk, spayload = source
        tk, tpayload, after = target
        e.setDropAction(Qt.MoveAction)
        e.accept()
        QTimer.singleShot(0, lambda: self._do_move(sk, spayload, tk, tpayload,
                                                   after))

    def _do_move(self, sk, spayload, tk, tpayload, after):
        if sk == "level" and tk == "level":
            self.panel.move_level_entry(spayload, tpayload, after=after)
        elif sk == "sub":
            tline = tpayload if tk == "sub" else tpayload.line
            self.panel.move_level_sub(spayload, tline, after=after)
        elif sk == "set" and tk == "set":
            self.panel.move_set_block_entry(spayload, tpayload, after=after)

    def paintEvent(self, e):
        super().paintEvent(e)
        ind = self._drop_indicator
        if ind is None:
            return
        y, _after = ind
        vp = self.viewport()
        p = QPainter(vp)
        try:
            p.setRenderHint(QPainter.Antialiasing, True)
            pen = QPen(self.DROP_COLOR, 2)
            p.setPen(pen)
            p.drawLine(0, y, vp.width(), y)
            # 线头圆点：把「插到这一行」的位置再强调一次
            p.setPen(Qt.NoPen)
            p.setBrush(QBrush(self.DROP_COLOR))
            p.drawEllipse(QPointF(6.0, float(y)), 3.5, 3.5)
        finally:
            p.end()


# ============================================================ 关卡画布
class LevelMapCanvas(QWidget):
    """横轴 = 关卡长度 x，纵轴 = 深度 z（从屏幕顶往下）。"""

    # #152：竖版卷轴里 panel / 墙 / z 带钉屏幕时用的 scroll_z 基准。
    # 与 fit() 的初始视口一致，保证关卡起点 z=0 的地面和实体标记对齐。
    GROUND_SCROLL_Z = -10.0

    def __init__(self, panel):
        super().__init__()
        self.panel = panel
        self.setMinimumSize(400, 300)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMouseTracking(True)
        self.zoom = 0.3
        self.scroll_x = 0.0
        self.scroll_z = 0.0
        self.row_scroll = 0.0        # 按组排列：行的滚动（屏幕 px，不带动背景）
        self.mode = "map"            # map = 全景 / screen = 屏幕预览
        self.layout = "pos"          # pos = 实际生成位置 / col = 按组排列
        self.sel = None              # 选中的对象下标
        self.group_sel = None        # 只看某一个 group（下标；None = 全部）
        self.wall_sel = None         # 选中的 wall 行号（None = 没选）
        self.para_follow = True      # 视差跟随：全景模式视野位置 = 摄像机
        self.wall_draw = False       # 画墙模式：空白处拖出一个矩形即新建 wall
        self.wall_preview = None     # 画墙时的预览矩形 (x0, z0, x1, z1)（关卡坐标）
        self.show_viewbox = False    # 画面范围框默认不显示（按钮可开）
        self.show_wall_alt = True    # 墙高恒显示（4.5 删掉了「墙高」开关）
        self.vb_pos = None           # 画面框在关卡里的位置 (x, z)（滚动轴坐标；
                                     # None = 还没拖过，取关卡起点）
        self._mid_line = None        # 中键点出的竖线位置（at），画到菜单关掉
        self._mk_rows = {}           # 标记排布缓存
        self._owners = {}            # 生成点 → 所属 group 的缓存
        self._col_ord = {}           # 按组排列：生成点 → 组内序号（0 起）
        self._col_cells = {}         # 按组排列：生成点 → 单元格矩形（屏幕）
        self._col_content = 0.0      # 按组排列：内容底边（未滚动坐标）
        self._drag = None
        self._imgs = {}
        self._checker = None

    # ---- 坐标 ----
    def resizeEvent(self, e):
        super().resizeEvent(e)
        # 「显示全部」按钮浮在画布底部中间，跟着窗口走
        p = getattr(self.panel, "btn_all", None)
        if p is not None and p.isVisible():
            self.panel._place_btn_all()
        # HUD 叠层跟着画布缩放/平移走
        if getattr(self.panel, "ck_hud", None) is not None \
                and self.panel.ck_hud.isChecked():
            self.panel._place_hud_overlay()

    @property
    def doc(self):
        return self.panel.doc

    def sx(self, x):
        return (x - self.scroll_x) * self.zoom

    def sy(self, z):
        return (z - self.scroll_z) * self.zoom

    def to_level(self, p):
        return (p.x() / self.zoom + self.scroll_x,
                p.y() / self.zoom + self.scroll_z)

    # ---- #152 竖版卷轴的「地面层」坐标系 ----
    def vert(self):
        """当前是不是纵向卷轴（up / down）：地面层要钉屏幕。"""
        d = self.doc
        return bool(d is not None and d.scroll_dir()[1])

    def sy_ground(self, z):
        """panel / 墙 / zmin~zmax 的屏幕 y。

        横版：就是 sy()，整片地面随视口一起滚。
        竖版（#152）：三者相对 panel 静止、纵向钉屏幕（不随 scroll_z
        深度滚动），只有 x 走 sx() 随水平拖动左右动；深度的推进只由
        background / bglayer 的视差体现。
        """
        if self.vert():
            return (z - self.GROUND_SCROLL_Z) * self.zoom
        return self.sy(z)

    def to_level_ground(self, p):
        """sy_ground 的反函数：竖版地面层的命中 / 拖动写回用。"""
        if self.vert():
            return (p.x() / self.zoom + self.scroll_x,
                    p.y() / self.zoom + self.GROUND_SCROLL_Z)
        return self.to_level(p)

    def bg_size(self):
        """一份背景图的 (宽, 高)；取不到就退回一屏尺寸。

        #152：竖版画面框的水平移动范围按「一份背景宽度」算，
        和横版按「一份背景高度」对称。
        """
        d = self.doc
        if d is None:
            return (self.vw(), self.vh())
        rel = d.bg_path()
        im = self.img(rel) if rel else None
        if im is None or im.width() < 1:
            return (self.vw(), self.vh())
        return (float(im.width()), float(im.height()))

    def view_w(self):
        return self.width() / self.zoom

    def view_h(self):
        return self.height() / self.zoom

    def img(self, rel, force_alpha=True):
        """按相对路径取图（带缓存）。

        force_alpha=True：把调色板第 1 个色（index 0）当透明色。
        OpenBOR 里 8 位图的透明色就是它，而很多素材 GIF 并没有在文件里
        写 transparency 标志（或写在了别的索引上）—— 不补的话那块底色
        会糊成一整片纯色。见 image_utils.openbor_rgba。
        **背景图 / 面板图除外**（它们整体就是一张画，不该被抠洞），
        那些调用会传 force_alpha=False。
        """
        if not rel:
            return None
        p = bl.resolve_path(self.panel.root_dirs, rel)
        if not p:
            return None
        key = (p, force_alpha)
        im = self._imgs.get(key)
        if im is None:
            try:
                raw = iu.load(p)
                # 判据是“色表第 1 个色有没有被设成透明”，不是“色表里有没有透明色”
                if force_alpha:
                    im = iu.pil_to_qimage(iu.openbor_rgba(raw))
                else:
                    im = iu.pil_to_qimage(raw.convert("RGBA"))
            except Exception:
                im = None
            self._imgs[key] = im
            if len(self._imgs) > 120:
                self._imgs.clear()
        return im

    # ---- 视图 ----
    def fit(self, for_col=False):
        d = self.doc
        if d is None:
            return
        zmin, zmax, _ = d.z_range()
        _sd, vert = d.scroll_dir()
        if vert:
            # 纵向卷轴：关卡沿**深度**延伸，画布纵轴 = 延伸方向（at+z），
            # 横轴只有一屏宽（video 宽）。所以“长度”按 at 堆出来的深度算，
            # 不能再用 panel 图宽累加。
            L = max(320.0, self.vw())
            H = d.travel_length(self.vh())
        else:
            L = max(320.0, d.length(self.panel.root_dirs))
            H = self.panel.view_height()
            H = max(H, zmax + 40)
        self.zoom = max(0.02, min(2.0, (self.width() - 24) / L,
                                  (self.height() - 30) / max(60.0, H)))
        self.scroll_x = 0.0
        # 按组排列模式下背景 / panel 等地表元素**钉在这个位置上**：
        # 行的上下滚动由 row_scroll 负责，scroll_z 不再跟着动，
        # 不然一滚行整个背景就被推出画面了（看着像“选组后背景消失”）。
        self.row_scroll = 0.0
        self.scroll_z = self.GROUND_SCROLL_Z
        self.update()

    def goto_screen(self, pos):
        self.mode = "screen"
        self.scroll_x = max(0.0, pos - self.view_w() * 0.3)
        self.update()

    # ---- 画 ----
    def paintEvent(self, e):
        # HUD 叠层贴画面框：每次重画时同步位置
        if getattr(self.panel, "ck_hud", None) is not None \
                and self.panel.ck_hud.isChecked():
            self.panel._place_hud_overlay()
        p = QPainter(self)
        if self._checker is None:
            self._checker = QPixmap(16, 16)
            self._checker.fill(QColor(40, 42, 48))
            qp = QPainter(self._checker)
            qp.fillRect(0, 0, 8, 8, QColor(34, 36, 42))
            qp.fillRect(8, 8, 8, 8, QColor(34, 36, 42))
            qp.end()
        p.fillRect(self.rect(), QBrush(self._checker))
        d = self.doc
        if d is None:
            p.setPen(QColor(150, 156, 168))
            p.drawText(self.rect(), Qt.AlignCenter, "（还没载入关卡）")
            return
        zmin, zmax, bgh = d.z_range()
        p.save()
        # ---- 背景栈：background / bglayer / layer / fglayer / panel / frontpanel
        # 按**引擎 draw_scrolled_bg 的公式**画（见 _draw_bg_stack 的注释）
        self._draw_bg_stack(p)
        # ---- z 可走范围 ----
        self._draw_zband(p, zmin, zmax)
        # ---- BG 底边（z 行的第 3 个参数 BGheight：背景图底边画在哪）----
        if bgh is not None and (not self.vert()):
            ybg = self.sy(bgh)
            p.setPen(QPen(QColor(120, 200, 255, 200), 1, Qt.DotLine))
            p.drawLine(0, int(ybg), self.width(), int(ybg))
            p.setPen(QColor(120, 200, 255))
            f = QFont(self.font())
            f.setPointSize(max(7, self.font().pointSize() - 1))
            p.setFont(f)
            p.drawText(QRectF(4, ybg - 13, 110, 13),
                       Qt.AlignLeft | Qt.AlignVCenter,
                       f"BG底 {int(bgh)}")
            p.setFont(self.font())
        # ---- 网格 ----
        self._draw_grid(p, zmax)
        # ---- 地形 ----
        self._draw_terrain(p)
        self._draw_wall_sel(p)
        # ---- 玩家出生点 ----
        for k, x, z, a in d.player_spawns():
            self._draw_player(p, k, x, z)
        # ---- 生成对象 ----
        self._draw_objects(p)
        self._draw_wall_preview(p)
        # 中键点出的“在这里加 wait / group”参考线
        if self._mid_line is not None:
            _sd, vert = d.scroll_dir()
            p.setPen(QPen(QColor(255, 255, 255, 200), 2, Qt.DashLine))
            if vert:
                y = int(self.sy(self._mid_line))
                p.drawLine(0, y, self.width(), y)
            else:
                x = int(self.sx(self._mid_line))
                p.drawLine(x, 0, x, self.height())
        p.restore()
        # 游戏画面范围框（画在最上面，框外压暗）
        if self.show_viewbox:
            self._draw_viewbox(p)
        elif self.mode == "screen":
            self._draw_screen_band(p)
        if self.layout == "col":
            self._draw_rowscroll(p)      # 行滚动条（实体太多时出现）
        # 4.10 标尺挪到画布底部（组信息标签下方），不再和左上角 HUD 重合
        self._draw_ruler(p, zmax)
        self._draw_hud(p, zmin, zmax)

    def _draw_ruler(self, p, zmax):
        """4.10 底部标尺：横向卷轴按关卡长度 / at 标数字。

        以前刻度数字画在画布最顶上（y=2），和左上角 HUD 挤成一团；
        现在单独铺一条不透明带子压在最底下，正好在组信息标签下方，
        核对各组 at 时一眼就能对上。纵向卷轴的刻度跟着横线走，
        这里只在带上给一句说明。
        """
        H = float(self.height())
        top = H - RULER_H
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(18, 20, 26, 215))
        p.drawRect(QRectF(0, top, float(self.width()), RULER_H))
        _sd, vert = self.doc.scroll_dir()
        if vert:
            p.setPen(QColor(185, 192, 205))
            p.drawText(QRectF(4, top, 260, RULER_H),
                       Qt.AlignLeft | Qt.AlignVCenter,
                       "纵向卷轴：刻度＝at / 深度（见左侧横线）")
            return
        step = 320 if self.zoom < 0.35 else 160
        x = int(self.scroll_x // step) * step
        while x < self.scroll_x + self.view_w() + step:
            sx = self.sx(x)
            if 0 <= sx <= self.width():
                p.setPen(QPen(QColor(255, 255, 255, 70), 1))
                p.drawLine(int(sx), int(top), int(sx), int(H))
                p.setPen(QColor(220, 226, 238))
                p.drawText(QRectF(sx + 2, top, 60, RULER_H),
                           Qt.AlignLeft | Qt.AlignVCenter, str(int(x)))
            x += step

    # ---- 背景栈（引擎 draw_scrolled_bg 规则，逐字核对过 v6391 源码）----
    def vw(self):
        """游戏画面宽（video.txt 的 video 模式，不是写死的 320）。"""
        return float(self.panel.video_size()[0])

    def vh(self):
        """游戏画面高（video.txt 的 video 模式，不是写死的 240）。"""
        return float(self.panel.video_size()[1])

    def _cam(self):
        """当前假设的游戏摄像机位置 (x, z) —— 视差层位置的基准。

        - 画面框显示时 = 画面框位置（框里看到的和游戏一致）
        - 屏幕预览模式 = 当前那一屏的 x（z 摄像机在横向关卡里恒为 0）
        - 全景模式开「视差跟随」= 当前视野位置：拖动画布时 background
          按 ratio 半速跟着动、panel 钉死在关卡空间，一眼看出不同速
          （关掉则恒为关卡起点 (0, 0)，两层都钉住）
        """
        if self.show_viewbox:
            return self.vb_value()
        if self.mode == "screen":
            return (self.scroll_x, 0.0)
        if self.para_follow:
            # fit() 把 scroll_z 设成 -10，这里补回来使基准仍是关卡原点
            return (self.scroll_x, self.scroll_z + 10.0)
        return (0.0, 0.0)

    def _draw_bg_stack(self, p):
        """背景 / bglayer / layer / fglayer / panel / frontpanel 全套。

        引擎公式（draw_scrolled_bg）：层的屏幕位置
        x = offset.x - camx*(1-xratio)，z = offset.z - camz*(1-zratio)，
        换算到关卡画布坐标就是 **offset + ratio*camera**（panel 的
        ratio=0 → 钉在关卡空间；background 缺省 0.5 → 半速视差；
        frontpanel -0.4 → 比摄像机还快的前景）。瓦片 = 图宽+spacing，
        repeat<0 = 无限平铺（上下 / 左右都铺满），否则只往右 / 往下铺
        repeat 张。
        """
        d = self.doc
        if d is None:
            return
        zmin, zmax, _bgh = d.z_range()
        camx, camz = self._cam()
        panel_z = float(zmin) - 50.0      # 引擎 PANEL_Z = PLAYER_MIN_Z - 50
        infos = d.layer_infos(zmax)
        opacity = 0.9 if self.mode == "map" else 1.0
        # panel 之下的：background / bglayer / 低 z 的 layer
        for it in infos:
            if it["sortz"] < panel_z:
                # background / bglayer 也抠色表第 1 色（和 panel 一样），
                # 不然底图会糊成一整块纯色挡住 panel。很多 mod 拿
                # bglayer 当 background 用，两者必须同样处理（4.16-138）。
                im = self.img(it["path"], force_alpha=bool(it["transbg"])
                              or it["kind"] in ("background", "bglayer"))
                self._draw_layer_tiles(p, im, it, camx, camz, opacity)
        self._draw_panels(p)
        # panel 之上：fglayer / 高 z 的 layer（引擎里它们排在实体前后之间，
        # 编辑器里画在 panel 之上、生成物之下，已经是够贴近的近似）
        for it in infos:
            if it["sortz"] >= panel_z:
                im = self.img(it["path"], force_alpha=bool(it["transbg"]))
                self._draw_layer_tiles(p, im, it, camx, camz, 0.85)
        self._draw_frontpanels(p, camx, camz)

    def _draw_layer_tiles(self, p, im, it, camx, camz, opacity=1.0):
        """按引擎公式平铺一张图层图（it = layer_infos 的一项）。"""
        if im is None or im.width() < 1 or im.height() < 1:
            return
        z = self.zoom
        tw = (im.width() + it["xs"]) * z
        th = (im.height() + it["zs"]) * z
        if tw < 1 or th < 1:
            return
        xr, zr = it["xr"], it["zr"]
        # 4.16-138 background **和 bglayer** 都是「全屏背景层」：视差只
        # 留在卷轴方向上，另一根轴必须与拖动同速（ratio=0 ⇒ 钉在关卡
        # 空间、随 scroll 一起走），不能是缺省的 0.5 半速。
        # 以前只给 background 做了这个收轴：横向卷轴时 bglayer 的 zr=0.5
        # 让它在竖直方向半速、甚至 ratio=1 时整张钉死在屏幕上，表现就是
        # 用户报的「完全静止或几乎不动 / 竖直方向不随拖动跟着走」。
        if it["kind"] in ("background", "bglayer"):
            _sd, vert = self.doc.scroll_dir()
            if vert:
                xr = 0.0          # 纵向卷轴：横向同速
            else:
                zr = 0.0          # 横向卷轴：纵向同速
        A = self.sx(it["xoff"] + xr * camx)
        B = self.sy(it["zoff"] + zr * camz)
        W, H = float(self.width()), float(self.height())
        iw, ih = im.width() * z, im.height() * z
        # 全屏背景层永远铺满整个画布（拖到远处也不会缺一块）。
        # bglayer 也算：以前它只铺「摄像机那一屏高」，拖远了看着就像
        # 背景钉在屏幕上不动（4.16-138）。其它层照旧按 xrep / zrep 排。
        full = it["kind"] in ("background", "bglayer")
        if it["xrep"] < 0 or full:
            k0 = int((0.0 - A) // tw) - 1
            k1 = int((W - A) // tw) + 1
        else:
            k0, k1 = 0, it["xrep"] - 1
        if k1 < k0:
            return
        old = p.opacity()
        if opacity < 1.0:
            p.setOpacity(opacity)
        for k in range(k0, k1 + 1):
            x = A + k * tw
            if x + iw < 0 or x > W:
                continue
            # 纵向：无限 → 铺满**一屏**（引擎把 offset 预移 20000 张再
            # 取模，屏幕内纵向无限平铺，但屏外永远看不到 → 画布上也只
            # 铺 [摄像机z, 摄像机z+屏高] 这段，免得整个画布被重复图淹没）；
            # 有限 → 只往下铺 zrep 张；background 则铺满整个画布高
            if full:
                m0 = int((0.0 - B) // th) - 1
                m1 = int((H - B) // th) + 1
            elif it["zrep"] < 0:
                band0 = self.sy(camz)
                band1 = self.sy(camz + self.vh())
                m0 = int((band0 - B) // th) - 1
                m1 = int((band1 - B) // th) + 1
            else:
                m0, m1 = 0, it["zrep"] - 1
            for m in range(m0, m1 + 1):
                y = B + m * th
                if y + ih < 0 or y > H:
                    continue
                p.drawImage(QRectF(x, y, iw, ih), im)
        if opacity < 1.0:
            p.setOpacity(old)

    def _draw_panels(self, p):
        d = self.doc
        paths = d.panel_paths()
        order = d.panel_order()
        if not paths or not order:
            return
        # 引擎：panel_width = **最后声明**那张 panel 的宽，所有 order 槽
        # 都按 panel_width*i 排（不是按各自的图宽累加）
        ims = {}
        pw = self.vw()
        for n, (_ln, rel) in enumerate(paths):
            im = self.img(rel, force_alpha=True)
            ims[n] = im
            if im is not None:
                pw = float(im.width())
        z = self.zoom
        old = p.opacity()
        if self.mode == "map":
            p.setOpacity(0.9)
        # #152：panel **唯一一份**、纵向钉屏幕（不随 scroll_z 深度滚），
        # 但可以随水平拖动左右动（x 走 sx()）。深度推进只体现在
        # background / bglayer 的视差上，不是把地面沿深度复制多份。
        # （#145 的 row * step 平铺已被用户否决，勿回退。）
        y = self.sy_ground(0.0)
        for slot, ch in enumerate(order.lower()):
            k = ord(ch) - 97
            im = ims.get(k)
            if im is None:
                continue
            # panel 也要抠 index 0：OpenBOR 里 8 位图的首色恒为透明键，
            # 关卡面板常用它标出“这里不是地面”（不抠会糊成一整块纯色）
            x = self.sx(pw * slot)
            ok = (x + im.width() * z > 0 and x < self.width())
            if self.vert():
                ok = ok and (y + im.height() * z > 0
                             and y < self.height())
            if ok:
                p.drawImage(QRectF(x, y, im.width() * z,
                                   im.height() * z), im)
        if self.mode == "map":
            p.setOpacity(old)

    def _draw_frontpanels(self, p, camx, camz):
        """frontpanel：ratio -0.4 / 1，第 i 张 offset.x = i*图宽，
        spacing = (张数-1)*图宽，横向无限平铺、纵向只画一张（顶对齐 0）。
        """
        d = self.doc
        fps = d.frontpanel_paths()
        if not fps:
            return
        # 视差只留在卷轴方向：横向卷轴纵向同速（B 本来就是 1:1 跟 camz），
        # 纵向卷轴则横向同速（x 系数用 +1 而不是引擎的 -0.4）
        _sd, vert = d.scroll_dir()
        xratio = 0.0 if vert else -0.4
        n = len(fps)
        z = self.zoom
        old = p.opacity()
        p.setOpacity(0.8 if self.mode == "map" else 1.0)
        try:
            for idx, rel in enumerate(fps):
                im = self.img(rel, force_alpha=True)
                if im is None or im.width() < 1:
                    continue
                w = float(im.width())
                iw, ih = w * z, im.height() * z
                A = self.sx(idx * w + xratio * camx)
                #B = self.sy(camz)
                B = self.sy(0.0)
                tw = (w + (n - 1) * w) * z     # 瓦片宽 = 图宽 + spacing
                if tw < 1:
                    continue
                k0 = int((0.0 - A) // tw) - 1
                k1 = int((self.width() - A) // tw) + 1
                for k in range(k0, k1 + 1):
                    x = A + k * tw
                    if x + iw < 0 or x > self.width():
                        continue
                    p.drawImage(QRectF(x, B, iw, ih), im)
        finally:
            p.setOpacity(old)

    def _draw_zband(self, p, zmin, zmax):
        # #152：竖版里 z 带相对 panel 静止，用地面层坐标（不随 scroll_z 滚）
        y0, y1 = self.sy_ground(zmin), self.sy_ground(zmax)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(120, 220, 150, 34))
        p.drawRect(QRectF(0, y0, self.width(), max(2.0, y1 - y0)))
        p.setPen(QPen(Z_BAND_COLOR, 1, Qt.DashLine))
        p.drawLine(0, int(y0), self.width(), int(y0))
        p.drawLine(0, int(y1), self.width(), int(y1))
        p.setPen(Z_BAND_COLOR)
        f = QFont(self.font())
        f.setPointSize(max(7, self.font().pointSize() - 1))
        p.setFont(f)
        p.drawText(QRectF(4, y0 - 14, 90, 13), Qt.AlignLeft | Qt.AlignVCenter,
                   f"zmin {int(zmin)}")
        p.drawText(QRectF(4, y1 + 2, 90, 13), Qt.AlignLeft | Qt.AlignVCenter,
                   f"zmax {int(zmax)}")
        p.setFont(self.font())
        # 拖动把手：两条虚线可以直接上下拖（和右下角 z 范围数值联动）
        for y in (y0, y1):
            if not (6 <= y <= self.height() - 6):
                continue
            x = self.width() - 30.0
            p.setPen(QPen(Z_BAND_COLOR, 1))
            p.setBrush(QColor(120, 220, 150, 110))
            p.drawRect(QRectF(x, y - 5, 24, 10))
            p.setPen(QColor(24, 34, 26))
            p.drawText(QRectF(x, y - 7, 24, 14), Qt.AlignCenter, "⇕")

    def _draw_grid(self, p, zmax):
        step = 320 if self.zoom < 0.35 else 160
        _sd, vert = self.doc.scroll_dir()
        if vert:
            # 纵向卷轴：粗线是**横线**（沿延伸方向，标的是 at/深度），
            # 细线是竖线（屏幕里的 x），跟横向关卡反过来
            z0 = int(self.scroll_z // step) * step
            z = z0
            while z < self.scroll_z + self.view_h() + step:
                sy = self.sy(z)
                if 0 <= sy <= self.height():
                    p.setPen(QPen(QColor(255, 255, 255, 40), 1))
                    p.drawLine(0, int(sy), self.width(), int(sy))
                    if step >= 320 or self.zoom > 0.2:
                        p.setPen(QColor(190, 196, 208))
                        p.drawText(QRectF(2, sy - 14, 60, 13),
                                   Qt.AlignLeft | Qt.AlignVCenter,
                                   str(int(z)))
                z += step
            gx = 20
            x0 = 0.0
            while x0 <= self.view_w() + gx:
                sx = self.sx(x0)
                if 0 <= sx <= self.width():
                    p.setPen(QPen(QColor(255, 255, 255, 26), 1))
                    p.drawLine(int(sx), 0, int(sx), self.height())
                x0 += gx
            return
        x0 = int(self.scroll_x // step) * step
        x = x0
        while x < self.scroll_x + self.view_w() + step:
            sx = self.sx(x)
            if 0 <= sx <= self.width():
                p.setPen(QPen(QColor(255, 255, 255, 40), 1))
                p.drawLine(int(sx), 0, int(sx),
                           self.height() - RULER_H)
                # 4.10 刻度数字不再画在顶上（会和 HUD 重合），
                # 统一交给底部标尺带 _draw_ruler 画。
            x += step
        gz = 20
        z0 = 0
        while z0 <= zmax + 60:
            sy = self.sy(z0)
            if 0 <= sy <= self.height():
                p.setPen(QPen(QColor(255, 255, 255, 26), 1))
                p.drawLine(0, int(sy), self.width(), int(sy))
            z0 += gz

    def _draw_terrain(self, p):
        d = self.doc
        try:
            ck = getattr(self.panel, "ck_terrain", None)
        except RuntimeError:
            ck = None          # 面板没走完初始化（测试夹具等）：默认画
        if ck is not None and not ck.isChecked():
            return
        for _, a in d.walls():
            self._draw_quad(p, a, WALL_COLOR)
            if self.show_wall_alt:
                self._draw_wall_alt(p, a)
        for _, a in d.holes():
            self._draw_quad(p, a, HOLE_COLOR)

    def _draw_wall_alt(self, p, a):
        """墙的 alt：把墙画成**柱体** —— 上底面 = 底面那个四边形整体抬高 alt。

        OpenBOR 的 wall 是立体的：底面四边形（x / z / 四角偏移 / depth）决定
        它站在地上的形状，alt 是垂直往上拔高的高度，用来挡住想跳上来的实体
        （站不上它的上底面）。所以这里：
        - 上底面 = 底面四点整体**往上**平移 alt（淡蓝虚线框 + 半透明填充）
        - 四个角各连一条竖线，表示柱体的四条侧棱
        上底面**只是跟着底面动**，不单独参与编辑。
        """
        if len(a) < 8:
            return
        try:
            alt = bl._i(a[7])
        except Exception:
            return
        if alt <= 0:
            return
        c = self.wall_corners(a)
        if c is None:
            return
        base = [(self.sx(x), self.sy_ground(z)) for x, z in c]
        up = alt * self.zoom                     # 高度 → 屏幕上的往上位移
        top = [(x, y - up) for x, y in base]
        # 四条侧棱
        p.setPen(QPen(QColor(150, 195, 255, 150), 1, Qt.DotLine))
        for (x0, y0), (x1, y1) in zip(base, top):
            p.drawLine(QPointF(x0, y0), QPointF(x1, y1))
        # 上底面
        poly = QPolygonF([QPointF(x, y) for x, y in top])
        p.setPen(QPen(QColor(170, 205, 255), 1, Qt.DashLine))
        p.setBrush(QColor(170, 205, 255, 44))
        p.drawPolygon(poly)
        if self.zoom > 0.12 and up > 6:
            r = poly.boundingRect()
            p.setPen(QColor(200, 224, 255))
            p.drawText(QRectF(r.center().x() - 34, r.center().y() - 7, 68, 14),
                       Qt.AlignCenter, f"顶面 alt {alt}")

    def _draw_quad(self, p, a, color):
        pts = self._wall_pts(a)
        if pts is None:
            return
        p.setPen(QPen(color, 2))
        p.setBrush(QColor(color.red(), color.green(), color.blue(), 60))
        p.drawPolygon(QPolygonF(pts))

    # ---- wall 的几何与命中 ----
    @staticmethod
    def wall_corners(a):
        """wall 参数 → 四个角的**关卡坐标** [(TL, TR, BR, BL)]；缺参数 None。

        手册：wall x z ul ll ur lr depth —— 上边的 z = zpos - depth，
        四个偏移值是各角离 xpos 的水平距离。
        """
        if len(a) < 7:
            return None
        x, z = bl._f(a[0]), bl._f(a[1])
        ul, ll, ur, lr = (bl._f(a[2]), bl._f(a[3]), bl._f(a[4]), bl._f(a[5]))
        dep = bl._f(a[6])
        return [(x + ul, z - dep), (x + ur, z - dep),
                (x + lr, z), (x + ll, z)]

    def _wall_pts(self, a):
        c = self.wall_corners(a)
        if c is None:
            return None
        return [QPointF(self.sx(x), self.sy_ground(z)) for x, z in c]

    def wall_at(self, pos):
        """鼠标落在哪个 wall 上（返回它的**行号**；面积小的优先，嵌套的选里面那个）。"""
        d = self.doc
        if d is None or not self._terrain_on():
            return None
        best, best_area = None, 1e18
        for idx, a in d.walls():
            pts = self._wall_pts(a)
            if pts is None:
                continue
            if QPolygonF(pts).containsPoint(QPointF(pos), Qt.WindingFill):
                xs = [q.x() for q in pts]
                ys = [q.y() for q in pts]
                area = (max(xs) - min(xs) + 1) * (max(ys) - min(ys) + 1)
                if area < best_area:
                    best_area, best = area, idx
        return best

    # 把手编号：0=左上 1=右上 2=右下 3=左下 4=底边中点（整体移动）
    def wall_handles(self, idx):
        """[(把手号, 屏幕 QPointF)]；没选中或图坏了返回 []。"""
        d = self.doc
        if d is None or idx is None:
            return []
        for i, a in d.walls():
            if i == idx:
                c = self.wall_corners(a)
                if c is None:
                    return []
                pts = [QPointF(self.sx(x), self.sy_ground(z)) for x, z in c]
                mid = QPointF((pts[2].x() + pts[3].x()) / 2.0,
                              pts[2].y())            # 底边中点
                return list(enumerate(pts)) + [(4, mid)]
        return []

    def wall_handle_at(self, pos, tol=8):
        """鼠标落在选中 wall 的哪个把手上；返回 (行号, 把手号) 或 None。"""
        if self.wall_sel is None:
            return None
        for hid, q in self.wall_handles(self.wall_sel):
            if abs(pos.x() - q.x()) <= tol and abs(pos.y() - q.y()) <= tol:
                return self.wall_sel, hid
        return None

    def _terrain_on(self):
        ck = getattr(self.panel, "ck_terrain", None)
        return ck is None or ck.isChecked()

    def _draw_wall_sel(self, p):
        """选中的 wall：加亮描边 + 5 个把手（四角各一个 + 底边中点一个整体拖）。"""
        if self.wall_sel is None or not self._terrain_on():
            return
        d = self.doc
        for idx, a in d.walls():
            if idx != self.wall_sel:
                continue
            pts = self._wall_pts(a)
            if pts is None:
                return
            p.setPen(QPen(QColor(255, 255, 255), 1, Qt.DashLine))
            p.setBrush(Qt.NoBrush)
            p.drawPolygon(QPolygonF(pts))
            p.setPen(QPen(WALL_COLOR.lighter(140), 3))
            p.drawPolygon(QPolygonF(pts))
            for hid, q in self.wall_handles(idx):
                r = QRectF(q.x() - 5, q.y() - 5, 10, 10)
                p.setPen(QPen(QColor(30, 32, 38), 1))
                p.setBrush(QColor(255, 255, 255) if hid == 4
                           else WALL_COLOR.lighter(130))
                p.drawRect(r)
            # 把手图例
            p.setPen(QColor(190, 215, 255))
            b = pts[2]      # 右下角下方放说明
            p.drawText(QRectF(b.x() + 8, b.y() + 2, 260, 15),
                       Qt.AlignLeft | Qt.AlignVCenter,
                       "拖角改形状 · 拖底边中点整体移动")
            return

    def _draw_wall_preview(self, p):
        """画墙模式的拖拽预览（虚线矩形）。"""
        if self.wall_preview is None:
            return
        x0, z0, x1, z1 = self.wall_preview
        a = QPointF(self.sx(min(x0, x1)), self.sy_ground(min(z0, z1)))
        b = QPointF(self.sx(max(x0, x1)), self.sy_ground(max(z0, z1)))
        p.setPen(QPen(WALL_COLOR.lighter(140), 2, Qt.DashLine))
        p.setBrush(QColor(WALL_COLOR.red(), WALL_COLOR.green(),
                          WALL_COLOR.blue(), 50))
        p.drawRect(QRectF(a, b))
        p.setPen(QColor(190, 215, 255))
        p.drawText(QRectF(a.x(), a.y() - 16, 220, 14),
                   Qt.AlignLeft | Qt.AlignVCenter,
                   "新墙 %d×%d" % (int(abs(x1 - x0)), int(abs(z1 - z0))))

    def _draw_viewbox(self, p):
        """游戏画面范围框：标出游戏里这一屏真正看得到的那块。

        尺寸 = video.txt 的模式（video 1 → 480×272，不是写死的 320×240）。
        框**相对背景（关卡）固定**：滚动视野它跟着背景走，只有用鼠标拖它才动；
        拖动是自由的（横向纵向都能挪），不再锁死在滚动轴上。
        """
        vx, vz = self.vb_value()
        box = QRectF(self.sx(vx), self.sy(vz),
                     self.vw() * self.zoom, self.vh() * self.zoom)
        tip = (f"游戏画面 {int(self.vw())}×{int(self.vh())}　"
               f"x {int(vx)}~{int(vx + self.vw())}　"
               f"z {int(vz)}~{int(vz + self.vh())}（拖框移动）")
        W, H = float(self.width()), float(self.height())
        # 框外压暗（上下左右四块）
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(6, 8, 12, 96))
        for r in (QRectF(0.0, 0.0, W, max(0.0, box.top())),
                  QRectF(0.0, min(H, box.bottom()), W,
                         max(0.0, H - box.bottom())),
                  QRectF(0.0, max(0.0, box.top()), max(0.0, box.left()),
                         max(0.0, box.height())),
                  QRectF(min(W, box.right()), max(0.0, box.top()), W,
                         max(0.0, box.height()))):
            p.drawRect(r)
        p.setPen(QPen(QColor(255, 255, 255, 190), 2))
        p.setBrush(Qt.NoBrush)
        p.drawRect(box)
        p.setPen(QColor(235, 240, 250))
        p.drawText(QRectF(box.left() + 4, max(2.0, box.top() + 2), 190, 14),
                   Qt.AlignLeft | Qt.AlignVCenter, tip)

    def _draw_screen_band(self, p):
        """屏幕预览：把「当前这一屏」在关卡长度上占的那一竖条标出来。

        只画左右两条竖线（宽 320 = 一屏），不再画一个把 z 也框住的方框：
        那个框会压在 zmin 上面、还会让人误以为背景该跟着它走。
        """
        x0 = self.sx(self.scroll_x)
        x1 = self.sx(self.scroll_x + self.vw())
        p.setPen(QPen(QColor(255, 255, 255, 130), 2, Qt.DashLine))
        p.setBrush(Qt.NoBrush)
        p.drawLine(int(x0), 0, int(x0), self.height())
        p.drawLine(int(x1), 0, int(x1), self.height())
        p.setPen(QColor(255, 255, 255, 150))
        p.drawText(QRectF(min(x0, x1) + 3, self.height() - 18, 140, 14),
                   Qt.AlignLeft | Qt.AlignVCenter,
                   f"屏 {int(self.scroll_x)}~{int(self.scroll_x + self.vw())}")

    def _draw_player(self, p, k, x, z):
        sp = QPointF(self.sx(x), self.sy(z))
        p.setPen(QPen(QColor(120, 200, 255), 2))
        p.setBrush(QColor(120, 200, 255, 70))
        p.drawEllipse(QRectF(sp.x() - 7, sp.y() - 7, 14, 14))
        p.setPen(QColor(200, 235, 255))
        p.drawText(QRectF(sp.x() - 20, sp.y() - 26, 60, 13),
                   Qt.AlignLeft | Qt.AlignVCenter, f"P{k}")

    # ---- 两种显示模式下的“画在哪 / 落在哪” ----
    def _group_x(self, i):
        """列模式：这个生成点应该画在哪条竖线上（= 它所属 group 的 at）。"""
        d = self.doc
        g = self._owner_of(i)
        if g is not None:
            return d.objects[g].at or 0
        o = d.objects[i]
        return o.at if o.at is not None else (o.abs_x or 0)

    def _group_z(self, own, fallback):
        """纵向卷轴：这一组对应的 at（深度）值，用来把行放到标尺位置。

        组对象自己写了 at 就用它；无组 / 组没写 at 时退回该 spawn 的
        at 或世界 z（abs_z），和横向卷轴的 _group_x 取法对称。
        """
        d = self.doc
        if own is not None and 0 <= own < len(d.objects) \
                and d.objects[own].at is not None:
            return float(d.objects[own].at)
        o = d.objects[fallback]
        return float(o.at if o.at is not None else (o.abs_z or 0.0))

    def _ungrouped_at(self, i, vert):
        """无组实体在按组排列里用来分桶的 at 值（没有 at 就退回世界坐标）。"""
        o = self.doc.objects[i]
        if o.at is not None:
            return float(o.at)
        return float(o.abs_z if vert else o.abs_x)

    def _gs(self):
        """当前生效的 group 过滤（下标失效了就自动取消；NOGROUP = 无组伪组）。"""
        g = self.group_sel
        if g is None:
            return None
        if g == NOGROUP:
            # 无组伪组：没有无组实体了就自动取消
            if self.doc is None or not self._ungrouped():
                self.group_sel = None
                return None
            return NOGROUP
        if self.doc is None or not (0 <= g < len(self.doc.objects)) \
                or self.doc.objects[g].cmd != "group":
            self.group_sel = None
            return None
        return g

    def _ungrouped(self):
        """无组实体的对象下标（任何 group 之前的 spawn）。"""
        if self.doc is None:
            return []
        own = dict(self.doc.group_owner())
        return [i for i, g in own.items()
                if g is None and self.doc.objects[i].cmd == "spawn"]

    def _in_group(self, i, g):
        """生成点 i 是否属于过滤组 g（g == NOGROUP 表示「无组」伪组）。"""
        own = self._owner_of(i)
        return (own is None) if g == NOGROUP else (own == g)

    def _owner_of(self, i):
        """生成点 i 属于哪个 group（对象下标）；无组返回 None。"""
        key = (id(self.doc), getattr(self.doc, "_rev", 0))
        if self._owners.get("key") != key:
            self._owners = {"key": key,
                            "map": dict(self.doc.group_owner())}
        return self._owners["map"].get(i)

    def _col_top(self):
        """按组排列：第一行应该从哪画起 —— 场景画面（zmax 线）的下方。

        实体条排在场景画面下面，正好和画面底边的位置标记（at 竖线）对上。
        """
        d = self.doc
        if d is None:
            return float(COL_TOP)
        _zmin, zmax, _bgh = d.z_range()
        return max(float(COL_TOP), self.sy(zmax) + 12.0)

    def _col_bottom(self):
        """按组排列：行区域的下缘（给底部标记条留出位置）。"""
        return max(self._col_top() + 60.0, float(self.height()) - 46.0)

    def _row_max(self):
        """行滚动能滚到最大值（内容比可视区域多出来的部分）。

        先重算一遍单元格（顺带记下**未滚动坐标**里的内容底边），
        这样不依赖“上一帧的 row_scroll 是多少”。
        """
        self._col_rows()
        if not self._col_cells:
            return 0.0
        return max(0.0, self._col_content - self._col_bottom())

    def _clamp_row_scroll(self):
        self.row_scroll = min(self._row_max(), max(0.0, self.row_scroll))

    def _focus_col_cell(self, i):
        """按组排列：把生成点 i 的单元格滚进视野（定位到**条目**上）。

        横向卷轴先按组的 at 挪 scroll_x，再按单元格的 y 挪 row_scroll；
        纵向卷轴条目 x 是固定的，只挪 row_scroll。
        """
        d = self.doc
        if d is None:
            return
        _sd, vert = d.scroll_dir()
        if not vert:
            gx = self._group_x(i)
            vw = self.view_w()
            if not (self.scroll_x + 24 <= gx <= self.scroll_x + vw - 24):
                self.scroll_x = max(0.0, gx - vw * 0.35)
        self._col_rows()
        cell = self._col_cells.get(i)
        if cell is None:
            return
        top = self._col_top()
        bot = self._col_bottom()
        if cell.top() < top:
            self.row_scroll -= (top - cell.top())
        elif cell.bottom() > bot:
            self.row_scroll += cell.bottom() - bot
        self._clamp_row_scroll()
        self.update()

    def _draw_rowscroll(self, p):
        """行滚动指示条：实体太多、一屏摆不下时出现在右缘。"""
        mx = self._row_max()
        if mx <= 0:
            return
        top, bot = self._col_top(), self._col_bottom()
        span = bot - top
        if span < 40:
            return
        th = max(24.0, span * span / (span + mx))
        y = top + (self.row_scroll / mx) * (span - th)
        p.setPen(QPen(QColor(255, 255, 255, 90), 1))
        p.setBrush(QColor(255, 255, 255, 60))
        p.drawRect(QRectF(self.width() - 9.0, y, 6.0, th))

    def _col_rows(self):
        """按组排列：[(对象下标, 屏幕 x, 屏幕 y, 组内序号)]，顺带填好
        self._col_cells（单元格矩形，画和命中判定共用）。

        横向卷轴关卡：一个组排成一**列**（上下紧挨，列对在该组的 at 竖线上）；
        纵向卷轴关卡：一个组排成一**行**（从左到右，行首对着左侧边的组标记）。
        每个单元格**以编号 / 名字为主**，帧画面裁剪缩放后只在旁边作辅助。
        行整体从 zmax 线（场景画面下缘）往下排，和底边的位置标记对应。
        """
        d = self.doc
        out = []
        self._col_ord = {}
        self._col_cells = {}
        self._col_ug_headers = []      # [(x, y, label)] 无组 at 分组的头标签
        gs = self._gs()
        _sd, vert = d.scroll_dir()
        buckets = []                       # [(key, [idx...])]，保持文件顺序
        seen = {}
        for i, o in enumerate(d.objects):
            if o.cmd != "spawn" or o.coords is None:
                continue
            if gs is not None and not self._in_group(i, gs):
                continue          # 只看某一个 group（含「无组」伪组）
            own = self._owner_of(i)
            if own is None:
                # 无组实体不再全部挤到 at=0：按各自的 at 值分桶（at 相同归一组）
                key = ("u", round(self._ungrouped_at(i, vert)))
            else:
                key = own
            if key in seen:
                buckets[seen[key]][1].append(i)
            else:
                seen[key] = len(buckets)
                buckets.append((key, [i]))
        fm = QFontMetrics(self.font())
        top = self._col_top()
        if vert:
            # 4.16-137 纵向卷轴：每组的行按该组 at 落在标尺对应的 y 上
            # （和横向卷轴按 at 排 x 对称），不再一行行紧凑叠在列表顶部。
            # 同一 at 压了多个组时在 y 上错开 lane，避免叠成一坨。
            lanes = {}
            for _own, idxs in buckets:
                if isinstance(_own, tuple) and _own[0] == "u":
                    g = float(_own[1])
                    is_ug = True
                else:
                    g = self._group_z(_own, idxs[0])
                    is_ug = False
                lane = lanes.get(round(g), 0)
                lanes[round(g)] = lane + 1
                y = max(top, self.sy(g)) + lane * (COL_ROW_H + 6) \
                    - self.row_scroll
                x = COL_SIDE + 8 - self.scroll_x * self.zoom
                if is_ug:
                    self._col_ug_headers.append(
                        (4.0, y, f"无组@at{int(round(g))}"))
                for n, i in enumerate(idxs):
                    w = self._col_cell_w(fm, i, n)
                    self._col_cells[i] = QRectF(x, y, w, COL_ROW_H)
                    out.append((i, x, y, n))
                    self._col_ord[i] = n
                    x += w + 6.0
        else:
            # 横向卷轴：一个组一列；同一 at 上的几个组横向错开
            lanes = {}
            for _own, idxs in buckets:
                gx = self._group_x(idxs[0])
                lane = lanes.get(round(gx), 0)
                lanes[round(gx)] = lane + 1
                px = self.sx(gx) + lane * (COL_SIDE + 8)
                y = top - self.row_scroll
                if isinstance(_own, tuple) and _own[0] == "u":
                    self._col_ug_headers.append(
                        (px, y - 18.0, f"无组@at{int(round(gx))}"))
                for n, i in enumerate(idxs):
                    w = self._col_cell_w(fm, i, n)
                    self._col_cells[i] = QRectF(px, y, w, COL_ROW_H)
                    out.append((i, px, y, n))
                    self._col_ord[i] = n
                    y += COL_ROW_H
        # 内容底边（未滚动坐标）：单元格屏幕底边 + row_scroll
        if self._col_cells:
            self._col_content = max(c.bottom() for c in
                                    self._col_cells.values()) + self.row_scroll
        else:
            self._col_content = 0.0
        return out

    def _col_cell_w(self, fm, i, n):
        """按组排列：一个单元格的宽 = 缩略图位 + “#n 名字”文字宽 + 内边距。"""
        o = self.doc.objects[i]
        w = THUMB_W + 8 + fm.width(f"#{n + 1} {o.name}") + 12
        return max(64.0, float(w))

    def spawn_places(self):
        """[(对象下标, 屏幕 x, 屏幕 y)]：当前显示模式下生成点画在哪（屏幕坐标）。"""
        d = self.doc
        if d is None:
            return []
        if self.layout == "col":
            return [(i, px, py) for i, px, py, _n in self._col_rows()]
        out = []
        _sd, vert = d.scroll_dir()
        for i, o in enumerate(d.objects):
            if o.cmd != "spawn" or o.coords is None:
                continue
            gs = self._gs()
            if gs is not None and not self._in_group(i, gs):
                continue          # 只看某一个 group（含「无组」伪组）
            c = o.coords
            h = c[2] if len(c) > 2 else 0.0
            if vert:
                # 纵向卷轴：横轴 = 屏幕里的 x，纵轴 = at + z（沿延伸方向铺开）
                out.append((i, self.sx(c[0]),
                            self.sy((o.abs_z or 0.0) - h)))
            else:
                out.append((i, self.sx(o.abs_x), self.sy((o.z or 0) - h)))
        return out

    def _col_order_of(self, i):
        """按组排列：这个生成点在组里排第几个（从 0 起）。"""
        if getattr(self, "_col_ord", None) is None:
            self._col_rows()
        return (self._col_ord or {}).get(i, 0)

    def _order_drag_info(self):
        """组内顺序拖拽的即时状态：(对象, 原序号, 目标序号, 同组成员)。

        拖动中不改文件，只在这里算出「松手会落到第几位」；
        目标位始终夹在同组范围内（不能借拖拽跨组）。
        """
        if not self._drag or self._drag[0] != "order" or self.doc is None:
            return None
        _, i, pstart, *rest = self._drag
        curpos = rest[0] if rest else pstart
        _sd, vert = self.doc.scroll_dir()
        dd = (curpos.x() - pstart.x()) if vert \
            else (curpos.y() - pstart.y())
        steps = int(round(dd / float(COL_ROW_H)))
        own = self._owner_of(i)
        if own is None:
            # 无组实体按 at 分桶：只和同 at 的算同组，不能跨 at 拖
            at = round(self._ungrouped_at(i, vert))
            members = [k for k in self._col_cells
                       if self._owner_of(k) is None
                       and round(self._ungrouped_at(k, vert)) == at]
        else:
            members = [k for k in self._col_cells
                       if self._owner_of(k) == own]
        members.sort(key=lambda k: self._col_ord.get(k, 0))
        if i not in members:
            return None
        cur = members.index(i)
        dst = max(0, min(len(members) - 1, cur + steps))
        return i, cur, dst, members

    def _draw_objects(self, p):
        d = self.doc
        self._mk_rows = self.marker_rows()      # 标记排布（画和命中判定共用）
        # group / wait / light 标记先画（在底层）
        for i, o in enumerate(d.objects):
            if o.cmd != "spawn":
                self._draw_marker(p, o, i)
        # 无组实体按 at 分组的标签（轴上，紫色区分于 group 标记）
        self._draw_ug_markers(p)
        if self.layout == "col":
            self._draw_col_cells(p)
            return
        for i, px, py in self.spawn_places():
            o = d.objects[i]
            if i == self.sel and o.at is not None:
                # at 位置画一条虚线，说明“滚到这里才生成”
                # （纵向卷轴是横线，横向卷轴是竖线）
                p.setPen(QPen(QColor(255, 255, 255, 70), 1, Qt.DashLine))
                if self.doc.scroll_dir()[1]:
                    p.drawLine(0, int(self.sy(o.at)), self.width(),
                               int(self.sy(o.at)))
                else:
                    p.drawLine(int(self.sx(o.at)), 0,
                               int(self.sx(o.at)), self.height())
            sp = QPointF(px, py)
            # #145 竖向卷轴不拿 zmin~zmax 判越界
            warn = (not d.scroll_dir()[1]
                    and o.z_out(*d.z_range()[:2]))
            bad = self._ent_bad(o.name)
            map_no = o.prop_int("map", 0)
            im, ox, oy, over, dms = self.panel.entity_spawn_view(
                o.name, map_no)
            if im is not None:
                k = self.zoom * 0.8
                if dms is not None and dms["on"]:
                    # idle 首帧带 drawmethod：几何变换绕 offset 点
                    # （裁剪后即 (ox, oy)），画布坐标 = sp + (T(P)-支点)*k，
                    # 和动画编辑页同一套规则（bor_dm.geometry / paint）
                    p.save()
                    p.translate(sp.x(), sp.y())
                    p.scale(k, k)
                    p.translate(-ox, -oy)
                    g = bl.geometry(dms, QPointF(ox, oy))
                    if g is not None:
                        p.setTransform(g, True)
                    bl.paint(p, im, QPointF(0.0, 0.0), 1.0, dms)
                    p.restore()
                else:
                    w = max(6.0, im.width() * k)
                    h = im.height() * (w / max(1, im.width()))
                    p.drawImage(QRectF(
                        sp.x() - w * (ox / max(1, im.width())),
                        sp.y() - h * (oy / max(1, im.height())), w, h), im)
                # 选中框 / 命中框仍用未变换的占位（变换只影响外观）
                box = QRectF(
                    sp.x() - im.width() * k * (ox / max(1, im.width())),
                    sp.y() - im.height() * k * (oy / max(1, im.height())),
                    im.width() * k, im.height() * k)
            else:
                box = QRectF(sp.x() - 7, sp.y() - 9, 14, 18)
                p.setPen(QPen(WARN_COLOR if (warn or bad) else MARK_COLOR, 1))
                p.setBrush(QColor(255, 205, 90, 90))
                p.drawRect(box)
            if warn:
                # z 跑到可走范围之外：画个醒目的虚线圈，游戏里它会浮在半空
                p.setPen(QPen(WARN_COLOR, 2, Qt.DashLine))
                p.setBrush(Qt.NoBrush)
                p.drawEllipse(box.adjusted(-7, -7, 7, 7))
            if i == self.sel:
                p.setPen(QPen(SEL_COLOR, 2))
                p.setBrush(Qt.NoBrush)
                p.drawRect(box.adjusted(-3, -3, 3, 3))
            if self.zoom > 0.12:
                p.setPen(WARN_COLOR if (warn or bad) else QColor(240, 246, 255))
                p.drawText(QRectF(box.center().x() - 70, box.bottom() + 1,
                                  180, 13),
                           Qt.AlignCenter,
                           f"{o.name}  z{int(o.z or 0)}" +
                           (f" at{o.at}" if o.at else "") +
                           (" ⚠" if warn else "") +
                           (" ⚠map 超界" if over else "") +
                           (" ⚠实体未找到" if bad else ""))

    def _ent_bad(self, name):
        """实体无效 = models.txt 三步校验没过（见 LevelPanel._entity_doc）。

        拿不到 models.txt 索引时不判断 —— 没得比对，宁可不标也不能误报。
        """
        b = getattr(self.panel, "bor", None)
        if b is None:
            return False
        models = getattr(b, "models", None)
        if not getattr(models, "entities", None):
            return False
        return self.panel._entity_doc(name) is None

    def _draw_col_cells(self, p):
        """按组排列模式的单元格：缩略图（裁剪缩小）+「#n 名字」主信息。"""
        d = self.doc
        self._col_rows()                  # 顺便刷新 _col_cells
        drag = self._order_drag_info()
        bot = self._col_bottom()
        for i, cell in self._col_cells.items():
            if cell.bottom() < 0 or cell.top() > bot:
                continue
            o = d.objects[i]
            n = self._col_ord.get(i, 0)
            sel = (i == self.sel)
            bad = self._ent_bad(o.name)
            dragging = drag is not None and i == drag[0]
            if dragging:
                # 原位留下一个淡影子：告诉用户“它从这里被拿起来了”
                p.setPen(QPen(QColor(255, 214, 74), 2, Qt.DashLine))
                p.setBrush(QColor(255, 214, 74, 35))
            else:
                p.setPen(QPen(SEL_COLOR if sel else QColor(255, 255, 255, 60),
                              2 if sel else 1))
                p.setBrush(QColor(92, 64, 44, 170) if sel
                           else QColor(58, 64, 76, 150))
            p.drawRect(cell)
            # 缩略图：裁过背景色的 idle 帧，缩进 THUMB_W×THUMB_H
            map_no = o.prop_int("map", 0)
            im, _ox, _oy, over = self.panel.entity_thumb(o.name, map_no)
            if im is not None:
                k = min(THUMB_W / max(1, im.width()),
                        THUMB_H / max(1, im.height()))
                w, h = im.width() * k, im.height() * k
                p.drawImage(QRectF(cell.x() + 3 + (THUMB_W - w) / 2,
                                   cell.y() + (COL_ROW_H - h) / 2, w, h), im)
            else:
                p.setPen(QPen(WARN_COLOR if bad else MARK_COLOR, 1))
                p.setBrush(QColor(255, 205, 90, 90))
                p.drawRect(QRectF(cell.x() + 15, cell.y() + 8, 24,
                                  COL_ROW_H - 16))
            txt = f"#{n + 1} {o.name}"
            if over:
                txt += " ⚠map 超界"
            if bad:
                txt += " ⚠实体未找到"
            p.setPen(WARN_COLOR if (over or bad) else QColor(240, 246, 255))
            p.drawText(QRectF(cell.x() + THUMB_W + 8, cell.y(),
                              cell.width() - THUMB_W - 10, COL_ROW_H),
                       Qt.AlignLeft | Qt.AlignVCenter, txt)

        # 无组实体按 at 分组的头标签（不是 group，只是一个提示性标记）
        for hx, hy, lab in self._col_ug_headers:
            p.setPen(QColor(200, 180, 255))
            p.drawText(QRectF(hx, hy, COL_SIDE - 8, 16),
                       Qt.AlignLeft | Qt.AlignVCenter, lab)

        if drag is not None:
            # 目标位：亮色半透明“落点” + 一条插入线 + #旧 → #新。
            i, cur, dst, members = drag
            src = self._col_cells.get(i)
            tgt = self._col_cells.get(members[dst])
            if src is not None and tgt is not None:
                ghost = QRectF(tgt)
                p.setPen(QPen(QColor(255, 214, 74), 2))
                p.setBrush(QColor(255, 214, 74, 55))
                p.drawRect(ghost)
                _sd, vert = d.scroll_dir()
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(255, 255, 255, 220))
                if vert:     # 纵向卷轴：一行内左右挪
                    x = ghost.left() if dst <= cur else ghost.right()
                    p.drawRect(QRectF(x - 2, ghost.top() - 2, 4,
                                      ghost.height() + 4))
                else:        # 横向卷轴：一列内上下挪
                    y = ghost.top() if dst <= cur else ghost.bottom()
                    p.drawRect(QRectF(ghost.left() - 2, y - 2,
                                      ghost.width() + 4, 4))
                p.setPen(QColor(255, 244, 180))
                p.drawText(QRectF(ghost.left(), ghost.top() - 17,
                                  ghost.width(), 15),
                           Qt.AlignCenter, f"#{cur + 1} → #{dst + 1}")

    # ---- group / wait / light 标记 ----
    def _draw_ug_markers(self, p):
        """无组实体按 at 分组的标签（轴上，紫色区分于 group 标记）。"""
        d = self.doc
        if d is None:
            return
        _sd, vert = d.scroll_dir()
        buckets = {}
        for i, o in enumerate(d.objects):
            if o.cmd != "spawn" or o.coords is None:
                continue
            if self._owner_of(i) is not None:
                continue
            at = int(round(self._ungrouped_at(i, vert)))
            buckets[at] = buckets.get(at, 0) + 1
        col = QColor(200, 180, 255)
        for at in sorted(buckets):
            n = buckets[at]
            txt = f"无组@at{at}（{n}）"
            fm = p.fontMetrics()
            w = min(150, fm.width(txt) + 10)
            if vert:
                sy = self.sy(at)
                if not (-60 <= sy <= self.height() + 60):
                    continue
                box = QRectF(self.width() - w - 4, sy - 8, w, 16)
            else:
                sx = self.sx(at)
                if not (-w <= sx <= self.width() + w):
                    continue
                box = QRectF(sx - w - 4, self.height() - RULER_H - 24, w, 16)
            p.setPen(Qt.NoPen)
            p.setBrush(col)
            p.drawRect(box)
            p.setPen(QPen(col.darker(110), 1))
            p.setBrush(Qt.NoBrush)
            p.drawRect(box)
            p.setPen(QColor(255, 255, 255))
            p.drawText(box, Qt.AlignCenter, txt)

    def marker_rows(self):
        """{at: [对象下标]}：同一个 at 上的标记，按 group → wait → 其它排。

        同一个位置常常同时有 group 和 wait，甚至连着好几个 group，
        所以这里先把它们归堆，再从上往下错开画，免得叠成一坨。
        """
        d = self.doc
        buckets = {}
        for i, o in enumerate(d.objects):
            if o.cmd == "spawn" or o.at is None:
                continue
            buckets.setdefault(int(round(o.at)), []).append(i)
        for k in buckets:
            buckets[k].sort(key=lambda i: (
                {"group": 0, "wait": 1}.get(d.objects[i].cmd, 2), i))
        return buckets

    def _marker_geom(self, at, row, n):
        """标记画的屏幕坐标：同一堆里从上往下排，最下面那个贴着底边。"""
        y_base = self.height() - RULER_H - 10 - (n - 1) * 17
        y_base = max(56, y_base)      # 别顶到左上角 HUD
        return y_base + row * 17

    def _side_markers(self):
        """纵向卷轴 + 按组排列时的**侧边**标记栏：[对象下标]（按文件顺序）。

        纵向关卡里标记的 at 是深度值，画在横轴上没意义，所以挪到左边成一列。
        """
        d = self.doc
        return [i for i, o in enumerate(d.objects)
                if o.cmd != "spawn"]

    def _side_geom(self, k):
        """侧边栏第 k 条的矩形。"""
        return QRectF(4, self._col_top() + k * 22 - self.row_scroll,
                      COL_SIDE - 8, 20)

    def _vmarker_geom(self, at, row):
        """纵向卷轴 + **实际位置**：标记条贴在左边，纵向跟着 at 走。

        同一个 at 上有好几个标记（group + wait…）时从上往下错开 17px。
        """
        return self.sy(at) + row * 17

    def _group_mark(self, o, i):
        """group 标记的文字（带组号）与「首参数 ≠ 实际实体数」警告。"""
        txt = f"G{self.doc.group_no(i) + 1} {o.group_label}"
        warn = False
        if o.cmd == "group":
            n = len(self.doc.group_members(i))
            mn = bl._i(o.args[0]) if o.args else 0
            txt += f"（实 {n}）"
            if o.args and mn != n:
                txt += f"⚠min{mn}≠{n}"
                warn = True
        return txt, warn

    def _marker_text(self, o, i):
        """标签上画的文字（绘制与命中判定共用，保证宽度一致）。"""
        if o.cmd == "group":
            txt = self._group_mark(o, i)[0]
        else:
            txt = o.title if len(o.title) < 14 else o.cmd
        # 4.10 拖动中把当前 at 数字直接标在标签上，跟着拖动实时更新
        if self._drag and self._drag[0] == "marker" \
                and self._drag[1] == i and o.at is not None:
            txt = f"{txt} @at {int(round(o.at))}"
        return txt

    def _draw_marker(self, p, o, i):
        selg = (o.cmd == "group" and i == self._gs())
        col = {"group": QColor(180, 160, 255), "wait": QColor(255, 160, 90),
               "light": QColor(255, 240, 140)}.get(o.cmd,
                                                   QColor(150, 160, 175))
        if selg:
            # 当前只看这一个组：轴上那一格要一眼就看见——亮金底 + 白粗边
            col = SEL_GROUP_COLOR
        gw = self._group_mark(o, i)[1] if o.cmd == "group" else False
        txt = self._marker_text(o, i)
        _sd, vert = self.doc.scroll_dir()
        # 4.16-137 纵向卷轴的按组排列不再用「左侧边栏按文件顺序紧凑排」：
        # 那样所有组挤在列表顶部、完全对不上标尺里的 at。现在和 pos 模式
        # 一样，标记按 sy(at) 贴横线；实体列表行也按 at 落在同一高度。
        # _side_markers() / _side_geom() 保留但不再参与绘制与命中。
        if o.at is None:
            return
        if vert:
            # 纵向卷轴的**实际位置**：at 画成一条**横线**（卷到这里才生成），
            # 标记条贴左边、纵向跟着 at 走（同横向关卡的竖线对称）
            sy = self.sy(o.at)
            if not (-60 <= sy <= self.height() + 60):
                return
            idxs = self._mk_rows.get(int(round(o.at)), [])
            try:
                row = idxs.index(i)
            except ValueError:
                row = 0
            dy = 7 if o.cmd == "wait" else 0
            if row == 0:
                p.setPen(QPen(col, 4 if selg else 2))
                p.drawLine(4, int(sy) + dy, self.width() - 8, int(sy) + dy)
            fm = p.fontMetrics()
            w = min(170, fm.width(txt) + 10)
            box = QRectF(4, sy + dy - 8 + row * 17, w, 16)
            p.setPen(Qt.NoPen)
            p.setBrush(col)
            p.drawRect(box)
            p.setPen(QPen(SEL_GROUP_EDGE if selg else
                          (WARN_COLOR if gw else col.darker(110)),
                          3 if selg else (2 if gw else 1)))
            p.setBrush(Qt.NoBrush)
            p.drawRect(box)
            if selg:
                p.setPen(QPen(SEL_GROUP_EDGE, 2))
                p.drawRect(box.adjusted(-2, -2, 2, 2))
            fnt = p.font()
            fnt.setBold(True)
            p.setFont(fnt)
            p.setPen(WARN_COLOR if gw else QColor(15, 17, 22))
            p.drawText(box.adjusted(2, 0, -2, 0),
                       Qt.AlignLeft | Qt.AlignVCenter, txt)
            fnt.setBold(False)
            p.setFont(fnt)
            return
        sx = self.sx(o.at)
        if not (-60 <= sx <= self.width() + 60):
            return
        buckets = self._mk_rows
        idxs = buckets.get(int(round(o.at)), [])
        n = len(idxs)
        try:
            row = idxs.index(i)
        except ValueError:
            row = 0
        y = self._marker_geom(o.at, row, n)
        # wait 稍微往右挪一点，和同一位置的 group 错开
        dx = 7 if o.cmd == "wait" else 0
        # 竖线：从最上面那个标记一直画到底边
        if row == 0:
            p.setPen(QPen(col, 4 if selg else 2))
            p.drawLine(int(sx), int(y) - 6, int(sx),
                       self.height() - RULER_H - 2)
        fm = p.fontMetrics()
        w = min(170, fm.width(txt) + 10)
        box = QRectF(sx + dx - 3, y - 8, w, 16)
        p.setPen(Qt.NoPen)
        # 底色不透明 + 深色加粗字：背景再花也看得清
        p.setBrush(col)
        p.drawRect(box)
        p.setPen(QPen(SEL_GROUP_EDGE if selg else
                      (WARN_COLOR if gw else col.darker(110)),
                      3 if selg else (2 if gw else 1)))
        p.setBrush(Qt.NoBrush)
        p.drawRect(box)
        if selg:                     # 亮色外框：选中哪个组一眼就看到
            p.setPen(QPen(SEL_GROUP_EDGE, 2))
            p.drawRect(box.adjusted(-2, -2, 2, 2))
        fnt = p.font()
        fnt.setBold(True)
        p.setFont(fnt)
        p.setPen(WARN_COLOR if gw else QColor(15, 17, 22))
        p.drawText(box.adjusted(2, 0, -2, 0), Qt.AlignLeft | Qt.AlignVCenter,
                   txt)
        fnt.setBold(False)
        p.setFont(fnt)

    def _hud_lines(self, zmin, zmax):
        """左上角显示的行（只留关键信息 + 必要的警告）。"""
        d = self.doc
        sd, vert = d.scroll_dir()
        # 纵向卷轴“长度”说的是沿深度延伸的总长（at 堆出来的），
        # 不是 panel 图宽累加
        L = d.travel_length(self.vh()) if vert \
            else d.length(self.panel.root_dirs)
        way = "实际位置" if self.layout == "pos" else "按组排列"
        lines = [f"{os.path.basename(d.path or '')}　"
                 f"{'深度' if vert else '长度'} {int(L)}　"
                 f"z {int(zmin)}~{int(zmax)}　缩放 {self.zoom:.2f}×　"
                 f"{'全景' if self.mode == 'map' else '屏幕预览'}　"
                 f"显示：{way}　卷轴：{d.scroll_arrow()} {sd}"
                 f"（{'纵向' if vert else '横向'}）"]
        bad = d.out_of_band()
        # #145 竖向卷轴里 zmin~zmax 是随上下滚动的「这一屏」可走范围，
        # 拿它判某个实体是否越界没有意义；按组排列同理只是排版。
        if bad and self.layout != "col" and not vert:
            lines.append(f"⚠ {len(bad)} 个生成点的 z 在 "
                         f"{int(zmin)}~{int(zmax)} 之外（游戏里会浮空/贴顶）")
        gs = self._gs()
        if gs is not None:
            lab = ("无组（开头没归组的实体）" if gs == NOGROUP
                   else f"G{d.group_no(gs) + 1} {d.objects[gs].group_label}")
            lines.append(f"只看 {lab}　（按画布下方「显示全部」恢复）")
        return lines

    def _draw_hud(self, p, zmin, zmax):
        for i, t in enumerate(self._hud_lines(zmin, zmax)):
            p.drawText(QRectF(6, 4 + i * 15, self.width() - 12, 15),
                       Qt.AlignLeft | Qt.AlignVCenter, t)

    # ---- 交互 ----
    def marker_at(self, pos, tol=14):
        """鼠标落在哪个**生成点**上（返回对象下标）。"""
        d = self.doc
        if d is None:
            return None
        if self.layout == "col":
            if not self._col_cells:
                self._col_rows()
            for i, cell in self._col_cells.items():
                if cell.adjusted(-2, -2, 2, 2).contains(QPointF(pos)):
                    return i
            return None
        best, bd = None, 1e9
        for i, px, py in self.spawn_places():
            o = d.objects[i]
            if abs(pos.x() - px) > tol + 6:
                continue
            im, _ox, _oy, _over = self.panel.entity_thumb(o.name)
            h = 26 if im is None else im.height() * self.zoom * 0.8
            if not (-h - tol <= pos.y() - py <= tol):
                continue
            dd = (pos.x() - px) ** 2 + (pos.y() - py) ** 2
            if dd < bd:
                bd, best = dd, i
        return best

    def group_bar_at(self, pos):
        """鼠标落在哪个 group / wait 标记条上（返回对象下标）。"""
        d = self.doc
        if d is None:
            return None
        _sd, vert = d.scroll_dir()
        # 4.16-137 纵向卷轴（pos / col 一律）按 at 贴横线命中，
        # 不再有「侧边栏按文件顺序紧凑排」那套分支。
        if vert:
            # 纵向卷轴：标记条贴在左边，纵向对着 at
            for at, idxs in (self._mk_rows or {}).items():
                for row, i in enumerate(idxs):
                    o = d.objects[i]
                    dy = 7 if o.cmd == "wait" else 0
                    top = self._vmarker_geom(at, row) + dy - 8
                    if 0 <= pos.y() - top <= 16 and 0 <= pos.x() - 4 <= 170:
                        return i
            return None
        # 4.10 用标签**绘制时的真实宽度**判定命中，别用固定 170：
        # 缩小时相邻标签的 x 间距可能不到 170，固定宽度会把点击误判到
        # 左边那个标签上。重叠时取 x 起点最靠右的那个（＝后画、盖在上面的）。
        best, best_x = None, -1e18
        fm = QFontMetrics(self.font())
        for at, idxs in (self._mk_rows or {}).items():
            sx = self.sx(at)
            n = len(idxs)
            for row, i in enumerate(idxs):
                o = d.objects[i]
                dx = 7 if o.cmd == "wait" else 0
                y = self._marker_geom(at, row, n)
                if not (0 <= pos.y() - (y - 8) <= 16):
                    continue
                x0 = sx + dx - 3
                w = min(170, fm.width(self._marker_text(o, i)) + 10)
                if x0 - 1 <= pos.x() <= x0 + w + 2 and x0 > best_x:
                    best_x, best = x0, i
        return best

    def zline_at(self, pos, tol=5):
        """鼠标是不是落在 zmin / zmax 虚线上（可拖动改 z 范围）。"""
        d = self.doc
        if d is None:
            return None
        zmin, zmax, _ = d.z_range()
        for z, which in ((zmax, "max"), (zmin, "min")):
            if abs(pos.y() - self.sy_ground(z)) <= tol:
                return which
        return None

    def vb_range(self):
        """画面框允许的滑动范围（关卡坐标）：((x下限, x上限), (z下限, z上限))。

        横向卷轴：沿 x 展开（关卡长度），z 只在一份背景高度内微调。
        纵向卷轴（#152）：关卡沿**深度 z** 延伸；画面框左右移动范围
        由「一份背景宽度」决定（和横版的「一份背景高度」对称），
        不是随便给一屏宽 —— 那样框加背景会覆盖两份宽度。
        """
        d = self.doc
        vw, vh = self.vw(), self.vh()
        _sd, vert = d.scroll_dir()
        if vert:
            L = d.travel_length(vh)
            bgw, _bgh = self.bg_size()
            return ((0.0, max(0.0, bgw - vw)),
                    (0.0, max(0.0, L - vh)))
        L = max(vw, d.length(self.panel.root_dirs))
        zmin, zmax, bgh = d.z_range()
        hi = max(float(zmax), float(bgh), vh)
        # #155：横版画面框往下不能越过 zmax 线。框底一旦越过 zmax，
        # zmax 线就落到画面框内部了 —— 这时不该再往下走（游戏里可走
        # 带的下边界不能滚出画面）。等价于约束 z + vh <= zmax，
        # 即在原来的「一份背景高度」范围上再取一个更小的上限。
        zhi = min(max(0.0, hi - vh), max(0.0, float(zmax) - vh))
        # 上界：画面框底边不能高于 zmin（z + vh >= zmin），否则框整个
        # 跑到可走区域上面去了
        zlo = max(0.0, float(zmin) - vh)
        return ((0.0, max(0.0, L - vw)), (zlo, zhi))

    def vb_value(self):
        """画面框当前位置 (x, z)（没拖过就停在关卡起点）。"""
        if self.vb_pos is not None:
            return self.vb_pos
        (xlo, _xhi), (zlo, _zhi) = self.vb_range()
        return (xlo, zlo)

    def vbox_at(self, pos):
        """鼠标是否落在画面框上（框边 6px 内算“框边”，内部算“框内”）。"""
        if not self.show_viewbox or self.doc is None:
            return None
        vx, vz = self.vb_value()
        box = QRectF(self.sx(vx), self.sy(vz),
                     self.vw() * self.zoom, self.vh() * self.zoom)
        q = QPointF(pos)
        edge = box.adjusted(-6, -6, 6, 6)
        inner = box.adjusted(6, 6, -6, -6)
        if edge.contains(q) and not inner.contains(q):
            return "edge"
        if box.contains(q):
            return "in"
        return None

    def keyPressEvent(self, e):
        """画布拿到焦点时，快捷键仍交给关卡面板统一处理。"""
        self.panel.keyPressEvent(e)

    def mousePressEvent(self, e):
        self.setFocus()
        if e.button() == Qt.MidButton:
            self._middle_add(e.pos())     # 中键：竖线 + 加 wait / group 菜单
            return
        if e.button() != Qt.LeftButton:
            return
        # 建立鼠标抓取：拖画面框 / 实体 / 墙时，move / release 都直接送
        # 到画布。没有它，HUD 叠层把按下透传过来后，释放事件会落回
        # 叠层，画布的 _drag 永远清不掉 → 松开鼠标还在拖、小手不消失。
        e.accept()
        # 先试试是不是点在 group / wait 等标记条上
        g = self.group_bar_at(e.pos())
        if g is not None:
            d = self.doc
            o = d.objects[g]
            _sd, vert = d.scroll_dir()
            if o.cmd == "group":
                self.panel.select_group(g)
            else:
                # 4.10 wait / light / shadowopacity 等基于 at 的标签也能被选中
                self.panel.select_marker(g)
            # 4.10 所有标签都能沿卷轴方向拖动，改的就是 at（带吸附）。
            # 4.16-137 纵向卷轴按组排列也改成按 at 贴线，同样可以拖动。
            if o.at is not None:
                others = [x.at for k, x in enumerate(d.objects)
                          if k != g and x.cmd != "spawn"
                          and x.at is not None]
                self.panel._snapshot()
                self._drag = ("marker", g, e.pos(), float(o.at),
                              others, vert)
                self.setCursor(Qt.ClosedHandCursor)
            return
        # 选中墙的把手：拖角改形状 / 拖底边中点整体移动
        h = self.wall_handle_at(e.pos())
        if h is not None:
            idx, hid = h
            args = self.panel.wall_args(idx)
            if args:
                self.panel._snapshot()
                self._drag = ("wall_h", idx, hid,
                              self.to_level_ground(e.pos()), args)
                return
        i = self.marker_at(e.pos())
        if i is not None:
            self.sel = i
            self.panel.select_wall(None)      # 生成点和墙二选一
            self.panel.select_object(i, from_canvas=True)
            o = self.doc.objects[i]
            if self.layout == "col":
                # 按组排列：顺着排布方向拖 = 改同组里的生成顺序（松手才落盘）
                self._drag = ("order", i, e.pos(), e.pos())
                self.setCursor(Qt.ClosedHandCursor)
                self.update()
                return
            c = o.coords or (0.0, 0.0, 0.0)
            # 记下按下时的位置**和**实体原本的 coords：拖动按“位移”算，
            # 这样点在脑袋上也不会让实体先跳一大截
            self.panel._snapshot()
            self._drag = ("obj", i, self.to_level(e.pos()), e.pos(),
                          (c[0], c[1] if len(c) > 1 else 0.0))
            self.update()
            return
        # 点在墙上：选中并进入“整体拖动”（像画图工具里拖一个图形）
        w = self.wall_at(e.pos())
        if w is not None:
            args = self.panel.wall_args(w)
            self.panel.select_wall(w)
            if args:
                self.panel._snapshot()
                self._drag = ("wall_move", w,
                              self.to_level_ground(e.pos()), args)
            self.update()
            return
        # 画墙模式：空白处拖出一个矩形
        if self.wall_draw:
            st = self.to_level_ground(e.pos())
            self._drag = ("wall_new", st, st)
            self.wall_preview = (st[0], st[1], st[0], st[1])
            self.update()
            return
        # zmin / zmax 虚线：直接上下拖（和右下角数值联动，松手写回）
        zl = self.zline_at(e.pos())
        if zl is not None:
            self.panel._snapshot()      # z 写的是 levels.txt，快照一起带上它
            self._drag = ("zline", zl)
            return
        # 画面框：框边（或框内空白处）拖动。
        # 默认＝框钉在屏幕上不动、世界反向卷（＝移动摄像机）；按住 Alt 才是
        # 旧模式「框动、panel 钉死」。多记一份屏幕坐标 / 滚动，供默认模式换算。
        if self.vbox_at(e.pos()):
            self._drag = ("vbox", self.to_level(e.pos()), self.vb_value(),
                          e.pos(), self.scroll_x, self.scroll_z)
            self.setCursor(Qt.ClosedHandCursor)
            return
        # 空白处：只平移视图，**不清掉 group 过滤**（要恢复请按“显示全部”）
        if self.wall_sel is not None:
            self.panel.select_wall(None)
        # 4.9 按组排列时，拖「场景画面」区域（实体列表上方）也要能上下
        # 移动画面本身：按落点决定纵向拖的是 z 还是行滚动。
        # 4.16-137 纵向卷轴的按组排列改成按 at 落在标尺位置、随 scroll_z
        # 走，所以纵向拖动一律改 scroll_z，不再用 row_scroll。
        _sd, vert = (self.doc.scroll_dir()
                     if self.doc is not None else ("right", False))
        in_scene = (vert or self.layout != "col"
                    or e.pos().y() < self._col_top())
        self._drag = ("pan", e.pos(), self.scroll_x,
                      self.scroll_z if in_scene else self.row_scroll,
                      in_scene)

    def mouseMoveEvent(self, e):
        if not self._drag:
            # 悬停反馈：把手上给改形状的十字箭头，画墙模式给十字准线
            if self.wall_handle_at(e.pos()) is not None:
                self.setCursor(Qt.SizeFDiagCursor)
            elif self.wall_draw:
                self.setCursor(Qt.CrossCursor)
            elif self.wall_at(e.pos()) is not None:
                self.setCursor(Qt.PointingHandCursor)
            elif self.zline_at(e.pos()) is not None:
                self.setCursor(Qt.SizeVerCursor)      # zmin/zmax 虚线可拖
            elif self.vbox_at(e.pos()):
                self.setCursor(Qt.OpenHandCursor)     # 画面框可拖
            else:
                self.unsetCursor()
            return
        if self._drag[0] == "marker":
            # 4.10 拖标签改 at：靠近已有标签自动吸过去；同 at 还压着别的
            # 标签时，拖不够远就先钉在原地；按住 Alt 完全无视吸附。
            _, i, start, orig, others, vert = self._drag
            delta_px = float((e.pos().y() - start.y()) if vert
                             else (e.pos().x() - start.x()))
            alt = bool(e.modifiers()
                       & (Qt.AltModifier | Qt.MetaModifier))
            z = max(0.02, self.zoom)
            target = orig + delta_px / z
            if not alt:
                peers = [a for a in others if abs(a - orig) < 0.5]
                if peers and abs(delta_px) < DETACH_PX:
                    target = orig
                else:
                    best, bd = None, SNAP_PX / z
                    for a in others:
                        dd = abs(a - target)
                        if dd < bd:
                            bd, best = dd, a
                    if best is not None:
                        target = best
            ni = self.panel.set_marker_at(i, target)
            if ni != i:
                self._drag = ("marker", ni, start, orig, others, vert)
            return
        if self._drag[0] == "pan":
            _, st, sx, sz, in_scene = self._drag
            # #145 竖向卷轴同样允许水平拖动：panel / background / 墙 /
            # z 范围都走 sx()，会一起跟着走，没有理由把横向锁死
            # （横向卷轴允许上下拖，竖向没道理不允许左右拖）。
            self.scroll_x = sx - (e.pos().x() - st.x()) / self.zoom
            if in_scene:
                self.scroll_z = sz - (e.pos().y() - st.y()) / self.zoom
            else:
                # 按组排列的列表区：纵向只滚动“行”，背景 / panel 不动
                self.row_scroll = max(0.0, sz - (e.pos().y() - st.y()))
                self._clamp_row_scroll()
            self.panel.sync_scroll()
            self.update()
            return
        if self._drag[0] == "zline":
            # #152：z 线在竖版是钉屏幕的地面层，反算也走地面层坐标系
            self.panel.drag_zline(self._drag[1],
                                  self.to_level_ground(e.pos())[1])
            return
        if self._drag[0] == "vbox":
            _tag, start, orig, pscreen, sx0, sz0 = self._drag
            (xlo, xhi), (zlo, zhi) = self.vb_range()
            if e.modifiers() & (Qt.AltModifier | Qt.MetaModifier):
                # Alt = 旧模式：框在关卡空间里动，panel 钉死。
                # #145 竖向卷轴也放开 x，两个轴都能挪。
                cur = self.to_level(e.pos())
                dvx = cur[0] - start[0]
                dvz = cur[1] - start[1]
                self.vb_pos = (min(xhi, max(xlo, orig[0] + dvx)),
                               min(zhi, max(zlo, orig[1] + dvz)))
            else:
                # 默认：框钉在屏幕上不动，世界反向卷（＝移动摄像机看世界）。
                # 用**屏幕位移**换算成关卡位移来推摄像机，再让 scroll 同步挪
                # 同样的量 —— 框屏幕位 (vb_pos - scroll)*zoom 就保持不变。
                # #146 滚动方向取鼠标拖动方向的**反向**：鼠标向左拖
                # （位移为负）→ ddx 为正 → scroll_x 增大 → 画面向右滚。
                # #145 竖向卷轴不再忽略水平位移，两轴一视同仁。
                ddx = -(e.pos().x() - pscreen.x()) / self.zoom
                ddz = -(e.pos().y() - pscreen.y()) / self.zoom
                nx = min(xhi, max(xlo, orig[0] + ddx))
                nz = min(zhi, max(zlo, orig[1] + ddz))
                self.vb_pos = (nx, nz)
                self.scroll_x = sx0 + (nx - orig[0])
                self.scroll_z = sz0 + (nz - orig[1])
                self.panel.sync_scroll()
            self.update()
            return
        if self._drag[0] == "wall_new":
            _, st, _ = self._drag
            cur = self.to_level_ground(e.pos())
            self._drag = ("wall_new", st, cur)
            self.wall_preview = (st[0], st[1], cur[0], cur[1])
            self.update()
            return
        if self._drag[0] == "order":
            # 改生成顺序：拖动中先不动文件，只画“原位阴影 + 目标落点”
            _, i, pstart, *_ = self._drag
            self._drag = ("order", i, pstart, e.pos())
            self.update()
            return
        if self._drag[0] == "wall_h":
            _, idx, hid, start, orig = self._drag
            self.panel.drag_wall_handle(idx, hid,
                                        self.to_level_ground(e.pos()),
                                        start, orig)
            self.update()
            return
        if self._drag[0] == "wall_move":
            _, idx, start, orig = self._drag
            cur = self.to_level_ground(e.pos())
            self.panel.move_wall(idx, orig,
                                 cur[0] - start[0], cur[1] - start[1])
            self.update()
            return
        _, i, start, pstart, orig = self._drag
        cur = self.to_level(e.pos())
        mods = e.modifiers()
        only_z = bool(mods & Qt.ShiftModifier)
        only_x = bool(mods & Qt.ControlModifier)
        dz = cur[1] - start[1]
        dx = cur[0] - start[0]
        # Shift = 只改 z（纵向），Ctrl = 只改水平位置
        nx = orig[0] + (0.0 if only_z else dx)
        nz = orig[1] + (0.0 if only_x else dz)
        self.panel.move_object(i, nx, nz)
        self.update()

    def mouseReleaseEvent(self, e):
        if self._drag and self._drag[0] == "marker":
            self._drag = None
            self.unsetCursor()
            self.panel.status_tip(
                "已改 at（靠近已有标签会吸附重合；按住 Alt 拖动可无视吸附）")
            self.update()
            return
        if self._drag and self._drag[0] == "order":
            _, i, pstart, *_ = self._drag
            _sd, vert = self.doc.scroll_dir()
            # 横向卷轴看纵向拖动，纵向卷轴看横向拖动；拖过一格 ≈ 挪一位
            dd = (e.pos().x() - pstart.x()) if vert \
                else (e.pos().y() - pstart.y())
            steps = int(round(dd / float(COL_ROW_H)))
            self._drag = None
            self.unsetCursor()
            if steps:
                self.panel.reorder_object(i, steps)
            self.update()
            return
        if self._drag and self._drag[0] == "zline":
            self._drag = None
            self.panel.apply_z(silent=True)       # 松手才写回 levels.txt
            return
        if self._drag and self._drag[0] == "wall_new":
            r = self.wall_preview
            self.wall_preview = None
            self._drag = None
            if r:
                self.panel.add_wall(r)
            self.update()
            return
        drag = self._drag
        self._drag = None
        self.unsetCursor()      # 拖完必清光标（画面框拖完小手立刻消失）
        if drag and drag[0] in ("wall_h", "wall_move"):
            # 拖完墙：把改动倒回右上角的关卡文本，并跳到这道墙那一行
            self.panel.wall_text_sync(drag[1])
        self.update()

    def mouseDoubleClickEvent(self, e):
        i = self.marker_at(e.pos())
        if i is not None:
            # 双击生成点：选中（视野不动），并跳到动画编辑页看它的 idle
            self.panel.select_object(i)
            d = self.doc
            if d is not None and 0 <= i < len(d.objects) \
                    and d.objects[i].cmd == "spawn":
                self.panel.jump_to_entity(d.objects[i].name)

    def _middle_add(self, pos):
        """中键：在这里竖一条参考线，选「加 wait / 加 group」。"""
        d = self.doc
        if d is None:
            return
        x, z = self.to_level(pos)
        _sd, vert = d.scroll_dir()
        at = int(round(z if vert else x))
        self._mid_line = at
        self.update()
        m = QMenu(self)
        a_wait = m.addAction(f"在此处添加 wait（at {at}）")
        a_group = m.addAction(f"在此处添加 group（at {at}）")
        act = m.exec_(QCursor.pos())
        self._mid_line = None
        if act is a_wait:
            self.panel.add_marker("wait", [], at)
        elif act is a_group:
            self.panel.add_marker("group", ["1", "1"], at)
        self.update()

    def contextMenuEvent(self, e):
        """右键：点到实体 → 复制/删除/换实体；点到 group 条 → 加实体/清空。"""
        d = self.doc
        if d is None:
            return
        i = self.marker_at(e.pos())
        if i is not None:
            self.sel = i
            self.panel.select_wall(None)
            self.panel.select_object(i, from_canvas=True)
            self.panel.spawn_menu(i, e.globalPos())
            return
        g = self.group_bar_at(e.pos())
        if g is not None and d.objects[g].cmd == "group":
            self.panel.group_menu(g, e.globalPos())

    def wheelEvent(self, e):
        d = e.angleDelta().y()
        hx = e.angleDelta().x()
        _sd, vert = (self.doc.scroll_dir()
                     if self.doc is not None else ("right", False))
        # 左右滚轮（倾斜滚轮）：横向、纵向卷轴都允许水平滚动画面
        # （#145：竖向卷轴不再锁死横向）。
        if hx:
            self.scroll_x += 40 * hx / 120.0 / max(0.05, self.zoom)
            self.panel.sync_scroll()
            self.update()
            if not d:
                return
        if not d:
            return
        mods = e.modifiers()
        if mods & Qt.ControlModifier:
            self.zoom = min(4.0, max(0.02,
                                     self.zoom * (1.2 if d > 0 else 0.83)))
        elif mods & Qt.ShiftModifier:
            if vert:
                self.scroll_z += (-40 if d > 0 else 40) / self.zoom
            else:
                self.scroll_x += (-160 if d > 0 else 160) \
                    / max(0.05, self.zoom)
            self.panel.sync_scroll()
        elif self.layout == "col" and not vert:
            # 横向卷轴按组排列：纵向滚轮动的是“行”，背景 / panel 钉住不动
            self.row_scroll = max(0.0, self.row_scroll
                                  + (-40 if d > 0 else 40))
            self._clamp_row_scroll()
        else:
            # 纵向卷轴（含按组排列）的列表按 at 排在 scroll_z 上，直接滚 z
            self.scroll_z += (-40 if d > 0 else 40) / self.zoom
        self.update()


class SetSettingsDialog(QDialog):
    """set 基本设置的键值列表：可增删改，确定后由调用方写回 levels.txt。"""

    def __init__(self, parent, set_name, settings):
        super().__init__(parent)
        self.setWindowTitle(f"修改设置 — set {set_name}")
        self.resize(460, 360)
        v = QVBoxLayout(self)
        self.tbl = QTableWidget(0, 2)
        self.tbl.setHorizontalHeaderLabels(["键", "值"])
        self.tbl.horizontalHeader().setSectionResizeMode(
            1, QHeaderView.Stretch)
        self.tbl.setEditTriggers(QAbstractItemView.DoubleClicked |
                                 QAbstractItemView.EditKeyPressed |
                                 QAbstractItemView.SelectedClicked)
        v.addWidget(self.tbl, 1)
        for cmd, (_li, args) in sorted(settings.items(),
                                       key=lambda kv: bl.ci_key(kv[0])):
            r = self.tbl.rowCount()
            self.tbl.insertRow(r)
            self.tbl.setItem(r, 0, QTableWidgetItem(cmd))
            self.tbl.setItem(r, 1, QTableWidgetItem(" ".join(args)))
        h = QHBoxLayout()
        b_add = QPushButton("添加一行")
        b_del = QPushButton("删除选中行")
        b_add.clicked.connect(self._add_row)
        b_del.clicked.connect(self._del_row)
        h.addWidget(b_add)
        h.addWidget(b_del)
        h.addStretch(1)
        v.addLayout(h)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        v.addWidget(bb)

    def _add_row(self):
        r = self.tbl.rowCount()
        self.tbl.insertRow(r)
        self.tbl.setItem(r, 0, QTableWidgetItem(""))
        self.tbl.setItem(r, 1, QTableWidgetItem(""))
        self.tbl.editItem(self.tbl.item(r, 0))

    def _del_row(self):
        r = self.tbl.currentRow()
        if r >= 0:
            self.tbl.removeRow(r)

    def result_settings(self):
        """{键(小写): [值...]}，空键的行丢掉。"""
        out = {}
        for r in range(self.tbl.rowCount()):
            a = self.tbl.item(r, 0)
            b = self.tbl.item(r, 1)
            k = (a.text() if a else "").strip()
            if not k:
                continue
            out[k.lower()] = (b.text() if b else "").split()
        return out


# ============================================================ 面板
class LevelPanel(QWidget):
    """关卡编辑标签页。"""

    def __init__(self, main=None):
        super().__init__()
        self.main = main
        self.bor = None              # OpenBOR 动画面板（借它的实体 / 根目录）
        self.levels = None           # bl.LevelsTxt
        self.doc = None              # bl.LevelDoc
        self.levels_path = ""
        self._loading = False
        self._saved = ""             # 载入时的原文（判断是否真有改动）
        self._docs = {}              # 实体名 -> EntityDoc（给生成点画图标用）
        self._thumbs = {}            # (实体名, map号) -> (图, ox, oy, 超界)
        self._thumb_pils = {}        # 同键 -> 裁剪后的 PIL（烘 drawmethod 颜色用）
        self._dm_imgs = {}           # (实体名, map号, 色键) -> 烘过色的图
        self._pal_cache = {}         # 实体路径 -> 换色表列表
        self._ent_reason = {}        # 实体名 -> “未找到”的具体原因
        self._clamped = {}           # 当前对象里“值超出数值框范围”的字段
        self._undo = []              # 撤销栈（整个关卡文本的快照）
        self._redo = []
        self._cur_path = ""          # 当前关卡在 levels.txt 里的路径（取消切换时跳回）
        self._obj_line = -1          # 文本编辑器光标上次所在行（行变了才同步）
        self.setObjectName("borRoot")
        self.setStyleSheet(QSS)
        self._build()
        self.clear_cache()

    # ---------------- 对外数据 ----------------
    @property
    def root_dirs(self):
        """资源根目录：levels.txt 所在处最优先（这一页改的就是它），
        其次动画页导入的 data 目录，最后是它的上级。
        """
        out = []
        if self.levels_path:
            d = os.path.dirname(self.levels_path)
            out += [d, os.path.dirname(d), os.path.dirname(os.path.dirname(d))]
        b = self.bor
        if b is not None:
            if getattr(b, "root_dirs", None):
                out += list(b.root_dirs)
            elif getattr(b, "data_dir", None):
                out += [b.data_dir, os.path.dirname(b.data_dir)]
        seen, res = set(), []
        for d in out:
            if d and os.path.isabs(d):
                k = os.path.normcase(os.path.abspath(d))
                if k not in seen:
                    seen.add(k)
                    res.append(d)
        return res

    def video_size(self):
        """video.txt → (宽, 高, zmin, zmax, BGheight)，按 root_dirs 缓存。"""
        return bl.read_video_txt(self.root_dirs)

    def view_height(self):
        d = self.doc
        if d is None:
            return 260
        # 场景可视高度按视频模式来（video 1 → 272，而不是写死的 260）
        return float(self.video_size()[1])

    def cache(self):
        self.canvas._imgs.clear()

    def clear_cache(self):
        if getattr(self, "canvas", None) is not None:
            self.canvas._imgs.clear()
        self._thumbs.clear()
        self._thumb_pils.clear()
        self._dm_imgs.clear()
        self._docs.clear()
        self._ent_reason.clear()

    # ---------------- 实体缩略图（裁背景 + map 换色） ----------------
    def _entity_palettes(self, doc):
        """实体的换色表列表：remap / alternatepal 按声明顺序。

        每项是一张**生效色表**（256 色，下标 = 原图像素索引）：
        - alternatepal {图}：直接用那张图的色表整表替换；
        - remap {图A} {图B}：A、B 两张图逐像素对比得出“旧索引 → 新索引”
          的映射（OpenBOR 就是这么做的），生效色 = B 的色表[映射后的索引]；
          尺寸对不上就跳过这一条。
        """
        key = getattr(doc, "path", None) or id(doc)
        if key in self._pal_cache:
            return self._pal_cache[key]
        pals = []
        try:
            entries = doc.header_entries()
        except Exception:
            entries = []
        for _idx, cmd, args in entries:
            c = cmd.lower()
            try:
                if c == "alternatepal" and args:
                    p = bl.resolve_frame_path(self.root_dirs, args[0])
                    if not p:
                        continue
                    pc = iu.palette_colors(iu.load(p))
                    if pc:
                        pals.append([tuple(x) for x in pc[0]])
                elif c == "remap" and len(args) >= 2:
                    pa = bl.resolve_frame_path(self.root_dirs, args[0])
                    pb = bl.resolve_frame_path(self.root_dirs, args[1])
                    if not pa or not pb:
                        continue
                    ia, ib = iu.load(pa), iu.load(pb)
                    if ia.mode != "P" or ib.mode != "P" \
                            or ia.size != ib.size:
                        continue
                    pcb = iu.palette_colors(ib)
                    if not pcb:
                        continue
                    pal_b = pcb[0]
                    mp = {}
                    for x, y in zip(ia.tobytes(), ib.tobytes()):
                        if x not in mp:      # 冲突时先到先得
                            mp[x] = y
                    pals.append([tuple(pal_b[mp.get(i, i)])
                                 for i in range(256)])
            except Exception:
                continue
        self._pal_cache[key] = pals
        if len(self._pal_cache) > 200:
            self._pal_cache.clear()
        return pals

    def entity_thumb(self, name, map_no=0):
        """(图, ox, oy, map超界)：实体 idle 首帧**裁掉背景色边**后的图。

        - 背景色 = 调色板第 1 色（OpenBOR 透明键），取非背景像素的最大
          外接矩形；整帧透明（empty.gif 之类的占位帧）→ 图返回 None，
          画布改画通用标记
        - map_no > 0 时套用第 map_no 套 remap / alternatepal 配色；
          编号超出配色总数时回退原色，并把第 4 个返回值置 True（由画布标注）
        """
        key = ((name or "").lower(), int(map_no or 0))
        if key in self._thumbs:
            return self._thumbs[key]
        out = (None, 0, 0, False)
        b = self.bor
        doc = self._entity_doc(name)
        if b is not None and doc is not None:
            a = b._find_anim(doc, "idle") \
                or (doc.anims[0] if doc.anims else None)
            frames = a.frames() if a is not None else []
            if frames and frames[0]["path"] \
                    and frames[0]["path"].lower() != "none":
                fr = frames[0]
                path = bl.resolve_frame_path(self.root_dirs, fr["path"])
                if path:
                    try:
                        raw = iu.load(path)
                        over = False
                        if map_no > 0:
                            pals = self._entity_palettes(doc) \
                                if raw.mode == "P" else []
                            if 1 <= map_no <= len(pals):
                                raw = raw.copy()
                                flat = []
                                for c in pals[map_no - 1]:
                                    flat.extend(int(v) for v in c[:3])
                                raw.putpalette(flat)
                            else:
                                over = True      # 超界（或真彩图）：原色 + 标注
                        rgba = iu.openbor_rgba(raw)
                        bbox = rgba.getchannel("A").getbbox()
                        if bbox is not None:
                            rgba = rgba.crop(bbox)
                            off = fr["offset"] or []
                            try:
                                ox = int(float(off[0])) if off else 0
                                oy = int(float(off[1])) if len(off) > 1 else 0
                            except (ValueError, IndexError):
                                ox, oy = 0, 0
                            out = (iu.pil_to_qimage(rgba),
                                   ox - bbox[0], oy - bbox[1], over)
                            self._thumb_pils[key] = rgba
                    except Exception:
                        pass
        self._thumbs[key] = out
        if len(self._thumbs) > 300:
            self._thumbs.clear()
            self._thumb_pils.clear()
            self._dm_imgs.clear()
        return out

    def entity_spawn_view(self, name, map_no=0):
        """关卡画布生成点的完整画法：(图, ox, oy, map超界, drawmethod规格)。

        图 = entity_thumb 裁过背景色的 idle 首帧；再按 idle 首帧的
        drawmethod 处理：颜色特效（填充 / 染色 / 通道）直接烘进图里
        （按色键缓存），几何变换（缩放 / 翻转 / 倾斜 / 旋转）返回规格
        由画布自己套 —— 支点是 offset 点（裁剪后即 (ox, oy)），
        和动画编辑页是同一套规则（bor_dm.geometry / paint）。
        """
        im, ox, oy, over = self.entity_thumb(name, map_no)
        if im is None:
            return (None, 0, 0, False, None)
        spec = None
        b = self.bor
        doc = self._entity_doc(name)
        if b is not None and doc is not None:
            a = b._find_anim(doc, "idle") \
                or (doc.anims[0] if doc.anims else None)
            frames = a.frames() if a is not None else []
            if frames and frames[0].get("dm"):
                spec = bl.parse(frames[0]["dm"])
                ck = bl.color_key(spec)
                if ck is not None:
                    key = ((name or "").lower(), int(map_no or 0), ck)
                    hit = self._dm_imgs.get(key)
                    if hit is not None:
                        im = hit
                    else:
                        pil = self._thumb_pils.get(
                            ((name or "").lower(), int(map_no or 0)))
                        if pil is not None:
                            try:
                                im = iu.pil_to_qimage(
                                    bl.color_image(pil, spec))
                            except Exception:
                                pass
                        self._dm_imgs[key] = im
        return (im, ox, oy, over, spec)

    def _entity_doc(self, name):
        """按 **models.txt** 的索引找实体（不再猜文件名）。

        OpenBOR 里「实体名」和「定义它的 txt 文件名 / 所在文件夹名」常常
        不一致，所以只能以 models.txt 为准，**三步都过了**才算找着：

        1. models.txt 里有没有 `load / know <名字> <文件>` 这一行
        2. 那一行指向的文件存不存在
        3. 那个文件里 `name` 字段是不是就是这个实体名

        任何一步不过 → 返回 None（画布 / 列表标「⚠实体未找到」），
        失败原因记进 self._ent_reason，鼠标悬停能看到。
        """
        b = self.bor
        if b is None or not name:
            return None
        key = (name or "").lower()
        if key in self._docs:
            return self._docs[key]
        doc, reason = self._lookup_entity(name)
        self._docs[key] = doc
        self._ent_reason[key] = reason
        return doc

    def _lookup_entity(self, name):
        """三步校验：返回 (EntityDoc 或 None, 失败原因)。"""
        b = self.bor
        key = (name or "").lower()
        models = getattr(b, "models", None)
        ents = getattr(models, "entities", None) if models is not None else None
        if not ents:
            # 拿不到 models.txt（动画页还没导入）→ 只能借它自己的表，
            # 判不了就不判（见 _ent_bad：没有索引时不标红，免得误报）
            f = getattr(b, "_entity_doc", None)
            if f is None:
                return None, ""
            try:
                return f(name), ""
            except Exception:
                return None, ""
        for kind, ename, rel in ents:
            if (ename or "").lower() != key:
                continue
            path = None
            for root in self.root_dirs:
                p = os.path.join(root, rel.replace("/", os.sep))
                if os.path.exists(p):
                    path = p
                    break
            if path is None:
                return None, f"models.txt 里有 `{kind} {ename} {rel}`，" \
                             f"但这个文件不存在"
            try:
                doc = openbor.EntityDoc(path)
            except Exception as ex:
                return None, f"{rel} 解析失败：{ex}"
            nm = doc.header_get("name")
            real = (nm[0] if nm and nm[0] else "") or ""
            if real.lower() != key:
                return None, (f"{rel} 里定义的 name 是 "
                              f"{real or '（空）'}，不是 {name}")
            return doc, ""
        return None, "models.txt 里没有定义这个实体（游戏里这行 spawn 会被忽略）"

    def _ent_reason_of(self, name):
        """实体找不到的具体原因（给列表 / 画布的悬停提示用）；找着了是空串。"""
        return self._ent_reason.get((name or "").lower(), "")

    # ---------------- 界面 ----------------
    def _build(self):
        root = QHBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        sp = QSplitter(Qt.Horizontal)

        # ---- 左：关卡列表（set 层次）+ 属性 ----
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(2, 2, 2, 2)
        row = QHBoxLayout()
        # 4.1 不再允许中途随便打开别的 levels.txt：只能重载当前 data 目录下那份
        self.btn_load = make_btn("刷新列表", "", self.load_levels)
        self.btn_load.setToolTip(
            "重载当前 data 目录下的 levels.txt（刷新），\n"
            "不再弹出选文件对话框、也不会切到别的 data 目录")
        # 4.4 新建 set / 删除 set / 新建 level / 保存列表 → 纯图标按钮
        self.btn_newset = make_btn(
            "icons8-add-list.png",
            "新建 set：在 levels.txt 末尾新建一个 set 段\n"
            "（设置在树里的 set 节点上右键「修改设置」）",
            self.new_set)
        self.btn_delset = make_btn(
            "icons8-delete-list.png",
            "删除当前选中的 set（连同它下面的所有关卡记录）\n"
            "和 set 节点右键里的「删除 set」是同一个功能",
            self.del_set_current)
        self.btn_newlvl = make_btn(
            "icons8-add.png",
            "添加关卡：选择一个已有的关卡 TXT，导入当前 set\n"
            "（关卡条目右键「添加 → 新关卡」会插到该条目后面）",
            self.new_level)
        self.btn_save_lv = make_btn(
            "icons8-save-48.png",
            "保存列表：把左侧关卡顺序表（levels.txt）的改动写回磁盘\n"
            "—— 加减关卡、改顺序、拖 z 线改的 zmin/zmax 都存在这里",
            self.save_levels_txt)
        for w in (self.btn_load, self.btn_newset, self.btn_delset,
                  self.btn_newlvl, self.btn_save_lv):
            row.addWidget(w)
        # 保存按钮右侧固定留位：少数没有静默写回的 levels.txt 改动在这里
        # 显示「未保存」；常态为空，但不会挤动左边的一排图标。
        self.lbl_levels_dirty = QLabel("")
        self.lbl_levels_dirty.setFixedWidth(64)
        self.lbl_levels_dirty.setAlignment(Qt.AlignCenter)
        self.lbl_levels_dirty.setProperty("role", "warnText")
        self.lbl_levels_dirty.setToolTip("levels.txt 有尚未写回磁盘的改动")
        row.addWidget(self.lbl_levels_dirty)
        row.addStretch(1)
        lv.addLayout(row)
        self.tree_levels = LevelTreeWidget(self)
        self.tree_levels.setColumnCount(1)
        self.tree_levels.setHeaderHidden(True)
        self.tree_levels.setToolTip(
            "set 是一段关卡的集合：\n"
            "· 点 set 下面的关卡条目打开它\n"
            "· 双击：关卡＝编辑 branch / z；scene 子段＝改路径\n"
            "· set 节点右键：删除 set / 修改设置\n"
            "· 结构子段（next / end / scene）右键：删除该字段\n"
            "· 关卡条目右键：新关卡 / 复制 / 删除 / 添加结构字段\n"
            "· 只拖动关卡条目右端的 ≡ 手柄调整顺序，branch / z 随关卡走")
        self.tree_levels.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree_levels.customContextMenuRequested.connect(
            self._on_levels_ctx)
        self.tree_levels.currentItemChanged.connect(self.on_level_picked)
        self.tree_levels.itemDoubleClicked.connect(self._on_levels_dbl)
        lv.addWidget(self.tree_levels, 1)

        # z 范围（写回 levels.txt）：放在关卡列表与关卡属性中间，
        # 改的是左侧关卡表的 set 属性，不离它太远
        gb4 = QGroupBox("z 范围")
        g4 = QHBoxLayout(gb4)
        # 这里**不用** _spin（那个连着 apply_props 是给生成对象用的）；
        # 改动先只刷新画布做即时预览，按「应用 z」才写回 levels.txt
        self.sp_zmin = QSpinBox()
        self.sp_zmax = QSpinBox()
        self.sp_bgh = QSpinBox()
        for zsp in (self.sp_zmin, self.sp_zmax, self.sp_bgh):
            zsp.setRange(0, 999)
            zsp.setFixedWidth(56)
            zsp.valueChanged.connect(self._z_live)
        self.btn_z = QPushButton("应用")
        self.btn_z.clicked.connect(self.apply_z)
        g4.addWidget(QLabel("min"))
        g4.addWidget(self.sp_zmin)
        g4.addWidget(QLabel("max"))
        g4.addWidget(self.sp_zmax)
        g4.addWidget(QLabel("BG"))
        g4.addWidget(self.sp_bgh)
        g4.addWidget(self.btn_z)
        # 永远左对齐：左边栏变宽时控件间距不变，多余空间留在右边
        g4.addStretch(1)
        lv.addWidget(gb4)
        gb = QGroupBox("关卡Header")
        gl = QVBoxLayout(gb)
        self.tree_props = QTreeWidget()
        self.tree_props.setHeaderLabels(["命令", "值"])
        self.tree_props.setRootIsDecorated(False)
        self.tree_props.itemDoubleClicked.connect(self.edit_prop)
        # 4.8 就地编辑的结果由 itemChanged 落回关卡文本（不再弹输入框）
        self.tree_props.itemChanged.connect(self._on_prop_edited)
        # 选中某个 header 条目 → 右边源码框跳到那一行并淡黄闪一下
        self.tree_props.currentItemChanged.connect(self._on_prop_picked)
        # 4.8 属性表矮一些，把高度让给关卡源码框
        self.tree_props.setFixedHeight(150)
        gb.setMaximumHeight(200)
        gl.addWidget(self.tree_props)
        lv.addWidget(gb)
        # 4.16-135 左侧（levels 列表 + z范围 + 关卡 Header 列表）铺满整栏：
        # 末尾不再留一段 stretch，剩余高度全给 tree_levels（stretch=1）。
        # 属性表仍保持 4.8 的矮高度，把源码框让高。

        # ---- 中：画布 ----
        mid = QWidget()
        mv = QVBoxLayout(mid)
        mv.setContentsMargins(2, 2, 2, 2)
        bar = QHBoxLayout()
        # 4.5 「适应屏幕」取消图标、改名「恢复显示」。
        # 画面框模式下点它不是简单的 fit，而是把画面框框选的范围尽可能
        # 放大且完整显示，并把框摆到画面正中心。
        self.btn_fit = QPushButton("恢复显示")
        self.btn_fit.setToolTip(
            "恢复显示（快捷键 Q，画布有焦点时同样可用）\n"
            "普通模式：把整条关卡缩到刚好铺满画布。\n"
            "画面框模式：把画面框范围尽可能放大并完整显示，且框居中")
        self.btn_fit.clicked.connect(self.restore_view)
        # 4.5 「滚动位置」gauge 已删除（画布平移照旧，状态由画布自己记）
        # 缩放：无边框纯图标按钮（图标字符串写在这，想换直接改这里）
        self.btn_zin = make_btn("icons8-zoomin.png", "放大",
                                lambda: self.zoom_by(1.25))
        self.btn_zout = make_btn("icons8-zoomout.png", "缩小",
                                 lambda: self.zoom_by(0.8))
        # 两种显示方式：实际生成位置 / 按组从上到下排成一列（也可 Ctrl+R）
        self.btn_layout = QPushButton("实际位置")
        self.btn_layout.setCheckable(True)
        self.btn_layout.setChecked(False)
        self.btn_layout.setToolTip(
            "切换显示方式（Ctrl+R，切换时视野原地不动）：\n"
            "实际位置 —— 画在它真正的 spawn 位置（at + coords）\n"
            "按组排列 —— 编号 / 名字为主，帧图裁剪缩小后辅助显示；\n"
            "　横向卷轴关卡一个组一列，纵向卷轴关卡一个组一行")
        self.btn_layout.clicked.connect(self.toggle_layout)
        self.ck_terrain = QCheckBox("显示墙")
        self.ck_terrain.setChecked(True)
        self.ck_terrain.setToolTip(
            "显示墙（含墙高 alt）：勾上就同时画出墙的立体高度带，\n"
            "不再单独设「墙高」开关")
        # 4.5 「墙高」checklist 取消：只要显示墙就必须显示墙高
        # 画墙模式：勾选后在画布空白处拖一个矩形就是一道新墙（Esc 退出）
        #self.btn_newwall = QPushButton("画墙")
        self.btn_newwall = make_btn("icons8-wall.png", "画墙")
        self.btn_newwall.setCheckable(True)
        self.btn_newwall.setToolTip(
            "画墙模式：在画布空白处按住拖出一个矩形，\n"
            "松手就在那里新建一道 wall（Esc 或再点一次退出）")
        self.btn_newwall.toggled.connect(self.toggle_wall_draw)
        # 4.5 游戏画面范围框改成纯图标按钮（默认关）
        self.btn_viewbox = make_btn(
            "icons8-full-screen-100.png",
            "画出「游戏画面范围」框（快捷键 E）：\n"
            "框里就是玩家在屏幕上真正看得到的那块，框外会压暗。\n"
            "横向卷轴关卡：框沿关卡长度走；纵向卷轴关卡：框沿 z 深度走。\n"
            "拖动框：默认框钉住不动、背景/panel/frontpanel 反向卷"
            "（＝移动摄像机）；按住 Alt 拖才是旧的「框动、panel 钉死」")
        self.btn_viewbox.setCheckable(True)
        self.btn_viewbox.setChecked(False)
        self.btn_viewbox.toggled.connect(self.toggle_viewbox)
        # 视差跟随已强制开启（选项删除）：全景模式拖动画布时，把视野
        # 位置当摄像机，background 按 ratio 半速移动、panel 钉死。
        self.ck_para = None
        # ---- HUD：显示开关 + 编辑 + 玩家/敌方实体 + 锁 ----
        self.ck_hud = QCheckBox("显示HUD")
        self.ck_hud.setChecked(False)
        self.ck_hud.setToolTip("把游戏 HUD（血条/MP/头像/分数）叠在画面上显示")
        self.ck_hud.toggled.connect(self._toggle_hud)
        self.btn_hud = QPushButton("HUD编辑")
        self.btn_hud.setToolTip("打开 HUD 编辑窗口（血条尺寸/颜色、玩家/敌方 HUD 位置）")
        self.btn_hud.clicked.connect(self.open_hud_editor)
        self.cmb_hud_player = QComboBox()
        self.cmb_hud_player.setToolTip("HUD 预览用的玩家实体")
        self.cmb_hud_enemy = QComboBox()
        self.cmb_hud_enemy.setToolTip("HUD 预览用的敌方实体（enemy / obstacle）")
        # 切换下拉立即同步画布上的 HUD（HUD 编辑窗口打开期间才不跟）
        self.cmb_hud_player.currentIndexChanged.connect(
            self._on_hud_ent_combo)
        self.cmb_hud_enemy.currentIndexChanged.connect(
            self._on_hud_ent_combo)
        self.btn_hud_lock = QPushButton()
        self.btn_hud_lock.setCheckable(True)
        self.btn_hud_lock.setChecked(False)
        self.btn_hud_lock.setFixedSize(26, 26)
        self.btn_hud_lock.setCursor(Qt.PointingHandCursor)
        self.btn_hud_lock.setStyleSheet(
            "QPushButton{border:none;background:transparent;"
            "font-size:14px;padding:0;}")
        self._hud_lock_icon()
        self.btn_hud_lock.toggled.connect(self._hud_lock_icon)
        self.btn_hud_lock.setToolTip(
            "HUD 锁（默认开）：HUD 只显示不可选；\n"
            "解锁后可以点选 HUD 组件，双击打开 HUD 编辑")
        # 4.5 「保存」「重载」移到关卡源码下方，和新增/删除生成点同一行
        for w in (self.btn_fit,
                  self.btn_zin, self.btn_zout, self.btn_layout,
                  self.ck_terrain, self.btn_newwall,
                  self.btn_viewbox,
                  self.ck_hud, self.btn_hud,
                  self.cmb_hud_player, self.cmb_hud_enemy,
                  self.btn_hud_lock):
            bar.addWidget(w)
        bar.addStretch(1)
        mv.addLayout(bar)
        self.canvas = LevelMapCanvas(self)
        self.ck_terrain.stateChanged.connect(self.canvas.update)
        # 显示墙时必然显示墙高（alt），不再有单独开关
        mv.addWidget(self.canvas, 1)

        # ---- 右：生成对象（文本编辑）+ 属性 ----
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(2, 2, 2, 2)
        gb2 = QGroupBox("关卡设置脚本")
        g2 = QVBoxLayout(gb2)
        self.txt_objs = BorTextEdit()
        self.txt_objs.setFont(QFont("Consolas", 10))
        self.txt_objs.setLineWrapMode(QTextEdit.NoWrap)
        self.txt_objs.setMinimumHeight(430)
        self.obj_highlighter = LevelHighlighter(self.txt_objs.document())
        # 行选对象 + 改完一行倒回文档（动画页同款的双向同步）
        self.txt_objs.cursorPositionChanged.connect(self._on_obj_cursor)
        self.txt_objs.textChanged.connect(self._refresh_obj_dirty)
        self.txt_objs.setContextMenuPolicy(Qt.CustomContextMenu)
        self.txt_objs.customContextMenuRequested.connect(self._on_obj_ctx)
        g2.addWidget(self.txt_objs, 1)
        # 4.7 报错不再用灰字铺一行：hover 到红 / 黄底行时用 tooltip 显示，
        # 腾出来的纵向空间全留给关卡源码框。
        self._obj_err_tips = {}          # 0 起行号 → 该行的报错文字
        self.txt_objs.setMouseTracking(True)
        self.txt_objs.viewport().setMouseTracking(True)
        self.txt_objs.viewport().installEventFilter(self)
        self.lbl_obj_warn = QLabel("")   # 保留对象兼容旧调用，不进布局
        self.lbl_obj_warn.setVisible(False)
        row2 = QHBoxLayout()
        row2.setSpacing(10)
        # 无边框图标式按钮：加粗绿 ＋ / 加粗红 － / 天蓝斜体 z
        _bstyle = ("QPushButton{background:transparent;border:none;"
                   "font-size:17px;padding:0px 4px;}"
                   "QPushButton:hover{background:#e8edf3;border-radius:4px;}")
        self.btn_add = QPushButton("＋")
        self.btn_add.setToolTip("新增生成点")
        self.btn_add.setStyleSheet(
            _bstyle.replace("font-size", "color:#2e9e4f;font-weight:bold;"
                            "font-size"))
        self.btn_add.clicked.connect(self.add_spawn)
        self.btn_del = QPushButton("－")
        self.btn_del.setToolTip("删除选中的生成点")
        self.btn_del.setStyleSheet(
            _bstyle.replace("font-size", "color:#c0392b;font-weight:bold;"
                            "font-size"))
        self.btn_del.clicked.connect(self.del_spawn)
        self.btn_zfix = QPushButton("z")
        self.btn_zfix.setToolTip("把选中（或全部）生成点的 z 夹回 "
                                 "zmin~zmax 之内")
        self.btn_zfix.setStyleSheet(
            _bstyle.replace("font-size", "color:#2aa7e0;font-style:italic;"
                            "font-weight:bold;font-size"))
        self.btn_zfix.clicked.connect(self.fix_z)
        # 4.5 「保存」「重载」移到关卡源码下方，和增删生成点同一行，
        # 且都是不带文字、不带边框的纯图标按钮。
        self.btn_save = make_btn(
            "icons8-save.png", "保存关卡：把当前关卡 TXT 的改动写回磁盘",
            self.save_level)
        self.btn_reload = make_btn(
            "icons8-sync.png",
            "重载关卡：放弃编辑器里的改动，从磁盘重新读回当前 TXT",
            self.reload_level)
        for w in (self.btn_add, self.btn_del, self.btn_zfix,
                  self.btn_save, self.btn_reload):
            row2.addWidget(w)
        row2.addStretch(1)
        # #141 关卡源码有未保存编辑时，在源码框下面显示黄色标记
        self.lbl_obj_dirty = QLabel("")
        self.lbl_obj_dirty.setProperty("role", "warnText")
        self.lbl_obj_dirty.setToolTip(
            "关卡源码有尚未写回磁盘的改动（按下面的保存图标写回）")
        row2.addWidget(self.lbl_obj_dirty)
        g2.addLayout(row2)
        # 组过滤：点画布上的 group 条只显示这一组；
        # 「显示全部」按钮放在画布下方（只在过滤生效时出现）
        # 4.7 不再用一行灰字显示「显示全部 / 只看某组」：改走状态栏提示。
        self.lbl_group = QLabel("显示全部")
        self.lbl_group.setVisible(False)
        self.btn_all = QPushButton("显示全部", self.canvas)
        self.btn_all.setToolTip("取消 group 过滤，把所有生成点都显示出来")
        self.btn_all.setCursor(Qt.PointingHandCursor)
        self.btn_all.setStyleSheet(
            "QPushButton{background:rgba(245,247,250,235);color:#1d4e89;"
            "border:1px solid #1d4e89;border-radius:4px;font-weight:bold;"
            "padding:4px 14px;}"
            "QPushButton:hover{background:#dceaff;}")
        self.btn_all.clicked.connect(lambda: self.select_group(None))
        self.btn_all.setVisible(False)
        rv.addWidget(gb2, 1)

        gb3 = QGroupBox("选中对象的属性(如有更多需要请自行键入)")
        self.gb_obj = gb3
        # 4.16-136 没明确选中任何实体时，右下角不应出现修实体属性的控件
        gb3.setVisible(False)
        self.form = QFormLayout(gb3)
        self.ed_name = QLineEdit()
        self.ed_name.editingFinished.connect(self.apply_props)
        self.sp_x = self._spin(-9999, 999999)
        self.sp_z = self._spin(-999, 999)
        self.sp_a = self._spin(0, 999)
        self.sp_at = self._spin(0, 999999)
        self.ck_health = QCheckBox("health")
        self.sp_health = self._spin(0, 999999)
        self.ck_aggr = QCheckBox("aggr")
        self.sp_aggr = self._spin(-999999, 999999)
        self.ck_flip = QCheckBox("flip")
        self.ck_boss = QCheckBox("boss")
        self.ed_alias = QLineEdit()
        self.ed_item = QLineEdit()
        # 勾选框 / 文本框也要即时同步：以前只有数值框和实体名连着 apply_props，
        # 结果 flip / boss / alias / item 改了不触发写回，得再碰一下别的字段
        # 才同步到右上角源码 —— 这里把它们都接上（fill_form 用 _quiet 屏蔽，
        # 回写时不会误触发）
        for ck in (self.ck_health, self.ck_aggr, self.ck_flip, self.ck_boss):
            ck.toggled.connect(self.apply_props)
        for ed in (self.ed_alias, self.ed_item):
            ed.editingFinished.connect(self.apply_props)
        # item 后面带一张掉落物品的 idle 首帧缩略图（裁掉背景色后的最大矩形）
        self.lbl_item_thumb = QLabel()
        self.lbl_item_thumb.setFixedSize(ITEM_TH_W, ITEM_TH_H)
        self.lbl_item_thumb.setAlignment(Qt.AlignCenter)
        #self.lbl_item_thumb.setToolTip("掉落物品的 idle 首帧"
        #                               "（非背景像素最大外接矩形）")
        self.ck_map = QCheckBox()
        self.sp_map = self._spin(0, 14)
        self.ed_weapon = QLineEdit()
        self.ck_map.toggled.connect(self.apply_props)
        self.ed_weapon.editingFinished.connect(self.apply_props)
        self.lbl_info = QLabel("")
        self.lbl_info.setWordWrap(True)
        # 4.6 控件区压到 6 行：实体名+alias 一行，flip/boss/map 一行，
        # at 单独放最下面一行；weapon 不再给控件（需要就在源码里手写）。
        # ed_weapon 变量保留（fill_form / apply_props 仍会读写它），但不进表单。
        # #147 左侧固定标题列全部删掉，改成控件自带文字提示；
        # at 挪到第二行 a 的后面（注意：源码里 at 仍写在 spawn 块
        # 最后一行，写回逻辑完全不动，这里只改控件排布）。
        self.form.addRow(self._row(QLabel("实体名"), self.ed_name,
                                   QLabel("alias"), self.ed_alias))
        # x / z / a / at 挤到一行（都是坐标 / 滚动位置）
        self.form.addRow(self._row(QLabel("x"), self.sp_x,
                                   QLabel("z"), self.sp_z,
                                   QLabel("a"), self.sp_a, 
                                   self.ck_map, QLabel("map"), self.sp_map
                                   ))
        self.form.addRow(self._row(self.ck_health, self.sp_health,
                                   self.ck_aggr, self.sp_aggr,
                                   self.ck_flip, self.ck_boss))
        self.form.addRow(self._row(QLabel("item"), self.ed_item,
                                   self.lbl_item_thumb, QLabel("at"), self.sp_at))
        self.form.addRow(self.lbl_info)
        rv.addWidget(gb3)

        # ---- 选中的 group：两个参数（最小 / 最大实体数）可编辑 ----
        gb_g = QGroupBox("选中的 group")
        self.gb_group = gb_g
        gf = QFormLayout(gb_g)
        self.lbl_group_info = QLabel("")
        self.lbl_group_info.setProperty("role", "dim")
        self.lbl_group_info.setWordWrap(True)
        self.sp_gmin = self._gspin(0, 999)
        self.sp_gmax = self._gspin(0, 999)
        self.sp_gat = self._gspin(0, 999999)
        gf.addRow("", self.lbl_group_info)
        # 4.6 编辑 group 时 max / min / at 挤到一行
        gf.addRow("min / max / at",
                  self._row(QLabel("min"), self.sp_gmin,
                            QLabel("max"), self.sp_gmax,
                            QLabel("at"), self.sp_gat))
        gb_g.setVisible(False)
        rv.addWidget(gb_g)

        # ---- 选中的 wall（地形）：只有选中墙时才显示 ----
        self.gb_wall = QGroupBox("墙设置")
        wf = QFormLayout(self.gb_wall)
        self._wsp = {}
        for key, lo, hi in (
                ("x", -9999, 999999),
                ("z", -999, 999),
                ("ul", -9999, 9999),
                ("ur", -9999, 9999),
                ("ll", -9999, 9999),
                ("lr", -9999, 9999),
                ("dep", 1, 9999),
                ("alt", 0, 999999),
                ("type", 0, 999)):
            s = QSpinBox()
            s.setRange(lo, hi)
            s.valueChanged.connect(self.apply_wall)
            self._wsp[key] = s
        # #153：和实体生成设置一样，不再用「左边标签 + 右边控件」的两列
        # 形式，改成每行一个整行控件（文字内嵌在行里）。四行分别是
        # x/z、四个角、深度/高度、type；「关卡位置」「底边深度」这类
        # 解释性文字全部去掉。
        wf.addRow(self._row(QLabel("x"), self._wsp["x"],
                            QLabel("z"), self._wsp["z"]))
        # 四个角分两行：左上/右上 一行，左下/右下 另一行
        wf.addRow(self._row(QLabel("左上"), self._wsp["ul"],
                            QLabel("右上"), self._wsp["ur"]))
        wf.addRow(self._row(QLabel("左下"), self._wsp["ll"],
                            QLabel("右下"), self._wsp["lr"]))
        wf.addRow(self._row(QLabel("深度"), self._wsp["dep"],
                            QLabel("高度"), self._wsp["alt"]))
        wf.addRow(self._row(QLabel("type"), self._wsp["type"]))
        wr = QHBoxLayout()
        self.btn_wdel = QPushButton("删除墙")
        self.btn_wdel.clicked.connect(self.del_wall)
        self.btn_wunsel = QPushButton("取消选择")
        self.btn_wunsel.clicked.connect(lambda: self.select_wall(None))
        wr.addWidget(self.btn_wdel)
        wr.addWidget(self.btn_wunsel)
        wf.addRow(wr)
        self.gb_wall.setVisible(False)
        rv.addWidget(self.gb_wall)
        # 右下角不留空：源码框（gb2 已经是 stretch 1）尽量往下撑满

        sp.addWidget(left)
        sp.addWidget(mid)
        sp.addWidget(right)
        sp.setSizes([260, 900, 330])
        root.addWidget(sp)

    @staticmethod
    def _row(*ws):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        for x in ws:
            h.addWidget(x)
        return w

    def _spin(self, lo, hi):
        s = QSpinBox()
        s.setRange(lo, hi)
        s.valueChanged.connect(self.apply_props)
        return s

    def _gspin(self, lo, hi):
        """group 参数用的数值框（回写走 apply_group，不走 apply_props）。"""
        s = QSpinBox()
        s.setRange(lo, hi)
        s.valueChanged.connect(self.apply_group)
        return s

    # 4.5 「墙高」开关已删除：show_wall_alt 恒为 True，
    # 只要显示墙就必然画出 alt 高度带。

    # ---------------- 载入 ----------------
    def sync_from_bor(self, silent=True):
        """用动画页导入的 data 目录打开同目录的 levels.txt。

        没有对应的按钮了：页签切换时的「懒同步」会自动调用它
        （见 main._on_tab_changed / lazy_follow_bor）。
        """
        b = self.bor
        if b is None or not b.data_dir:
            return False
        p = os.path.join(b.data_dir, "levels.txt")
        if not os.path.exists(p):
            return False
        self._do_load(p)
        return True

    def auto_sync(self):
        """切到本页时：还没载入过就自动跟随；文件在别处（如界面设置页）
        被改过且当前没未保存修改，就静默重载。"""
        if self.levels is None:
            self.sync_from_bor(silent=True)
            return
        if self.levels_path and os.path.isfile(self.levels_path) \
                and not self._dirty():
            try:
                with open(self.levels_path, "r", encoding="utf-8",
                          errors="replace") as fp:
                    disk = fp.read()
            except OSError:
                disk = None
            if disk is not None and disk != self.levels.to_text():
                self._do_load(self.levels_path)

    def lazy_follow_bor(self):
        """切回本页时：动画页导入的 data 目录跟当前 levels.txt 不是
        同一个，就静默重载那边的 levels.txt（有一边改了不立刻重载，
        切页时发现不一致才动——和用户的使用习惯一致）。
        """
        b = self.bor
        if self.levels_path is None or b is None or not b.data_dir:
            return
        if os.path.abspath(os.path.dirname(self.levels_path)) \
                == os.path.abspath(b.data_dir):
            return
        p = os.path.join(b.data_dir, "levels.txt")
        if not os.path.exists(p):
            return
        if self._dirty():
            r = QMessageBox.question(
                self, "未保存的修改",
                "动画编辑页换了 data 目录，关卡这边需要重载\n"
                "（会丢掉当前关卡未保存的修改）。\n\n"
                "是：先保存再重载　否：放弃修改　取消：暂时不重载",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                QMessageBox.Yes)
            if r == QMessageBox.Cancel:
                return
            if r == QMessageBox.Yes:
                try:
                    self.doc.save()
                except Exception as ex:
                    QMessageBox.warning(self, "保存失败", str(ex))
                    return
        self._do_load(p)

    def load_levels(self):
        """刷新：只重载**当前 data 目录**下的 levels.txt。

        4.1 起不再弹选文件对话框 —— 中途切到别的 levels.txt 会让关卡
        资源根目录、doc.ref、z 范围全乱套。要换 data 目录请到动画页导入。
        """
        b = self.bor
        d = b.data_dir if (b and b.data_dir) else (
            os.path.dirname(self.levels_path) if self.levels_path else "")
        p = os.path.join(d, "levels.txt") if d else ""
        if not p or not os.path.exists(p):
            QMessageBox.information(
                self, "刷新列表",
                "当前 data 目录下没有 levels.txt。\n"
                "请先在动画编辑页导入含 levels.txt 的 data 目录。")
            return
        if self._dirty():
            r = QMessageBox.question(
                self, "刷新列表",
                "当前关卡有未保存的修改，刷新会丢弃它们。是否继续？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if r != QMessageBox.Yes:
                return
        self._do_load(p)
        self.status_tip("已重载 levels.txt")

    def _apply_video_defaults(self):
        """没写 z 行的关卡：引擎用视频模式的默认范围（video 1 → 182~264），
        不能按 320×240 的 160~232 显示。"""
        if self.levels is None:
            return
        _vw, _vh, vzmin, vzmax, vbgh = self.video_size()
        for e in self.levels.entries:
            if e.z_line is None:
                e.zmin, e.zmax, e.bgheight = vzmin, vzmax, vbgh

    def _do_load(self, path):
        try:
            self.levels = bl.LevelsTxt(path)
        except Exception as ex:
            QMessageBox.warning(self, "载入失败", str(ex))
            return
        self._apply_video_defaults()
        self.levels_path = path
        self._levels_saved = self.levels.to_text()   # 刚读进来，还算干净
        self.clear_cache()
        self.doc = None
        self._cur_path = ""
        self._refresh_level_list()
        self._refresh_levels_btn()
        it = self.tree_levels.currentItem()
        if it is None:                      # 树里选不上就取第一个关卡
            it = self._first_level_item()
        if it is not None:
            self.on_level_picked(it, None)

    def _first_level_item(self):
        tv = self.tree_levels
        for r in range(tv.topLevelItemCount()):
            root = tv.topLevelItem(r)
            for k in range(root.childCount()):
                it = root.child(k)
                if it.data(0, Qt.UserRole):
                    d = it.data(0, Qt.UserRole)
                    if d[0] == "file":
                        return it
        return None

    def on_level_picked(self, item, _prev=None):
        def _rollback():
            """#150：切换失败 / 取消时，把树的选中恢复到切换前的关卡条目。

            信号槽里同步 blockSignals + setCurrentItem 是生效的（已实测），
            所以不需要改信号连接方式，只要每个失败分支都别忘了回滚。
            """
            self.tree_levels.blockSignals(True)
            try:
                self._select_entry(
                    self._cur_path,
                    self.doc.ref if self.doc is not None else None)
            finally:
                self.tree_levels.blockSignals(False)

        if item is None or self.levels is None:
            _rollback()
            return
        data = item.data(0, Qt.UserRole)
        if not data:
            _rollback()
            return
        if data[0] in ("set", "sub"):
            # set / 结构子段：仅选中，不加载关卡、不刷新画布/编辑器
            return
        if data[0] != "file":
            _rollback()                     # 其它不可选节点
            return
        e = data[1]
        # 有未保存的修改：切换前问一句（保存 / 放弃 / 取消）
        if self.doc is not None and e is not self.doc.ref and self._dirty():
            r = QMessageBox.question(
                self, "未保存的修改",
                "当前关卡有未保存的修改。\n\n"
                "是：先保存再切换　否：放弃修改　取消：留在当前关卡",
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                QMessageBox.Yes)
            if r == QMessageBox.Cancel:
                _rollback()
                return
            if r == QMessageBox.Yes:
                try:
                    self.doc.save()
                except Exception as ex:
                    QMessageBox.warning(self, "保存失败", str(ex))
                    _rollback()             # #150：保存失败＝切换失败
                    return
                self._remember()
        path = bl.resolve_path(self.root_dirs, e.path)
        if path is None:
            QMessageBox.warning(self, "找不到关卡文件", e.path)
            _rollback()
            return
        try:
            self.doc = bl.LevelDoc(path)
        except Exception as ex:
            QMessageBox.warning(self, "解析失败", str(ex))
            _rollback()
            return
        self.doc.ref = e
        self._cur_path = e.path
        self._obj_line = -1
        self._undo.clear()                # 撤销栈不跨关卡
        self._redo.clear()
        self.clear_cache()
        self.canvas.sel = None
        self.canvas.group_sel = None      # 换关卡就别再卡在某个组上
        self.canvas.wall_sel = None
        self.canvas.vb_pos = None         # 画面框回到关卡起点
        self._hide_obj_forms()           # 换关卡＝没选中任何对象
        self.lbl_group.setText("显示全部")
        self.btn_all.setVisible(False)
        self.refresh_props()
        self.refresh_objs()
        self.canvas_fit()
        self._remember()          # 载入基线：只有这里和保存成功时才记

    def reload_level(self):
        if self.doc is None:
            return
        if self._dirty():
            r = QMessageBox.question(
                self, "重载", "有未保存的修改，重载将丢弃。是否继续？")
            if r != QMessageBox.Yes:
                return
        self.on_level_picked(self.tree_levels.currentItem())

    def _dirty(self):
        if self.doc is None:
            return False
        return self.doc.to_text() != self._saved

    def _remember(self):
        self._saved = self.doc.to_text() if self.doc else ""
        self._refresh_obj_dirty()

    def _refresh_obj_dirty(self, *_a):
        """#141 关卡源码框下面的黄色「未保存」标记。

        用户敲完字还没换行时，文本还没倒回 doc，所以除了 doc 的存盘
        基线，也要直接比编辑器里的文本；结构化编辑（按钮 / 画布拖动）
        改的是 doc，那条由 refresh_objs() 末尾的调用兜住。
        """
        lab = getattr(self, "lbl_obj_dirty", None)
        if lab is None:
            return
        try:
            base = getattr(self, "_saved", "") or ""
            dirty = (self.doc is not None
                     and (self.txt_objs.toPlainText() != base
                          or self.doc.to_text() != base))
        except Exception:
            dirty = False
        lab.setText("● 未保存" if dirty else "")

    # ---------------- 撤销 / 重做（关卡文本 + levels.txt 的快照） ----------------
    def _cur_snap(self):
        """当前时刻的完整快照：(关卡文本, levels.txt 文本)。"""
        return (self.doc.to_text() if self.doc else "",
                self.levels.to_text() if self.levels is not None else "")

    def _snapshot(self):
        """改动**之前**喊一声：把当前状态压进撤销栈（连按不变就不压）。

        快照带上 levels.txt —— zmin / zmax 改的是 levels.txt 里那条 `z` 行，
        不带它的话拖 z 线就没法 Ctrl+Z 了。没打开关卡、只改 levels.txt
        （重排 / 增删）也要能撤，所以 doc 为空不再提前返回。
        编辑器里敲了还没换行的字也先倒回文档，快照才是完整的。
        """
        self._sync_obj_text(push=False)
        if self.doc is None and self.levels is None:
            return
        cur = self._cur_snap()
        if self._undo and self._undo[-1] == cur:
            return
        self._undo.append(cur)
        if len(self._undo) > 100:
            self._undo.pop(0)
        self._redo.clear()

    def undo(self):
        self._sync_obj_text(push=False)   # 刚敲完还没换行的字也算当前状态
        if not self._undo:
            self.status_tip("没有可撤销的操作")
            return
        self._redo.append(self._cur_snap())
        self._restore_state(self._undo.pop())
        self.status_tip("已撤销（Ctrl+Shift+Z 重做）")

    def redo(self):
        self._sync_obj_text(push=False)
        if not self._redo:
            self.status_tip("没有可重做的操作")
            return
        self._undo.append(self._cur_snap())
        self._restore_state(self._redo.pop())
        self.status_tip("已重做")

    def _restore_state(self, snap):
        """恢复快照 (关卡文本, levels.txt 文本)。"""
        lvl, lst = snap
        d = self.doc
        if d is not None:
            d.load_text(lvl, d.path)
        if self.levels is not None and lst and lst != self.levels.to_text():
            self.levels.load_text(lst, self.levels.path)
            self._apply_video_defaults()
            try:                 # apply_z 当时已写盘的话，撤销也要写回去
                self.levels.save()
                self._levels_saved = self.levels.to_text()
            except Exception:
                pass
            self._refresh_levels_btn()
            if d is not None:
                d.ref = None
                for x in self.levels.entries:
                    if bl.resolve_path(self.root_dirs, x.path) == d.path:
                        d.ref = x
                        break
            self._refresh_level_list()
        self.canvas.sel = None
        self.canvas.wall_sel = None
        self.canvas._drag = None
        self.clear_cache()
        self.refresh_props()
        self.refresh_objs()
        self._hide_obj_forms()
        self.canvas.update()

    # ---------------- 关卡树（set 层次） ----------------
    @staticmethod
    def _non_sel(it):
        """伪根 / 关卡信息子节点：能看见、能右键，但不能被选中。"""
        it.setFlags(Qt.ItemIsEnabled)

    @staticmethod
    def _sel(it):
        """set 节点 / 结构子段：可被选中，但不触发关卡载入。"""
        it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)

    def _select_entry(self, path, ref=None):
        """选中指定关卡；ref 给定时按对象身份区分同路径的复制条目。"""
        tv = self.tree_levels
        for r in range(tv.topLevelItemCount()):
            root = tv.topLevelItem(r)
            for k in range(root.childCount()):
                it = root.child(k)
                d = it.data(0, Qt.UserRole)
                if d and d[0] == "file" and d[1].path == path \
                        and (ref is None or d[1] is ref):
                    tv.setCurrentItem(it)
                    tv.scrollToItem(it)
                    return it
        return None

    def _expand_level_roots(self):
        """只展开 set / 伪根节点：每关的「设置」子节点默认收起。"""
        tv = self.tree_levels
        tv.collapseAll()
        for r in range(tv.topLevelItemCount()):
            tv.expandItem(tv.topLevelItem(r))

    def _refresh_level_list(self):
        """按当前的 levels.txt 重建关卡树（set 为根、关卡为叶子；
        每关的 branch / z / BG 作为它的下一层信息默认收起；
        scene / next / end 这类结构子段也列出来，灰字不可选）。"""
        tv = self.tree_levels
        if self.levels is None:
            return
        self._refresh_levels_btn()       # 列表一变就顺带更新“保存列表”状态
        tv.blockSignals(True)
        cur_path = self._cur_path
        cur_ref = self.doc.ref if self.doc is not None else None
        tv.clear()
        # 没有 set 的关卡（写在文件开头、set 之前的）挂到一个伪根下
        has_orphan = any(not e.set_name for e in self.levels.entries)
        orphan = None
        if has_orphan:
            orphan = QTreeWidgetItem(tv, ["（无 set）"])
            self._non_sel(orphan)
        roots = {"": orphan}
        for b in self.levels.set_blocks:
            txt = f"set {b.name}"
            if b.settings:
                txt += f"　[{len(b.settings)} 项设置]"
            r = QTreeWidgetItem(tv, [txt])
            r.setToolTip(0, "右键：修改 / 删除 / 添加基本设置，插入子段\n可选中并整体拖动重排")
            r.setData(0, Qt.UserRole, ("set", b.name))
            r.setData(0, Qt.UserRole + 1, "set")
            self._sel(r)
            roots[b.name] = r
        ent_by_line = {e.line: e for e in self.levels.entries}
        cur_root = orphan
        sel = None
        for i, ln in enumerate(self.levels.lines):
            c = ln.cmd()
            if c == "set":
                cur_root = roots.get(" ".join(ln.args()), cur_root)
            elif c == "file" and i in ent_by_line:
                e = ent_by_line[i]
                parent = roots.get(e.set_name, cur_root)
                if parent is None:
                    continue
                # 4.16-135：主行只留关卡名，branch / z / BG 作为它的
                # **下一层信息**挂成子节点并默认收起，一行塞太多东西太乱。
                # scene / next / end 是结构字段、不是 level 设置，仍挂在
                # set 根下，不进这一层（见下面的 c in (...) 分支）。
                it = QTreeWidgetItem(parent, [e.label])
                it.setToolTip(0, f"{e.path}\nz {e.zmin}~{e.zmax}"
                              + (f"\nset: {e.set_name}" if e.set_name else "")
                              + "\n双击：编辑 branch / z 范围")
                it.setData(0, Qt.UserRole, ("file", e))
                it.setData(0, Qt.UserRole + 1, "level")
                bits = []
                if e.branch:
                    bits.append(f"branch　{e.branch}")
                bits.append(f"z　{int(e.zmin)}~{int(e.zmax)}")
                bits.append(f"BG　{int(e.bgheight)}")
                for bit in bits:
                    sub = QTreeWidgetItem(it, [bit])
                    sub.setToolTip(
                        0, "这一关的设置；双击同样可以编辑 branch / z 范围")
                    # 复用 ("file", e)：双击子节点也能弹关卡设置窗口
                    sub.setData(0, Qt.UserRole, ("file", e))
                    self._non_sel(sub)
                if e.path == cur_path and (cur_ref is None or e is cur_ref
                                           or sel is None):
                    # 同路径可能有多份复制记录：优先精确匹配当前 LevelRef，
                    # 找不到时才保留第一份作为兼容回退。
                    sel = it
            elif c in ("scene", "end", "next"):
                # 结构子段：不是关卡，列出来只是让结构一眼看清；
                # 右键可删除该字段，scene 双击可改路径
                if cur_root is None:
                    continue
                it = QTreeWidgetItem(cur_root, [ln.raw.strip()])
                it.setToolTip(0, f"{c} 字段：右键删除，可拖动重排"
                              + ("，双击改路径" if c == "scene" else ""))
                it.setForeground(0, SUB_COLORS.get(c, MARK_DIM))
                it.setData(0, Qt.UserRole, ("sub", i, c))
                it.setData(0, Qt.UserRole + 1, "sub")
                self._sel(it)
        self._expand_level_roots()
        if sel is not None:
            tv.setCurrentItem(sel)
            tv.scrollToItem(sel)
        tv.blockSignals(False)

    # ---------------- set 段的编辑（右键菜单 / 新建按钮） ----------------
    def _on_levels_ctx(self, pos):
        """4.3 右键菜单：set 有「删除 set」「修改 set 设置」；
        结构子段可删；关卡条目可删记录，并能「添加」next/end/scene。"""
        tv = self.tree_levels
        it = tv.itemAt(pos)
        if it is None or self.levels is None:
            return
        data = it.data(0, Qt.UserRole)
        if not data:
            return
        m = QMenu(self)
        add_menu = None
        a_copy = a_new = a_new_front = None
        if data[0] == "set":
            b = self.levels.block_by_name(data[1])
            if b is None:
                return
            a_new_front = m.addAction("添加关卡（最前）")
            a_del = m.addAction("删除 set")
            a_edit = m.addAction("修改 set 设置…")
        elif data[0] == "sub":
            a_del = m.addAction(f"删除 {data[2]} 字段")
            a_edit = None
        else:
            a_del = m.addAction("删除这条关卡记录")
            a_copy = m.addAction("复制")
            a_edit = None
            # #148 关卡条目：加「添加」子菜单。next / end / scene 是
            # levels.txt 里 set 块的结构字段，不是关卡 TXT 本身。
            add_menu = QMenu("添加", m)
            a_new = add_menu.addAction("新关卡")
            for cmd in ("next", "end", "scene"):
                a = add_menu.addAction(cmd)
                a.setData(cmd)
            m.addMenu(add_menu)
        act = m.exec_(tv.viewport().mapToGlobal(pos))
        if act is None:
            return
        if act is a_del:
            if data[0] == "set":
                self._del_set(self.levels.block_by_name(data[1]))
            elif data[0] == "sub":
                self._del_sub_line(data[1], data[2])
            else:
                self._del_level_entry(data[1])
        elif act is a_copy:
            self.duplicate_level(data[1])
        elif act is a_new:
            self.new_level(after=data[1])
        elif act is a_new_front:
            self.new_level_front(self.levels.block_by_name(data[1]))
        elif a_edit is not None and act is a_edit:
            self._edit_set_settings(self.levels.block_by_name(data[1]))
        elif add_menu is not None and act.data() in ("next", "end", "scene"):
            self._add_level_sub(data[1], str(act.data()))

    def _add_level_sub(self, e, cmd):
        """#148 给关卡所属的 set 添加一条结构字段并写回 levels.txt。

        scene / next 需要参数，end 一般不带参数；用输入框问一次，留空
        就写一条不带参数的命令（之后可双击改）。add_sub 改的是
        levels.txt 的内存结构，_levels_edited() 会直接落盘 + 重建整棵树。
        """
        L = self.levels
        if L is None or e is None:
            return
        b = None
        for x in L.set_blocks:
            if x.name == (e.set_name or ""):
                b = x
                break
        if b is None and L.set_blocks:
            b = L.set_blocks[0]
        if b is None:
            QMessageBox.information(
                self, "添加字段",
                "当前 levels.txt 里没有 set 块，无法添加 " + cmd + " 字段。")
            return
        tip = {"scene": "scene 的 txt 路径（相对 data）",
               "next": "next 的目标（关卡路径 / set 名）",
               "end": "end 的参数（一般留空）"}.get(cmd, cmd)
        v, ok = QInputDialog.getText(
            self, "添加 " + cmd + " 字段", tip + "：", QLineEdit.Normal, "")
        if not ok:
            return
        args = v.split() if v.strip() else []
        self._snapshot()
        L.add_sub(b, cmd, args)
        self._levels_edited()
        self.status_tip(f"已添加 {cmd} 字段并写回 levels.txt")

    # ---- 4.2 双击编辑：关卡条目（branch / z）、scene 子段、set 设置 ----
    def _on_levels_dbl(self, item, _col=0):
        if item is None or self.levels is None:
            return
        data = item.data(0, Qt.UserRole)
        if not data:
            return
        if data[0] == "file":
            self._edit_level_entry(data[1])
        elif data[0] == "sub" and data[2] == "scene":
            self._edit_sub_line(data[1], data[2])
        elif data[0] == "set":
            self._edit_set_settings(self.levels.block_by_name(data[1]))

    def _edit_level_entry(self, e):
        """双击关卡条目：一个窗口里改 branch 和 z 范围（直接写 levels.txt）。"""
        if e is None or self.levels is None:
            return
        L = self.levels
        dlg = QDialog(self)
        dlg.setWindowTitle(f"关卡设置 — {e.label}")
        f = QFormLayout(dlg)
        ed_branch = QLineEdit(e.branch or "")
        ed_branch.setToolTip("分支标题；留空表示不写 branch 行")
        sp_zmin = QSpinBox()
        sp_zmax = QSpinBox()
        sp_bgh = QSpinBox()
        for sp in (sp_zmin, sp_zmax, sp_bgh):
            sp.setRange(0, 99999)
        sp_zmin.setValue(int(e.zmin))
        sp_zmax.setValue(int(e.zmax))
        sp_bgh.setValue(int(e.bgheight))
        f.addRow("branch", ed_branch)
        f.addRow("z 范围", self._row(QLabel("min"), sp_zmin,
                                    QLabel("max"), sp_zmax,
                                    QLabel("BG"), sp_bgh))
        f.addRow(QLabel("set：" + (e.set_name or "（无 set）")))
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(dlg.accept)
        bb.rejected.connect(dlg.reject)
        f.addRow(bb)
        if dlg.exec_() != QDialog.Accepted:
            return
        was_current = self.doc is not None and self.doc.ref is e
        self._snapshot()
        br = ed_branch.text().strip()
        file_line = e.line
        if e.branch_line is not None and 0 <= e.branch_line < len(L.lines) \
                and L.lines[e.branch_line].cmd() == "branch":
            if br:
                bl.write_line(L.lines[e.branch_line], "branch", [br])
            else:
                del L.lines[e.branch_line]
                if e.branch_line < file_line:
                    file_line -= 1
        elif br:
            L.lines.insert(e.line, bl.Line(bl.canon("branch", [br], "\t")))
            file_line += 1
        L._parse()
        # 同路径复制记录不能按 path 猜；branch 增删时同步修正 file 行号。
        e2 = next((x for x in L.entries if x.line == file_line), None)
        final_ref = e2
        if e2 is not None:
            L.set_entry_z(e2, sp_zmin.value(), sp_zmax.value(),
                          sp_bgh.value())
            final_ref = next((x for x in L.entries if x.line == e2.line), e2)
        self._levels_edited(current_ref=final_ref if was_current else None)

    def _edit_sub_line(self, li, cmd):
        """scene 等结构子段双击：改它的参数（scene 就是 txt 路径）。"""
        L = self.levels
        if L is None or not (0 <= li < len(L.lines)):
            return
        ln = L.lines[li]
        v, ok = QInputDialog.getText(
            self, f"修改 {cmd} 字段", "新值：", QLineEdit.Normal,
            " ".join(ln.args()))
        if not ok:
            return
        self._snapshot()
        bl.write_line(ln, cmd, v.split())
        L._parse()
        self._levels_edited()

    def _del_sub_line(self, li, cmd):
        L = self.levels
        if L is None or not (0 <= li < len(L.lines)):
            return
        r = QMessageBox.question(
            self, "删除字段", f"删掉这条 {cmd} 字段？")
        if r != QMessageBox.Yes:
            return
        self._snapshot()
        del L.lines[li]
        L._parse()
        self._levels_edited()

    # ---- 4.3 set 设置：弹窗键值表，增删改后直接应用 levels.txt ----
    def _edit_set_settings(self, b):
        if b is None:
            return
        dlg = SetSettingsDialog(self, b.name, b.settings)
        if dlg.exec_() != QDialog.Accepted:
            return
        self._apply_set_settings(b, dlg.result_settings())

    def _apply_set_settings(self, b, wanted):
        if b is None or self.levels is None:
            return
        name = b.name
        self._snapshot()
        cur = {k: list(v[1]) for k, v in
               (self.levels.block_by_name(name).settings.items())}
        for k, args in wanted.items():
            blk = self.levels.block_by_name(name)
            if blk is None:
                break
            if cur.get(k) != args:
                self.levels.set_setting(blk, k, args)
        for k in cur:
            if k in wanted:
                continue
            blk = self.levels.block_by_name(name)
            if blk is None:
                break
            self.levels.del_setting(blk, k)
        self._levels_edited()
        self.status_tip(f"set {name} 的设置已写入 levels.txt")

    def del_set_current(self):
        b = self._cur_set_block()
        if b is None:
            self.status_tip("没有可删除的 set")
            return
        self._del_set(b)

    def _del_set(self, b):
        """删除整个 set 段（set 行 + 设置 + 它下面所有 file / z / branch 行）。"""
        if b is None or self.levels is None:
            return
        L = self.levels
        start = b.line
        end = len(L.lines)
        for nb in L.set_blocks:
            if nb.line > start:
                end = nb.line
                break
        r = QMessageBox.question(
            self, "删除 set",
            f"删掉整个 set {b.name} 段？\n\n"
            f"（含 {len(b.entries)} 条关卡记录；关卡 txt 文件本身不删）")
        if r != QMessageBox.Yes:
            return
        self._snapshot()
        del L.lines[start:end]
        L._parse()
        self._levels_edited()
        if self._cur_path and not any(x.path == self._cur_path
                                      for x in L.entries):
            self._cur_path = ""
            it = self._first_level_item()
            if it is not None:
                self.tree_levels.setCurrentItem(it)
        self.status_tip(f"已删除 set {b.name}")

    def _levels_edited(self, current_ref=None):
        """levels.txt 改完的统一收尾：静默写盘、重建树、重挂 doc.ref。

        current_ref 用于复制 / 拖动后的精确记录；同一路径有多份时不能只按
        path 找回，否则当前关卡会悄悄切到另一份。成功写盘后同步存盘基线，
        保存按钮右边的「未保存」标记不会误报。
        """
        L = self.levels
        if L is None:
            return
        try:
            L.save()
        except Exception as ex:
            self._refresh_levels_btn()
            QMessageBox.warning(self, "写入失败", str(ex))
            return
        self._levels_saved = L.to_text()
        self._apply_video_defaults()
        if self.doc is not None and current_ref is not None:
            self.doc.ref = current_ref
            self._cur_path = current_ref.path
        path = self._cur_path
        self._refresh_level_list()
        if self.doc is not None and current_ref is None:
            for x in L.entries:
                if x.path == path:
                    self.doc.ref = x
                    break
        self._refresh_levels_btn()

    def _edit_set_setting(self, b, cmd):
        if b is None:
            return
        st = b.settings.get(cmd.lower())
        old = " ".join(st[1]) if st else ""
        v, ok = QInputDialog.getText(self, f"set {b.name}",
                                     f"{cmd} 的值：", QLineEdit.Normal, old)
        if not ok:
            return
        self._snapshot()
        self.levels.set_setting(b, cmd, v.split())
        self._levels_edited()
        self.status_tip(f"set {b.name}：{cmd} 已改为 {v.strip() or '（空）'}")

    def _del_set_setting(self, b, cmd):
        if b is None:
            return
        r = QMessageBox.question(
            self, "删除设置", f"删掉 set {b.name} 里的 {cmd} ？")
        if r != QMessageBox.Yes:
            return
        self._snapshot()
        self.levels.del_setting(b, cmd)
        self._levels_edited()
        self.status_tip(f"set {b.name}：已删除 {cmd}")

    def _add_set_setting(self, b):
        if b is None:
            return
        fields = list(bl.SET_FIELD_PRESETS)
        cmd, ok = QInputDialog.getItem(
            self, "添加设置字段",
            f"给 set {b.name} 加哪一条？（也可以直接输入别的字段名）",
            fields, 0, True)
        if not ok or not cmd.strip():
            return
        cmd = cmd.strip().split()[0]
        v, ok = QInputDialog.getText(self, cmd, "值：")
        if not ok:
            return
        self._snapshot()
        self.levels.set_setting(b, cmd, v.split())
        self._levels_edited()
        self.status_tip(f"set {b.name}：已添加 {cmd}")

    def _ins_set_sub(self, b, cmd):
        """往 set 末尾插一条 branch / scene / next / end。"""
        if b is None:
            return
        if cmd == "branch":
            v, ok = QInputDialog.getText(self, "插入 branch", "分支名：")
            args = v.split()
        elif cmd == "scene":
            v, ok = QInputDialog.getText(
                self, "插入 scene", "scene 的 txt 路径：")
            args = v.split()
        else:
            ok, args = True, []
        if not ok:
            return
        self._snapshot()
        self.levels.add_sub(b, cmd, args)
        self._levels_edited()
        self.status_tip(f"set {b.name}：已插入 {cmd}")

    def _del_level_entry(self, e):
        if e is None:
            return
        r = QMessageBox.question(
            self, "删除关卡",
            f"从 levels.txt 里删掉这条？\n\n{e.path}\n"
            "（只删 levels.txt 的记录，关卡文件本身不动）")
        if r != QMessageBox.Yes:
            return
        self._snapshot()
        self.levels.del_entry(e)
        self._levels_edited()
        if e.path == self._cur_path:
            self._cur_path = ""
            it = self._first_level_item()
            if it is not None:
                self.tree_levels.setCurrentItem(it)   # 触发载入下一关
        self.status_tip(f"已删除 {e.path}")

    def _cur_set_block(self):
        """当前选中关卡所属的 set（没有就取最后一个 set）。"""
        L = self.levels
        if L is None:
            return None
        if self.doc is not None and self.doc.ref is not None \
                and self.doc.ref.set_name:
            b = L.block_by_name(self.doc.ref.set_name)
            if b is not None:
                return b
        return L.set_blocks[-1] if L.set_blocks else None

    def new_set(self):
        """新建一个 set 段（名字随手起，设置在树里右键加）。"""
        if self.levels is None:
            self.status_tip("先载入 levels.txt")
            return
        name, ok = QInputDialog.getText(
            self, "新建 set", "set 名：", QLineEdit.Normal, "NewSet")
        if not ok or not name.strip():
            return
        self._snapshot()
        b = self.levels.add_set(name.strip())
        self._levels_edited()
        self._expand_level_roots()
        self.status_tip(f"已新建 set {b.name if b else name}"
                        "（右键可加 lives / credits 等设置）")

    def new_level(self, after=None):
        """导入一个已有 TXT；after 给定时固定插到该关卡后面。"""
        # 工具栏 clicked 会传 checked=False，它不是右键传来的 LevelRef。
        if not isinstance(after, bl.LevelRef):
            after = None
        self._add_level_from_dialog(after=after, front_block=None)

    def new_level_front(self, block):
        """在指定 set 的**最前面**加一个关卡（右键 set 用）。"""
        self._add_level_from_dialog(after=None, front_block=block)

    def _add_level_from_dialog(self, after=None, front_block=None):
        L = self.levels
        if L is None:
            self.status_tip("先载入 levels.txt")
            return
        if after is not None:
            b = (L.block_by_name(after.set_name) if after.set_name else None)
        elif front_block is not None:
            b = front_block
        else:
            b = self._cur_set_block()
        if b is None:
            self.status_tip("先新建一个 set")
            return
        root = os.path.dirname(self.levels_path or "")
        # 关卡文件通常都在 data/levels 下：拿第一条记录推一下
        ddir = root
        for e in L.entries:
            p = bl.resolve_path(self.root_dirs, e.path)
            if p:
                ddir = os.path.dirname(p)
                break
        # 这里是「导入已有关卡」，不是「另存为」：用打开文件对话框，既不
        # 创建空文件，也绝不会出现“是否替换已有文件”的确认。
        p, _ = QFileDialog.getOpenFileName(
            self, "选择要导入的关卡 txt", ddir,
            "关卡 txt (*.txt);;所有文件 (*)")
        if not p:
            return
        # levels.txt 里的 `file` 路径以**游戏根目录**（data 的上一级）为基准，
        # 必须写成 `data/levels/xxx.txt` 这种带 `data/` 前缀的形式；之前拿
        # data 目录本身当基准，结果少写 `data/`，游戏引擎读取会失败。
        game_root = os.path.dirname(root)
        try:
            rel = os.path.relpath(p, game_root).replace("\\", "/")
        except ValueError:                # 不同盘符：退回绝对路径
            rel = p.replace("\\", "/")
        self._snapshot()
        if front_block is not None:
            first = b.entries[0] if b.entries else None
            e = L.add_file(b, rel, before=first)
        else:
            e = L.add_file(b, rel, after=after)
        self._levels_edited()
        if e is not None:
            self._cur_path = ""
            self._select_entry(e.path, e)
            where = b.name if b is not None else "（无 set）"
            self.status_tip(f"已把 {rel} 加进 {where}")

    def duplicate_level(self, e):
        """在所选关卡后复制一份，branch / z 等专属设置一起复制。"""
        L = self.levels
        if L is None or not isinstance(e, bl.LevelRef):
            return
        was_current = self.doc is not None and self.doc.ref is e
        # 复制后空行会重排、行号会变：按 file 行对象身份找回原条目，
        # 不能再用 old_line 去对行号。
        orig_file_obj = (L.lines[e.line]
                         if 0 <= e.line < len(L.lines) else None)
        self._snapshot()
        new = L.duplicate_entry(e)
        if new is None:
            return
        original = None
        if orig_file_obj is not None:
            for x in L.entries:
                if L.lines[x.line] is orig_file_obj:
                    original = x
                    break
        self._levels_edited(current_ref=original if was_current else None)
        self._cur_path = ""
        self._select_entry(new.path, new)   # 同路径也精确选中复制出来的那份
        self.status_tip(f"已复制 {e.path}（含 branch / z 设置）")

    def move_level_entry(self, e, target, after=False):
        """拖动手柄落点：移动关卡及其设置，不弹任何确认或完成提示。"""
        L = self.levels
        if L is None or not isinstance(e, bl.LevelRef) \
                or not isinstance(target, bl.LevelRef) or e.line == target.line:
            return False
        moving_current = self.doc is not None and self.doc.ref is e
        self._snapshot()
        moved = L.move_entry(e, target, after=after)
        if moved is None:
            return False
        self._levels_edited(current_ref=moved if moving_current else None)
        return True

    def move_level_sub(self, line_idx, target_line_idx, after=False):
        """拖动结构子段（scene/next/end）落点：只移动 levels.txt 里的那一行。"""
        L = self.levels
        if L is None:
            return False
        self._snapshot()
        if L.move_sub_line(line_idx, target_line_idx, after=after) is None:
            return False
        self._levels_edited()
        return True

    def move_set_block_entry(self, name, target_name, after=False):
        """拖动 set 落点：整个 set 块（含关卡/子段）整体移动。"""
        L = self.levels
        if L is None:
            return False
        self._snapshot()
        if not L.move_set_block(name, target_name, after=after):
            return False
        self._levels_edited()
        return True

    # ---------------- 属性表 ----------------
    def refresh_props(self):
        self.tree_props.clear()
        d = self.doc
        if d is None:
            return
        for cmd in sorted(d.props, key=bl.ci_key):
            for i, a in d.props[cmd]:
                it = QTreeWidgetItem(self.tree_props, [cmd, " ".join(a)])
                it.setData(0, Qt.UserRole, i)
                # 4.8 值列可就地编辑（双击第 1 列进入编辑）
                it.setFlags(it.flags() | Qt.ItemIsEditable)
        self.tree_props.resizeColumnToContents(0)
        zmin, zmax, bg = d.z_range()
        with self._quiet():
            self.sp_zmin.setValue(int(zmin))
            self.sp_zmax.setValue(int(zmax))
            self.sp_bgh.setValue(int(bg))
        # 注意：这里**不能** _remember() —— refresh_props 也会被编辑后调用，
        # 一 _remember 就把“未保存”冲掉了。基线只在载入 / 保存成功时记。

    def _on_prop_picked(self, item, _prev):
        """选中关卡属性（level header）的某一条 → 源码框跳到那行并淡黄闪光。"""
        if item is None or self.doc is None or self._loading:
            return
        idx = item.data(0, Qt.UserRole)
        if not isinstance(idx, int) or idx < 0:
            return
        self._loading = True
        try:
            self.txt_objs.flash_line(idx, focus=False)
        finally:
            self._loading = False
        self._obj_line = self.txt_objs.textCursor().blockNumber()

    def edit_prop(self, item, col):
        """4.8 双击值列 → 直接在列表里改，不再弹输入框。"""
        if item is None or self.doc is None or col != 1:
            return
        self.tree_props.editItem(item, 1)

    def _on_prop_edited(self, item, col):
        """就地编辑结束：把新值写回那一行（多余参数照旧保留）。"""
        d = self.doc
        if d is None or item is None or col != 1 or self._loading:
            return
        idx = item.data(0, Qt.UserRole)
        if not isinstance(idx, int) or not (0 <= idx < len(d.lines)):
            return
        bl.write_line(d.lines[idx], item.text(0),
                      item.text(1).strip().split())
        d._parse()
        self.tree_props.blockSignals(True)
        try:
            self.refresh_props()
        finally:
            self.tree_props.blockSignals(False)
        self.canvas.update()

    def apply_z(self, silent=False):
        """把右下角的 zmin / zmax / BGheight 写回 levels.txt。

        silent=True（画布上拖 z 线松手时）不弹“已写回”提示。
        """
        if self.levels is None or self.doc is None or self.doc.ref is None:
            if not silent:
                QMessageBox.information(self, "z 范围",
                                        "关卡要来自 levels.txt 才能写回 z。")
            return
        e = self.doc.ref
        self._snapshot()          # z 改的是 levels.txt，撤销栈要带上它
        self.levels.set_entry_z(e, self.sp_zmin.value(), self.sp_zmax.value(),
                                self.sp_bgh.value())
        try:
            self.levels.save()
        except Exception as ex:
            QMessageBox.warning(self, "写入失败", str(ex))
            return
        self._levels_saved = self.levels.to_text()   # 已经落盘，清掉改动标记
        self._refresh_levels_btn()
        # set_entry_z 重建所有 LevelRef；没有 z 时会在 file 前插行并
        # 同步增加旧 e.line，所以先按行号精确找回，兼容同路径复制记录。
        for x in self.levels.entries:
            if x.line == e.line:
                self.doc.ref = x
                break
        else:
            for x in self.levels.entries:
                if x.path == e.path:
                    self.doc.ref = x
                    break
        self.canvas.update()
        if not silent:
            self.status_tip("已写回 levels.txt（z 范围）。")

    def drag_zline(self, which, z):
        """画布上拖 zmin / zmax 虚线：实时改右下角数值，画布跟着动。

        只改内存（含 levels.txt 的那条记录），松手时 apply_z 才真正写盘。
        """
        d = self.doc
        if d is None:
            return
        zmin, zmax, _ = d.z_range()
        z = int(round(z))
        if which == "min":
            zmin = min(max(0, z), int(zmax) - 1)
        else:
            zmax = max(min(999, z), int(zmin) + 1)
        q = self._quiet()
        with q:
            self.sp_zmin.setValue(int(zmin))
            self.sp_zmax.setValue(int(zmax))
        e = d.ref
        if e is not None:                  # 让画布立即反映（z_range 读的是它）
            e.zmin, e.zmax = int(zmin), int(zmax)
        self.canvas.update()

    def _z_live(self, _v=0):
        """z 范围数值框改动 → 画布即时预览（只改内存，不落盘）。

        「应用 z」才写回 levels.txt；这里先把 zmin / zmax / BGheight 同步到
        doc.ref 上让画布立刻重画，改起来能直接看到 zmin/zmax 虚线和可走区
        跟着动。
        """
        if self._loading or self.doc is None:
            return
        e = self.doc.ref
        if e is None:
            return
        e.zmin = self.sp_zmin.value()
        e.zmax = self.sp_zmax.value()
        e.bgheight = self.sp_bgh.value()
        self.canvas.update()

    # ---------------- 生成对象（文本编辑，所见即所得） ----------------
    @staticmethod
    def _diff_marks(old, new):
        """两份文本的差异行：增=绿 / 删=红 / 改=黄（和动画页对照模式同款）。"""
        a = old.splitlines()
        b = new.splitlines()
        marks = []
        for tag, i1, _i2, j1, j2 in difflib.SequenceMatcher(
                a=a, b=b, autojunk=False).get_opcodes():
            if tag == "equal":
                continue
            if tag == "insert":
                marks += [(j, FLASH_ADD) for j in range(j1, j2)]
            elif tag == "delete":
                marks.append((min(i1, max(0, len(b) - 1)), FLASH_DEL))
            else:                                  # replace
                marks += [(j, FLASH_MOD) for j in range(j1, j2)]
        return [m for m in marks if m[0] >= 0]

    def refresh_objs(self, keep_sel=True, flash=False):
        """把关卡文本刷进编辑器 + 重算错误行标记。

        结构化编辑（按钮 / 画布拖动）改的是 doc，这里把 doc 倒回编辑器；
        编辑器里敲的字由 _sync_obj_text 走反方向。
        flash=True：结构化编辑后调用——文本对应行跳转 + 闪光动画
        （绿=增 红=删 黄=改，和动画编辑页的对照模式一致）。
        """
        d = self.doc
        txt = d.to_text() if d is not None else ""
        old = self.txt_objs.toPlainText()
        if old != txt:
            marks = self._diff_marks(old, txt) if flash else []
            # 屏蔽信号：setPlainText 会把光标弹回第 0 行，
            # 不能让它触发 _on_obj_cursor（选对象 / 同步）
            self.txt_objs.blockSignals(True)
            self.txt_objs.setPlainText(txt)
            self.txt_objs.blockSignals(False)
            self._obj_line = -1
            if marks:
                # flash 会移动光标：挡一下 _on_obj_cursor / _pick_obj_at_line，
                # 免得跳行被当成“用户点了那一行”去改选中对象
                self._loading = True
                try:
                    self.txt_objs.flash_lines(marks, focus=False)
                finally:
                    self._loading = False
                self._obj_line = self.txt_objs.textCursor().blockNumber()
        self._update_obj_marks()
        self._refresh_obj_dirty()

    def _update_obj_marks(self):
        """编辑器里的错误行标记 + 底下那行错误汇总。

        - spawn 的实体在库里找不到 → 红底
        - spawn 的 z 不在可走范围 → 红底
        - group 的 min 和组内实际实体数不符 → 黄底
        """
        d = self.doc
        marks, msgs, tips = [], [], {}
        if d is not None:
            zmin, zmax, _ = d.z_range()
            _sd, vert = d.scroll_dir()
            for i, o in enumerate(d.objects):
                if o.cmd == "spawn":
                    why = []
                    # #145 竖向卷轴不判 z 越界（z 范围随上下滚动）
                    if not vert and o.z_out(zmin, zmax):
                        why.append(f"z={o.z} 不在可走范围 "
                                   f"{int(zmin)}~{int(zmax)}")
                    if self.canvas._ent_bad(o.name):
                        why.append(self._ent_reason_of(o.name)
                                   or "实体未找到")
                    if why:
                        marks.append((o.line, ERR_BG))
                        why_txt = f"{o.name} — " + "；".join(why)
                        tips[o.line] = why_txt
                        msgs.append(f"行{o.line + 1}：" + why_txt)
                elif o.cmd == "group" and o.args:
                    n = len(d.group_members(i))
                    mn = bl._i(o.args[0])
                    if mn != n:
                        marks.append((o.line, NOTE_BG))
                        tips[o.line] = (f"group min {mn} "
                                        f"≠ 组内实体数 {n}")
                        msgs.append(f"行{o.line + 1}：" + tips[o.line])
        self.txt_objs.set_error_lines(marks)
        # 4.7 不再铺一行灰字汇总：逐行报错留着给 hover tooltip 用。
        self._obj_err_tips = tips

    def _on_obj_cursor(self):
        """光标换行 = 上一行改完了：先把文本倒回文档，再选光标所在对象。"""
        if self.doc is None or self._loading:
            return
        line = self.txt_objs.textCursor().blockNumber()
        if line == self._obj_line:
            return
        self._obj_line = line
        self._sync_obj_text()          # push=True：改动前的状态进撤销栈
        self._pick_obj_at_line(line)

    def _sync_obj_text(self, push=True):
        """把编辑器文本倒回文档（编辑器才是最终依据）。

        push=True：把改动前的文档压进撤销栈（光标换行触发的同步）；
        push=False：只倒文本不压栈（结构化编辑前先对齐当前状态）。
        """
        d = self.doc
        if d is None:
            return False
        txt = self.txt_objs.toPlainText()
        if txt == d.to_text():
            return False
        if push:
            cur = self._cur_snap()
            if not (self._undo and self._undo[-1] == cur):
                self._undo.append(cur)
                if len(self._undo) > 100:
                    self._undo.pop(0)
                self._redo.clear()
        d.load_text(txt, d.path)
        if self.canvas.sel is not None and \
                self.canvas.sel >= len(d.objects):
            self.canvas.sel = None
        self.canvas._imgs.clear()      # 画布贴图缓存按内容失效
        self.refresh_props()
        self._update_obj_marks()
        self.canvas.update()
        return True

    def _pick_obj_at_line(self, line):
        """光标在第 line 行 → 选中它所属的对象 / wall（不动画布视野、
        不把编辑器光标拽走）。"""
        d = self.doc
        if d is None:
            return
        # 先看是不是 wall 行：选中墙 + 切到墙编辑表单
        for idx, _a in d.walls():
            if idx == line:
                if self.canvas.wall_sel != idx:
                    self.select_wall(idx)
                return
        for i, o in enumerate(d.objects):
            if o.line <= line <= o.end_line:
                if i != self.canvas.sel:
                    self.select_object(i, from_canvas=True,
                                       jump_editor=False)
                return

    def _on_obj_ctx(self, pos):
        """编辑器右键：插入模板（生成点 / group / wait）。"""
        d = self.doc
        if d is None:
            return
        m = QMenu(self)
        a_sp = m.addAction("插入生成点…（选实体）")
        a_gr = m.addAction("插入 group（group 2 1）")
        a_wt = m.addAction("插入 wait（at 当前滚动位置）")
        act = m.exec_(self.txt_objs.viewport().mapToGlobal(pos))
        if act == a_sp:
            self._insert_spawn_tpl()
        elif act == a_gr:
            self._insert_lines(["group\t2 1"])
        elif act == a_wt:
            at = int(self.canvas.scroll_x + self.canvas.view_w() * 0.4)
            self._insert_lines(["wait", f"\tat\t{at}"])

    def _insert_spawn_tpl(self):
        names = self._entity_names()
        if names:
            name, ok = QInputDialog.getItem(self, "插入生成点",
                                            "选一个实体：", names, 0, False)
            if not ok:
                return
        else:
            name, ok = QInputDialog.getText(self, "插入生成点", "实体名：")
            if not ok or not name.strip():
                return
            name = name.strip()
        z = int(self._mid_z())
        at = int(self.canvas.scroll_x + self.canvas.view_w() * 0.4)
        self._insert_lines([f"spawn\t{name}",
                            f"\tcoords\t160 {z} 0",
                            f"\tat\t{at}"])

    def _insert_lines(self, lines):
        """在光标所在行上方插入模板行，并把光标放到最后一行。"""
        cur = self.txt_objs.textCursor()
        blk = cur.block()
        c = QTextCursor(blk)
        c.movePosition(QTextCursor.StartOfBlock)
        c.insertText("\n".join(lines) + "\n")
        self._obj_line = -1              # 强制下次换行时重新同步
        self._sync_obj_text()            # 模板立刻生效（画布 / 标记更新）
        self._pick_obj_at_line(c.blockNumber())

    def _place_btn_all(self):
        """把「显示全部」按钮钉在画布底部中间（画布缩放时也要跟着）。"""
        b = self.btn_all
        b.adjustSize()
        b.move(max(0, (self.canvas.width() - b.width()) // 2),
               max(0, self.canvas.height() - b.height()
                   - 14 - RULER_H))   # 4.10 别压住底部标尺带

    def select_group(self, i):
        """点画布上的 group 条 → 只看这一组的实体。

        i：group 对象下标；NOGROUP = 「无组」伪组（任何 group 之前的实体）；
        None = 全部显示。
        """
        if i not in (None, NOGROUP) and (self.doc is None or not
                                         (0 <= i < len(self.doc.objects))):
            return
        self.canvas.group_sel = i
        if i is None:
            self.lbl_group.setText("显示全部")
            self.btn_all.setVisible(False)
        elif i == NOGROUP:
            n = sum(1 for k, _x, _y in self.canvas.spawn_places())
            self.lbl_group.setText(f"只看 无组（开头没归组的实体，{n} 个）")
            self.btn_all.setVisible(True)
            self._place_btn_all()
        else:
            o = self.doc.objects[i]
            n = sum(1 for k, _x, _y in self.canvas.spawn_places())
            g = f"G{self.doc.group_no(i) + 1} " if o.cmd == "group" else ""
            self.lbl_group.setText(f"只看 {g}{o.group_label or o.cmd}"
                                   f"（{n} 个）")
            self.btn_all.setVisible(True)
            self._place_btn_all()
        self.refresh_objs()
        self.canvas.update()

    def toggle_layout(self):
        """在“实际位置”和“按组排列”之间切（Ctrl+R 同一个入口）。

        只换排法，**缩放与滚动都原地不动**（stay where you are）——
        想看整体请按「适应窗口」。
        """
        self.canvas.layout = "col" if self.canvas.layout == "pos" else "pos"
        self.btn_layout.setChecked(self.canvas.layout == "col")
        self.btn_layout.setText("按组排列" if self.canvas.layout == "col"
                                else "实际位置")
        self.refresh_objs()          # z 越界警告只在实际位置模式标
        self.canvas.update()

    def eventFilter(self, obj, ev):
        """4.7 关卡源码框 hover 到红 / 黄底报错行时，用 tooltip 给出原因。"""
        if obj is self.txt_objs.viewport() \
                and ev.type() == QEvent.MouseMove:
            self._show_obj_err_tip(ev.pos())
        return super().eventFilter(obj, ev)

    def _show_obj_err_tip(self, pos):
        cur = self.txt_objs.cursorForPosition(pos)
        tip = (getattr(self, "_obj_err_tips", None) or {}).get(
            cur.blockNumber())
        vp = self.txt_objs.viewport()
        if tip:
            QToolTip.showText(vp.mapToGlobal(pos), tip, vp)
        else:
            QToolTip.hideText()

    def keyPressEvent(self, e):
        if e.modifiers() & Qt.ControlModifier and e.key() == Qt.Key_R:
            self.toggle_layout()
            return
        # Q 恢复显示：画布 keyPressEvent 会转发到这里，和点击按钮完全同路。
        if e.key() == Qt.Key_Q and not e.modifiers() & (
                Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier):
            self.restore_view()
            e.accept()
            return
        # W 开关画墙模式（和「画墙」按钮等价；再按一次退出）
        if e.key() == Qt.Key_W and not e.modifiers() & (
                Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier):
            self.btn_newwall.toggle()
            return
        # E 开关「画面框」模式（等价于点「画面框」按钮）
        if e.key() == Qt.Key_E and not e.modifiers() & (
                Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier):
            self.btn_viewbox.toggle()
            return
        # Delete 按当前选中对象分派：墙 → 删除墙；生成点 → 删除生成点
        if e.key() == Qt.Key_Delete and not e.modifiers() & (
                Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier):
            if self.canvas.wall_sel is not None:
                self.del_wall()
            elif self.canvas.sel is not None:
                self.del_spawn()
            return
        # 4.9 方向键不再需要按住 Alt：只要选中了一个实体条目，直接按
        # ←/→ 换组、↑/↓ 逐个看生成对象。焦点在文本 / 数值编辑控件里时
        # 不抢（光标移动、调值优先）；Alt 仍兼容（按住也走同一套）。
        if e.key() in (Qt.Key_Left, Qt.Key_Right,
                       Qt.Key_Up, Qt.Key_Down) \
                and not (e.modifiers() & Qt.ControlModifier) \
                and self.canvas.sel is not None:
            fw = QApplication.focusWidget()
            if not isinstance(fw, (QTextEdit, QLineEdit, QSpinBox,
                                   QComboBox, QTableWidget)):
                if e.key() == Qt.Key_Left:
                    self.step_group(-1)
                    return
                if e.key() == Qt.Key_Right:
                    self.step_group(1)
                    return
                if e.key() == Qt.Key_Up:
                    self.step_object(-1)
                    return
                self.step_object(1)
                return
        if e.key() == Qt.Key_Escape:
            if self.canvas.wall_draw:      # 先退出画墙模式
                self.btn_newwall.setChecked(False)
                return
            if self.canvas.wall_sel is not None:
                self.select_wall(None)
                return
        super().keyPressEvent(e)

    def _hide_obj_forms(self):
        """4.16-136 没有明确选中任何实体 / group / wall 时，右下角三块
        属性控件全部隐藏。

        以前即使 i 是 None 也会把 gb_obj 显示出来并填上一次的对象值，
        用户没选东西却看到可编辑的表单，一改就误写回关卡文本。
        """
        self.gb_obj.setVisible(False)
        self.gb_group.setVisible(False)
        self.gb_wall.setVisible(False)

    def select_object(self, i, from_canvas=False, jump_editor=True):
        d = self.doc
        o = d.objects[i] if (d is not None and i is not None
                             and 0 <= i < len(d.objects)) else None
        self.canvas.sel = i
        self.canvas.wall_sel = None           # 生成点和墙二选一
        self.gb_wall.setVisible(False)
        if o is None:
            # 没选中任何对象（含 i=None / 下标失效）：一块属性控件都不留
            self._hide_obj_forms()
            if not from_canvas:
                self.canvas.update()
            return
        if o.cmd == "group":
            # group 用自己的参数表单（最小 / 最大实体数、at）
            self.gb_obj.setVisible(False)
            self.gb_group.setVisible(True)
            self.fill_group_form(i)
        else:
            self.gb_obj.setVisible(True)     # 选对象才显示对象属性
            self.gb_group.setVisible(False)
            self.fill_form(i)
        if o is not None and jump_editor:
            # 编辑器跳到这个对象所在的行（不抢焦点）
            self.txt_objs.flash_line(o.line, focus=False)
        if not from_canvas:
            self.canvas.update()

    # ---------------- 标签（group / wait / light …）选择 / 拖动 ----------------
    def select_marker(self, i):
        """4.10 点选非 group 标签：定位源码行并选中，不动属性表单。

        wait / light / shadowopacity 这些没有自己的属性表单，走
        select_object 会去填 spawn 的表单，所以单独给一个轻量选中。
        """
        d = self.doc
        if d is None or not (0 <= i < len(d.objects)):
            return
        o = d.objects[i]
        self.canvas.sel = i
        self.canvas.wall_sel = None
        self._hide_obj_forms()
        try:
            self.txt_objs.flash_line(o.line, focus=False)
        except Exception:
            pass
        self.canvas.update()

    def set_marker_at(self, i, at, flash=True):
        """4.10 拖标签实时改 at：写回 doc → 源码框黄闪 + 数字更新。

        只有整数 at 真的变了才刷新，避免每像素都重建文本 / 闪一次。
        返回对象的新下标（_parse 后索引可能变）。
        """
        d = self.doc
        if d is None or not (0 <= i < len(d.objects)):
            return i
        o = d.objects[i]
        if o.at is None:
            return i
        v = max(0, int(round(at)))
        if int(round(o.at)) == v:
            return i
        line = o.line
        o2 = d.set_obj_prop(o, "at", [str(v)])
        try:
            ni = d.objects.index(o2)
        except (ValueError, AttributeError):
            ni = next((k for k, x in enumerate(d.objects)
                       if x.line == line), i)
        self.canvas.sel = ni
        self.refresh_objs(flash=flash)
        self.canvas.update()
        return ni

    # ---------------- 快捷键导航（方向键） ----------------
    def _group_idxs(self):
        """所有 group 对象的下标。"""
        d = self.doc
        if d is None:
            return []
        return [i for i, o in enumerate(d.objects) if o.cmd == "group"]

    def _group_list(self):
        """可单独查看的组（按出现顺序）：开头有无组实体就先排「无组」伪组。"""
        return ([NOGROUP] if self.canvas._ungrouped() else []) \
            + self._group_idxs()

    def _group_members(self, g):
        """组 g 名下的 spawn 下标（g == NOGROUP 时取无组实体）。"""
        if g == NOGROUP:
            return self.canvas._ungrouped()
        return [i for i in self.doc.group_members(g)
                if self.doc.objects[i].cmd == "spawn"]

    def _group_label_of(self, g):
        return "无组" if g == NOGROUP else self.doc.objects[g].group_label

    def step_group(self, delta):
        """Alt+← / Alt+→：只看上一组 / 下一组（含开头的「无组」伪组）。"""
        groups = self._group_list()
        if not groups:
            self.status_tip("这个关卡里没有 group")
            return
        cur = self.canvas._gs()
        if cur is None or cur not in groups:
            i = groups[0]
        else:
            k = min(max(groups.index(cur) + delta, 0), len(groups) - 1)
            i = groups[k]
        self.select_group(i)
        # 顺手选中这个组的第一个实体：右上角源码框跟着跳到那一行；
        # 空组没有实体可选，就选中 group 标记本身。
        mem = self._group_members(i)
        pick = mem[0] if mem else (None if i == NOGROUP else i)
        if pick is not None:
            self.select_object(pick)
            self.focus_object(pick)
        self.status_tip(f"只看 {self._group_label_of(i)}"
                        f"（第 {groups.index(i) + 1}/{len(groups)} 组）")

    def step_object(self, delta):
        """Alt+↑ / Alt+↓：看前一个 / 后一个生成对象（没选中就看第一个）。

        组过滤生效时只在这一组里走；越过组尾（Alt+↓）跨到下一组、越过组头
        （Alt+↑）跨到上一组。没过滤组就全局逐个看。
        """
        d = self.doc
        if d is None:
            return
        g = self.canvas._gs()
        if g is not None:
            mem = self._group_members(g)
            cur = self.canvas.sel
            if cur in mem:
                k = mem.index(cur) + delta
                if 0 <= k < len(mem):            # 组内正常走
                    self.select_object(mem[k])
                    self.focus_object(mem[k])
                    return
                self._step_group_edge(delta)     # 越过组边界 → 跨组
                return
            if mem:                              # 选的不在这组：先落在组内
                pick = mem[0] if delta > 0 else mem[-1]
                self.select_object(pick)
                self.focus_object(pick)
                return
            self._step_group_edge(delta)         # 空组：直接跨组
            return
        idxs = [i for i, o in enumerate(d.objects) if o.cmd == "spawn"]
        if not idxs:
            return
        cur = self.canvas.sel
        if cur not in idxs:
            i = idxs[0]
        else:
            k = min(max(idxs.index(cur) + delta, 0), len(idxs) - 1)
            i = idxs[k]
        self.select_object(i)             # 选中（编辑器同步跳行）
        self.focus_object(i)              # 画布也定位过去

    def _step_group_edge(self, delta):
        """组内走到头了：跨到相邻组，选它第一个（↓）/ 最后一个（↑）实体。"""
        groups = self._group_list()
        if not groups:
            return
        cur = self.canvas._gs()
        if cur in groups:
            k = groups.index(cur) + delta
            if not (0 <= k < len(groups)):
                return                           # 已经在边界组了，不动
            g = groups[k]
        else:
            g = groups[0] if delta > 0 else groups[-1]
        self.select_group(g)
        mem = self._group_members(g)
        if mem:
            pick = mem[0] if delta > 0 else mem[-1]
            self.select_object(pick)
            self.focus_object(pick)
        elif g != NOGROUP:
            self.select_object(g)                # 空组：选中 group 标记本身

    def reorder_object(self, i, steps):
        """把生成点 i 在**同一个 group 内**挪 steps 位（正 = 更晚生成）。"""
        if self.doc is None or not steps:
            return i
        self._snapshot()
        k = 1 if steps > 0 else -1
        for _ in range(abs(steps)):
            ni = self.doc.move_object_order(i, k)
            if ni == i:                   # 挪不动了（到头了 / 跨组）
                break
            i = ni
        self.canvas.sel = i
        self.refresh_objs(flash=True)
        self.canvas.update()
        self.status_tip(f"已挪到组内第 {self.canvas._col_order_of(i) + 1} 位"
                        "（#n 就是生成顺序）")
        return i

    def _toggle_para(self, on):
        self.canvas.para_follow = bool(on)
        self.canvas.update()

    # ---------------- HUD（并入关卡编辑） ----------------
    def _hud_panel(self):
        """懒建 HUD 编辑面板（对话框里用；和关卡页共用 data 目录）。

        面板会被加进 HUD 编辑对话框的布局里，对话框关闭销毁时会把子
        控件一起删掉；所以打开时要从对话框里摘出来重挂到关卡页，
        这里再做一次存活检查，访问被销毁的对象会 RuntimeError，直接重建。
        """
        p = getattr(self, "_hud_editor", None)
        try:
            if p is not None:
                p.bor = self.bor          # 探测对象是否还活着
        except RuntimeError:
            p = None
        if p is None:
            p = HudPanel(self.main)
            p.bor = self.bor
            self._hud_editor = p
        return p

    def _hud_lock_icon(self, *_a):
        self.btn_hud_lock.setText("🔒" if self.btn_hud_lock.isChecked()
                                  else "🔓")

    def _hud_overlay(self):
        """关卡画布上的 HUD 叠层（只显示 + 点选，不拖动）。"""
        ov = getattr(self, "_hud_overlay_c", None)
        if ov is None:
            ov = HudCanvas(self._hud_panel())
            ov.overlay = True
            ov.overlay_dbl = self._hud_overlay_dbl
            ov.lock_check = lambda: self.btn_hud_lock.isChecked()
            ov.setParent(self.canvas)
            ov.hide()
            self._hud_overlay_c = ov
        return ov

    def _hud_entity_combos(self):
        """把 HUD 面板扫出的 玩家/敌方 实体镜像到关卡页两个下拉里。"""
        hp = self._hud_panel()
        for src, dst in ((hp.cmb_player_ent, self.cmb_hud_player),
                         (hp.cmb_enemy_ent, self.cmb_hud_enemy)):
            cur = dst.currentText()
            dst.blockSignals(True)
            dst.clear()
            for i in range(src.count()):
                dst.addItem(src.itemText(i))
            if cur:
                j = dst.findText(cur)
                if j >= 0:
                    dst.setCurrentIndex(j)
            dst.blockSignals(False)
        hp._player_ent_name = self.cmb_hud_player.currentText() or ""
        hp._enemy_ent_name = self.cmb_hud_enemy.currentText() or ""

    def _on_hud_ent_combo(self, *_a):
        """关卡页切换 玩家/敌方 实体下拉：画布上的 HUD 立即跟着换。

        前提约定：只有 HUD **编辑窗口打开**期间关卡画布才不跟着动；
        平时在关卡页换实体必须同步刷新叠层。
        """
        hp = self._hud_panel()
        hp._player_ent_name = self.cmb_hud_player.currentText() or ""
        hp._enemy_ent_name = self.cmb_hud_enemy.currentText() or ""
        try:
            hp._load_ent_overrides(hp._player_ent_name, "player")
            hp._load_ent_overrides(hp._enemy_ent_name, "enemy")
            hp._refresh_player_elems()
            hp._refresh_enemy_elems()
        except Exception:
            pass
        ov = self._hud_overlay()
        if ov.isVisible():
            ov.update()

    def _toggle_hud(self, on):
        ov = self._hud_overlay()
        ov.setVisible(bool(on))
        if on:
            hp = self._hud_panel()
            try:
                hp.auto_sync()
            except Exception:
                pass
            self._hud_entity_combos()
            self._place_hud_overlay()

    def _place_hud_overlay(self):
        """把 HUD 叠层放到画面框上（画面框 = 游戏屏幕）。"""
        ov = self._hud_overlay()
        c = self.canvas
        if not ov.isVisible() or c.doc is None:
            return
        x, _z = c.vb_value()
        vw, vh = c.vw(), c.vh()
        x0 = int(c.sx(x))
        y0 = int(c.sy(_z))
        w = int(vw * c.zoom)
        h = int(vh * c.zoom)
        ov.setGeometry(x0, y0, max(40, w), max(40, h))
        ov.update()

    def open_hud_editor(self, ent_which=None):
        """弹出 HUD 编辑窗口（原 HUD 标签页的功能）。"""
        hp = self._hud_panel()
        try:
            hp.auto_sync()
        except Exception:
            pass
        # 选中的玩家/敌方实体带上
        self._hud_entity_combos()
        if ent_which == "player":
            name = self.cmb_hud_player.currentText()
            i = hp.cmb_player_ent.findText(name)
            if i >= 0:
                hp.cmb_player_ent.setCurrentIndex(i)
        elif ent_which == "enemy":
            name = self.cmb_hud_enemy.currentText()
            i = hp.cmb_enemy_ent.findText(name)
            if i >= 0:
                hp.cmb_enemy_ent.setCurrentIndex(i)
        dlg = QDialog(self)
        dlg.setWindowTitle("HUD 编辑")
        dlg.resize(1280, 800)
        lay = QVBoxLayout(dlg)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(hp)
        # 上次关窗时面板被摘出并 hide 了：重新加回布局要显式 show，
        # 否则第二次打开只剩「关闭」按钮、面板区全空
        hp.show()
        btn = QPushButton("关闭")
        btn.clicked.connect(dlg.accept)
        lay.addWidget(btn)

        def _keep_hp(_r):
            # 关窗时把 HUD 面板从对话框里摘出来：对话框销毁时会连子
            # 控件一起删，不摘的话 _hud_editor 就变成悬空对象，
            # 下次 _hud_entity_combos 直接 RuntimeError。
            try:
                lay.removeWidget(hp)
                hp.setParent(self)
                hp.hide()
            except RuntimeError:
                pass

        dlg.finished.connect(_keep_hp)
        dlg.exec_()
        # 退出窗口后：显示 HUD 开着就刷新关卡画布上的 HUD
        if self.ck_hud.isChecked():
            ov = self._hud_overlay()
            ov.update()

    def _hud_overlay_dbl(self, key):
        """关卡画布上双击 HUD 组件 → 打开 HUD 编辑并选中对应实体。"""
        which = "enemy" if str(key).startswith("e_") else "player"
        self.open_hud_editor(which)

    def toggle_viewbox(self, on):
        self.canvas.show_viewbox = bool(on)
        self.canvas.update()

    # ---------------- 墙（wall）编辑 ----------------
    def wall_text_sync(self, idx=None, flash=True):
        """画墙 / 改墙之后：把 doc 倒回右上角关卡文本，并跳到那一行。

        墙的参数改的是 doc 里的那一行，这里顺手让文本跟着变（带改动
        行闪光），光标跳到 wall 所在行——改哪儿一眼就能对上。
        """
        self.refresh_objs(flash=flash)
        if idx is None:
            idx = self.canvas.wall_sel
        if idx is not None:
            self.txt_objs.flash_line(idx, focus=False)

    def wall_args(self, idx):
        """按行号取 wall 的参数（行号就是身份，改写不挪位置）。"""
        d = self.doc
        if d is None:
            return None
        for i, a in d.walls():
            if i == idx:
                return list(a)
        return None

    def select_wall(self, idx):
        """选中某个 wall（传它的行号；None = 取消选择）。"""
        if idx is not None and self.wall_args(idx) is None:
            idx = None
        if idx is not None:
            self.canvas.sel = None            # 生成点和墙二选一
        self.canvas.wall_sel = idx
        self.gb_wall.setVisible(idx is not None)
        if idx is None:
            # 取消选墙：只有确实还选中着对象 / group 才恢复对应表单；
            # 什么都没选就全部隐藏（4.16-136）
            d = self.doc
            i = self.canvas.sel
            o = d.objects[i] if (d is not None and i is not None
                                 and 0 <= i < len(d.objects)) else None
            if o is None:
                self._hide_obj_forms()
            else:
                is_g = o.cmd == "group"
                self.gb_obj.setVisible(not is_g)
                self.gb_group.setVisible(is_g)
        else:
            self.gb_obj.setVisible(False)     # 编辑墙的时候不显示对象属性
            self.gb_group.setVisible(False)
        self.fill_wall_form(idx)
        self.canvas.update()

    def toggle_wall_draw(self, on):
        self.canvas.wall_draw = bool(on)
        self.canvas.setCursor(Qt.CrossCursor if on else Qt.ArrowCursor)
        self.canvas.update()

    def fill_wall_form(self, idx):
        """把选中 wall 的参数填进表单（不触发 apply_wall）。"""
        a = self.wall_args(idx) if idx is not None else None
        if a is None:
            return
        vals = [bl._i(v) for v in a] + [0] * (9 - len(a))
        self._wall_clamped = False
        with self._quiet():
            for k, v in zip(("x", "z", "ul", "ll", "ur", "lr", "dep",
                             "alt", "type"), vals[:9]):
                if self._set_spin(self._wsp[k], v):
                    self._wall_clamped = True

    def apply_wall(self):
        """表单改了 → 写回那一行（多余参数如 alt / type 照旧保留）。"""
        if self._loading or self.doc is None:
            return
        idx = self.canvas.wall_sel
        a = self.wall_args(idx)
        if a is None:
            return
        if getattr(self, "_wall_clamped", False):
            self.status_tip("这堵墙有参数超出数值框范围，表单暂不写回"
                            "（要改请直接改文本）")
            return
        new = [str(self._wsp[k].value())
               for k in ("x", "z", "ul", "ll", "ur", "lr", "dep",
                         "alt", "type")]
        # 始终写满 9 个参数：旧关卡 / 老代码建的墙常常只写到 dep（7 个），
        # 若按 len(a) 截断，表单里调 alt(height) / type 根本写不回文本，
        # 看起来就是「改了没效果」。第 9 个以后的额外参数原样保留。
        new = new + [str(x) for x in a[9:]]
        self._snapshot()
        self.doc.set_line_args(idx, "wall", new)
        self.refresh_props()
        self.wall_text_sync(idx)
        self.canvas.update()

    def drag_wall_handle(self, idx, hid, cur, start, orig):
        """拖选中墙的把手（hid：0左上 1右上 2右下 3左下 4底边中点整体移）。

        全部按「按下时的位移」算（点在把手边缘也不会让墙先跳一下），
        且始终从按下时的参数（orig）出发，避免逐像素累积的取整漂移。
        """
        a = list(orig)
        if len(a) < 7:
            return
        dx, dz = cur[0] - start[0], cur[1] - start[1]
        x, z = bl._f(a[0]), bl._f(a[1])
        dep = bl._f(a[6])
        if hid == 0:                       # 左上：改 ul 与 depth（底边不动）
            a[2] = str(int(round(bl._f(a[2]) + dx)))
            a[6] = str(max(1, int(round(dep - dz))))
        elif hid == 1:                     # 右上：改 ur 与 depth
            a[4] = str(int(round(bl._f(a[4]) + dx)))
            a[6] = str(max(1, int(round(dep - dz))))
        elif hid in (2, 3):                # 下边两个角：改 ll/lr，纵向整底边跟着走
            k = 5 if hid == 2 else 3       # （上边不动，depth 自动跟着变）
            a[k] = str(int(round(bl._f(a[k]) + dx)))
            nd = max(1.0, dep + dz)
            a[1] = str(int(round(z + nd - dep)))
            a[6] = str(int(round(nd)))
        elif hid == 4:                     # 底边中点：整面墙跟着动
            a[0] = str(int(round(x + dx)))
            a[1] = str(int(round(z + dz)))
        self.doc.set_line_args(idx, "wall", a)
        self.fill_wall_form(idx)
        self.refresh_props()
        self.canvas.update()

    def move_wall(self, idx, orig, dx, dz):
        """整体拖动墙（dx/dz 是从按下时算的总位移）。"""
        a = list(orig)
        if len(a) < 2:
            return
        a[0] = str(int(round(bl._f(a[0]) + dx)))
        a[1] = str(int(round(bl._f(a[1]) + dz)))
        self.doc.set_line_args(idx, "wall", a)
        self.fill_wall_form(idx)
        self.refresh_props()
        self.canvas.update()

    def add_wall(self, rect):
        """画墙模式松手：矩形 → 一道新墙（四角 0/0/w/w，上边 = 矩形上边）。"""
        d = self.doc
        if d is None:
            return
        x0, z0, x1, z1 = rect
        w, dep = int(abs(x1 - x0)), int(abs(z1 - z0))
        if w < 4 or dep < 2:
            return                        # 太小当成误点，不建
        x = int(min(x0, x1))
        z = int(max(z0, z1))              # 底边 = 矩形的下边
        self._snapshot()
        # 至少写到 alt(height)，默认 0；顺手把 type 也写上（默认 0），
        # 这样表单里的 height / type 以后都能直接改并写回，不会因为
        # 参数个数不够被截断。
        idx = d.add_terrain("wall", [str(x), str(z), "0", "0",
                                     str(w), str(w), str(dep),
                                     "0", "0"])
        self.refresh_props()
        self.select_wall(idx)
        self.wall_text_sync(idx)
        self.status_tip("已新建一道墙 x%d z%d 宽%d 深%d —— 拖角改形状，"
                        "拖底边中点整体移动" % (x, z, w, dep))

    def del_wall(self):
        d = self.doc
        idx = self.canvas.wall_sel
        a = self.wall_args(idx)
        if d is None or a is None:
            return
        keep_line = idx          # 删完跳到原地（那一行没了，就贴着它）
        r = QMessageBox.question(self, "删除墙",
                                 "删除这道墙？\nwall " + " ".join(a))
        if r != QMessageBox.Yes:
            return
        self._snapshot()
        d.del_line(idx)
        self.select_wall(None)
        self.refresh_props()
        self.wall_text_sync(keep_line)
        self.canvas.update()

    def focus_object(self, i, force=False):
        """把视野挪到生成点 i 上。

        按组排列：定位到**实体条目**上（极端情况下条目离组标记很远，
        定位到组标记就看不到条目了）。
        force=False（Alt+方向键 / 列表点选）时在全景模式下**不切模式、
        不改缩放**，只在它跑出视野时才把画面挪过去 —— 逐个翻看时视线不会被打乱。
        force=True（双击）才是老行为：切到屏幕预览并放大。
        """
        d = self.doc
        if d is None or not (0 <= i < len(d.objects)):
            return
        o = d.objects[i]
        if self.canvas.layout == "col":
            self.canvas._focus_col_cell(i)
            return
        if o.abs_x is None and o.at is None:
            return
        if force or self.canvas.mode == "screen":
            self.canvas.mode = "screen"
            self.canvas.zoom = max(self.canvas.zoom, 0.5)
            self.canvas.scroll_x = max(0.0, (o.at or o.abs_x or 0) - 80)
            self.canvas.scroll_z = -10.0
        else:
            self._ensure_visible(i)
        self.sync_scroll()
        self.canvas.update()

    def _ensure_visible(self, i):
        """全景模式下：对象已经在视野里就不动，跑出去了才把画面挪过去。"""
        o = self.doc.objects[i]
        x = o.abs_x
        if x is None:
            return
        vw = self.canvas.view_w()
        sx = self.canvas.scroll_x
        if sx + 24 <= x <= sx + vw - 24:
            return
        self.canvas.scroll_x = max(0.0, x - vw * 0.35)

    def _focus_group(self, i):
        """列表里选中 group：画布定位到这一组（空组定位标记条）。"""
        d = self.doc
        c = self.canvas
        o = d.objects[i]
        if c.layout == "col":
            mem = d.group_members(i)
            if mem:
                c._focus_col_cell(mem[0])
                return
            # 4.16-137 纵向卷轴的标记 / 列表行都按 at 定位，空组也直接
            # 滚到它的 at，不再靠「侧边栏按文件顺序」算 row_scroll。
            self._scroll_to_at(o.at or 0)
            c.update()
            return
        self._scroll_to_at(o.at or 0)
        c.update()

    def _scroll_to_at(self, at):
        c = self.canvas
        vw = c.view_w()
        # 4.16-137 纵向卷轴的 col 模式也改成按 at 排布，一律滚 scroll_z
        if c.doc is not None and c.doc.scroll_dir()[1]:
            # 纵向卷轴：at 在**纵轴**上，滚的是 scroll_z
            vh = c.view_h()
            if not (c.scroll_z + 24 <= at <= c.scroll_z + vh - 24):
                c.scroll_z = max(0.0, at - vh * 0.35)
            return
        if not (c.scroll_x + 24 <= at <= c.scroll_x + vw - 24):
            c.scroll_x = max(0.0, at - vw * 0.35)

    # ---------------- 双击生成点 → 动画编辑页 ----------------
    def jump_to_entity(self, name):
        """双击生成点：切到动画编辑标签页，显示该实体（默认 idle）。

        关卡编辑这边什么都不清：选中项、视野、撤销栈都留着，
        切回「关卡编辑」标签页就回到刚才改的地方。
        """
        b = self.bor
        m = self.main
        if b is None or m is None or not name:
            return
        loader = getattr(b, "load_entity_by_name", None)
        if loader is not None and loader(name):
            m.tabs.setCurrentWidget(b)
            return
        self.status_tip(f"实体列表里没有 {name}"
                        "（先在动画编辑页导入 data 目录）")

    @staticmethod
    def _set_spin(sp, v):
        """把值填进数值框，超出范围就**夹住**并返回 True。

        真实关卡里 health / aggression 常被写成 `9999999999999999` 这种
        “当成无限用”的哨兵值（本数据里有 500+ 处），直接 setValue 会让 Qt
        抛 OverflowError。夹住的值**不能写回 txt**，谁被夹了记在
        self._clamped 里，apply_props 会跳过这些字段。
        """
        try:
            n = int(round(float(v)))
        except (TypeError, ValueError):
            sp.setValue(sp.minimum())
            return False
        lo, hi = sp.minimum(), sp.maximum()
        sp.setValue(max(lo, min(hi, n)))
        return not (lo <= n <= hi)

    def fill_form(self, i):
        d = self.doc
        if d is None or not (0 <= i < len(d.objects)):
            return
        o = d.objects[i]
        q = self._quiet()
        self._clamped = {}
        with q:
            self.ed_name.setText(o.name)
            c = o.coords or (0.0, 0.0, 0.0)
            for sp, v in ((self.sp_x, c[0]), (self.sp_z, c[1]),
                          (self.sp_a, c[2])):
                if self._set_spin(sp, v):
                    self._clamped["coords"] = "coords " + " ".join(
                        str(x) for x in c)
            if self._set_spin(self.sp_at, o.at or 0):
                self._clamped["at"] = f"at {o.at}"
            hp = o.props.get("health")
            self.ck_health.setChecked(bool(hp))
            if self._set_spin(self.sp_health, o.prop_int("health", 100)):
                self._clamped["health"] = "health " + " ".join(hp[1] if hp else [])
            ag = o.props.get("aggression")
            self.ck_aggr.setChecked(bool(ag))
            if self._set_spin(self.sp_aggr, o.prop_int("aggression", 0)):
                self._clamped["aggression"] = "aggression " + " ".join(
                    ag[1] if ag else [])
            self.ck_flip.setChecked(o.prop_int("flip", 0) == 1)
            self.ck_boss.setChecked(o.prop_int("boss", 0) == 1)
            self.ed_alias.setText((o.prop("alias") or [""])[0])
            item = (o.prop("item") or [""])[0]
            self.ed_item.setText(item)
            self._show_item_thumb(item)
            mp = o.props.get("map")
            self.ck_map.setChecked(bool(mp))
            if self._set_spin(self.sp_map, o.prop_int("map", 0)):
                self._clamped["map"] = "map " + " ".join(mp[1] if mp else [])
            self.ed_weapon.setText((o.prop("weapon") or [""])[0])
            info = []
            if o.script:
                info.append("带 @script 脚本块（不在这里编辑）")
            for cmd, raw in sorted(self._clamped.items()):
                # 4.7 aggression 常被写成 999999… 当哨兵值，超范围提示太吵，
                # 按用户要求不显示；其它字段照旧提示。
                if cmd == "aggression":
                    continue
                info.append(f"⚠ {raw}：超出数值框范围，表单不会改写它"
                            "（要改请直接改文本）")
            for cmd, (_, a) in sorted(o.props.items()):
                if cmd not in ("coords", "at", "health", "aggression",
                               "flip", "boss", "alias", "item", "map",
                               "weapon"):
                    info.append(f"{cmd} {' '.join(a)}")
            self.lbl_info.setText("；".join(info))

    # ---- item 掉落物缩略图 ----
    def _show_item_thumb(self, name):
        """item 后面那张小图：掉落物品 idle 首帧（裁掉背景色后的最大矩形）。"""
        pm = None
        if name:
            im, _ox, _oy, _over = self.entity_thumb(name)
            if im is not None:
                k = min(ITEM_TH_W / max(1, im.width()),
                        ITEM_TH_H / max(1, im.height()))
                pm = QPixmap.fromImage(im).scaled(
                    max(1, int(im.width() * k)), max(1, int(im.height() * k)),
                    Qt.KeepAspectRatio, Qt.SmoothTransformation)
        # setPixmap 不接受 None：没图时给一张空的 QPixmap 把旧的清掉
        self.lbl_item_thumb.setPixmap(pm if pm is not None else QPixmap())

    # ---- group 的参数表单 ----
    def fill_group_form(self, i):
        """把选中 group 的两个参数填进表单（不触发 apply_group）。"""
        d = self.doc
        o = d.objects[i]
        self._g_clamped = False
        with self._quiet():
            a = list(o.args) + ["1", "1"]
            if self._set_spin(self.sp_gmin, bl._i(a[0], 1)):
                self._g_clamped = True
            if self._set_spin(self.sp_gmax, bl._i(a[1], 1)):
                self._g_clamped = True
            if self._set_spin(self.sp_gat, o.at or 0):
                self._g_clamped = True
        n = len(d.group_members(i))
        mn = bl._i(a[0], 1)
        self.lbl_group_info.setText(
            f"G{d.group_no(i) + 1}　组里现有 {n} 个实体"
            + (f"（⚠ 首参数 {mn} 与实际数不符）" if mn != n else ""))

    def apply_group(self):
        """group 表单改了 → 写回那一行（`group 最小 最大`）和 at。"""
        if self._loading or self.doc is None:
            return
        i = self.canvas.sel
        if i is None or not (0 <= i < len(self.doc.objects)):
            return
        o = self.doc.objects[i]
        if o.cmd != "group":
            return
        if getattr(self, "_g_clamped", False):
            self.status_tip("这个 group 有参数超出数值框范围，表单暂不写回"
                            "（要改请直接改文本）")
            return
        self._snapshot()
        d = self.doc
        args = [str(self.sp_gmin.value()), str(self.sp_gmax.value())] \
            + list(o.args[2:])
        bl.write_line(d.lines[o.line], "group", args)
        d._parse()
        if 0 <= i < len(d.objects):
            d.set_obj_prop(d.objects[i], "at", [str(self.sp_gat.value())])
        self.refresh_props()
        self.refresh_objs(flash=True)
        self.canvas.update()

    # ---- 简单的“回写时不触发”保护 ----
    def _quiet(self):
        outer = self

        class _Q:
            def __enter__(self):
                outer._loading = True
                return self

            def __exit__(self, *a):
                outer._loading = False
        return _Q()

    def apply_props(self):
        if self._loading or self.doc is None:
            return
        i = self.canvas.sel
        if i is None or not (0 <= i < len(self.doc.objects)):
            return
        self._snapshot()
        o = self.doc.objects[i]
        d = self.doc
        if o.cmd == "spawn" and self.ed_name.text().strip() \
                and self.ed_name.text().strip() != o.name:
            bl.write_line(d.lines[o.line], "spawn",
                          [self.ed_name.text().strip()] + o.args[1:])
            d._parse()
            o = d.objects[i]
        # 每一步都可能插入 / 删除行，后面所有编辑都要用**回传的**对象
        # 值超出数值框范围被夹过的字段不写回（否则会把 999999999999 改成 999999）
        if "coords" not in self._clamped:
            o = d.set_obj_prop(o, "coords", [str(self.sp_x.value()),
                                             str(self.sp_z.value()),
                                             str(self.sp_a.value())])
        if "at" not in self._clamped:
            o = d.set_obj_prop(o, "at", [str(self.sp_at.value())])
        o = self._toggle_prop(o, "health", self.ck_health, self.sp_health)
        o = self._toggle_prop(o, "aggression", self.ck_aggr, self.sp_aggr)
        o = self._toggle_prop(o, "flip", self.ck_flip, None, "1", "0")
        o = self._toggle_prop(o, "boss", self.ck_boss, None, "1", "0")
        o = self._toggle_prop(o, "map", self.ck_map, self.sp_map)
        o = self._text_prop(o, "alias", self.ed_alias)
        o = self._text_prop(o, "item", self.ed_item)
        o = self._text_prop(o, "weapon", self.ed_weapon)
        self.canvas.sel = d.objects.index(o) if o in d.objects else i
        self.canvas.update()
        self.refresh_objs(flash=True)

    def _toggle_prop(self, o, cmd, ck, sp=None, on="1", off="0"):
        """返回（可能重新定位过的）对象，方便连续多次编辑。"""
        d = self.doc
        if cmd in self._clamped:
            return o              # 原值超出数值框范围：保持原样，别写回
        if ck.isChecked():
            args = [str(sp.value())] if sp is not None else [on]
            return d.set_obj_prop(o, cmd, args)
        if o.props.get(cmd):
            return d.del_obj_prop(o, cmd)
        return o

    def _text_prop(self, o, cmd, ed):
        """同 _toggle_prop：返回重新定位后的对象。"""
        d = self.doc
        v = ed.text().strip()
        if v:
            return d.set_obj_prop(o, cmd, v.split())
        if o.props.get(cmd):
            return d.del_obj_prop(o, cmd)
        return o

    def move_object(self, i, x, z):
        """画布上拖动生成点：把 coords 的 x / z 设成给定值（at 不变）。

        传进来的已经是**目标值**（画布那边按“按下去时的位移”算好的），
        所以这里不再做任何坐标换算。
        """
        d = self.doc
        if d is None or not (0 <= i < len(d.objects)):
            return
        o = d.objects[i]
        if o.cmd != "spawn" or o.coords is None:
            return
        d.set_obj_prop(o, "coords", [str(int(round(x))), str(int(round(z))),
                                     str(int(o.coords[2]))])
        self.fill_form(i)
        self.refresh_objs(flash=True)

    def add_spawn(self):
        d = self.doc
        if d is None:
            return
        names = []
        b = self.bor
        if b is not None:
            names = sorted({(n or "") for n, _, _ in b.entities if n},
                      key=bl.ci_key)
        if names:
            name, ok = QInputDialog.getItem(self, "新增生成点",
                                            "选一个实体：", names, 0, False)
            if not ok:
                return
        else:
            name, ok = QInputDialog.getText(self, "新增生成点", "实体名：")
            if not ok or not name.strip():
                return
        self._snapshot()
        scroll = int(self.canvas.scroll_x + self.canvas.view_w() * 0.4)
        o = d.add_spawn(name, coords=(160.0, float(self._mid_z()), 0.0),
                        at=scroll)
        self.refresh_objs(flash=True)
        if o is not None:
            i = d.objects.index(o)
            self.select_object(i)
            self.focus_object(i)

    def _mid_z(self):
        zmin, zmax, _ = self.doc.z_range()
        return (zmin + zmax) / 2.0

    def fix_z(self):
        """把越界的生成点 z 夹回可走范围（选中一个就只改它）。"""
        d = self.doc
        if d is None:
            return
        zmin, zmax, _ = d.z_range()
        bad = d.out_of_band()
        if not bad:
            QMessageBox.information(self, "z 拉回",
                                    "所有生成点的 z 都在可走范围内。")
            return
        i = self.canvas.sel
        todo = [i] if (i in bad) else bad
        if i in bad and len(bad) > 1:
            r = QMessageBox.question(
                self, "z 拉回",
                f"当前选中的生成点 z 越界了。\n\n"
                f"是：只改这一个\n否：把全部 {len(bad)} 个越界的都改掉")
            todo = [i] if r == QMessageBox.Yes else bad
        n = 0
        self._snapshot()
        for k in sorted(todo):
            o = d.objects[k]
            if o.coords is None:
                continue
            nz = int(min(max(o.coords[1], zmin), zmax))
            o = d.set_obj_prop(o, "coords",
                               [str(int(o.coords[0])), str(nz),
                                str(int(o.coords[2]))])
            n += 1
        self.refresh_objs(flash=True)
        self.canvas.update()
        if n:
            self.status_tip(f"已把 {n} 个生成点的 z 夹回 "
                            f"{int(zmin)}~{int(zmax)}")

    def status_tip(self, msg):
        m = getattr(self.main, "statusBar", None)
        if callable(m):
            m().showMessage(msg, 4000)
        else:
            self.setWindowTitle("关卡编辑 — " + msg)

    def del_spawn(self):
        d = self.doc
        i = self.canvas.sel
        if d is None or i is None or not (0 <= i < len(d.objects)):
            return
        o = d.objects[i]
        r = QMessageBox.question(self, "删除", f"删除 {o.title} ？")
        if r != QMessageBox.Yes:
            return
        self._snapshot()
        d.delete_object(o)
        self.canvas.sel = None
        self.refresh_objs(flash=True)
        self.canvas.update()

    # ---------------- 中键 / 右键菜单动作 ----------------
    def _entity_names(self):
        """可选实体名列表（借动画页的索引；没导入就空）。"""
        b = self.bor
        if b is None:
            return []
        return sorted({(n or "") for n, _, _ in b.entities if n},
                      key=bl.ci_key)

    def add_marker(self, cmd, args, at):
        """中键菜单：在 at 处插一条 wait / group。"""
        d = self.doc
        if d is None:
            return
        self._snapshot()
        k = d.add_marker(cmd, args, at)
        self.refresh_objs(flash=True)
        self.refresh_props()
        self.canvas.update()
        if k is not None:
            self.status_tip(f"已在 at {at} 添加 {cmd}"
                            f"（{' '.join(args)}）" if args else
                            f"已在 at {at} 添加 {cmd}")

    def spawn_menu(self, i, gpos):
        """实体右键：复制一份 / 复制到剪贴板 / 换实体 / 删除。"""
        d = self.doc
        if d is None or not (0 <= i < len(d.objects)):
            return
        o = d.objects[i]
        m = QMenu(self)
        a_dup = m.addAction("在旁边复制一份")
        a_copy = m.addAction("复制到剪贴板")
        a_chg = m.addAction("换实体…")
        m.addSeparator()
        a_del = m.addAction("删除")
        act = m.exec_(gpos)
        if act is a_dup:
            self.duplicate_spawn(i)
        elif act is a_copy:
            QApplication.clipboard().setText(
                "\n".join(d.lines[k].raw
                          for k in range(o.line, o.end_line + 1)))
            self.status_tip("已把这个生成点的文本复制到剪贴板")
        elif act is a_chg:
            self.change_spawn_entity(i)
        elif act is a_del:
            self.del_spawn()

    def duplicate_spawn(self, i):
        """把生成点 i 原样复制一份（同组、紧跟其后，x 错开一点免得重叠）。"""
        d = self.doc
        if d is None:
            return
        self._snapshot()
        k = d.duplicate_object(i)
        if k is None:
            return
        o = d.objects[k]
        if o.coords is not None:
            o = d.set_obj_prop(o, "coords",
                               [str(int(o.coords[0] + 16)),
                                str(int(o.coords[1])),
                                str(int(o.coords[2]))])
            k = d.objects.index(o)
        self.refresh_objs(flash=True)
        self.select_object(k)
        self.status_tip("已复制一份（x 错开 16 像素，归同一个组管）")

    def change_spawn_entity(self, i):
        """换实体：只改 spawn 那行的名字，其余属性原样保留。"""
        d = self.doc
        if d is None or not (0 <= i < len(d.objects)):
            return
        o = d.objects[i]
        names = self._entity_names()
        if names:
            cur = names.index(o.name) if o.name in names else 0
            name, ok = QInputDialog.getItem(self, "换实体", "换成：",
                                            names, cur, False)
        else:
            name, ok = QInputDialog.getText(self, "换实体", "实体名：",
                                            text=o.name)
        if not ok or not str(name).strip() or str(name).strip() == o.name:
            return
        self._snapshot()
        bl.write_line(d.lines[o.line], "spawn",
                      [str(name).strip()] + o.args[1:])
        d._parse()
        self.refresh_objs(flash=True)
        self.canvas.update()
        self.status_tip(f"已把 {o.name} 换成 {name}")

    def group_menu(self, g, gpos):
        """group 标记条右键：添加实体 / 清空所有实体 / 只看这一组。"""
        d = self.doc
        if d is None or not (0 <= g < len(d.objects)):
            return
        n = len(d.group_members(g))
        m = QMenu(self)
        a_add = m.addAction("在此组添加实体…")
        a_clear = m.addAction(f"清空此组所有实体（{n} 个）")
        m.addSeparator()
        a_only = m.addAction("只看这一组")
        a_all = m.addAction("显示全部")
        act = m.exec_(gpos)
        if act is a_add:
            self.add_spawn_to_group(g)
        elif act is a_clear:
            self.clear_group_entities(g)
        elif act is a_only:
            self.select_group(g)
        elif act is a_all:
            self.select_group(None)

    def add_spawn_to_group(self, g):
        """group 菜单：在这个组末尾加一个新实体。"""
        d = self.doc
        if d is None:
            return
        names = self._entity_names()
        if names:
            name, ok = QInputDialog.getItem(self, "添加实体",
                                            "选一个实体：", names, 0, False)
            if not ok:
                return
        else:
            name, ok = QInputDialog.getText(self, "添加实体", "实体名：")
            if not ok or not name.strip():
                return
        self._snapshot()
        at = d.objects[g].at or 0
        k = d.add_spawn_to_group(g, name.strip(),
                                 (160.0, float(self._mid_z()), 0.0), at)
        self.refresh_objs(flash=True)
        self.canvas.update()
        if k is not None:
            self.select_object(k)
            self.status_tip(f"已在 {d.objects[g].group_label} 末尾添加 {name}")

    def clear_group_entities(self, g):
        """group 菜单：删掉这个组的全部实体（group 行自己保留）。"""
        d = self.doc
        if d is None:
            return
        n = len(d.group_members(g))
        if not n:
            self.status_tip("这个组本来就是空的")
            return
        r = QMessageBox.question(
            self, "清空组",
            f"删掉 {d.objects[g].group_label} 名下的全部 {n} 个实体？\n"
            f"（group 行自己保留，可 Ctrl+Z 撤销）")
        if r != QMessageBox.Yes:
            return
        self._snapshot()
        d.clear_group(g)
        self.canvas.sel = None
        self.refresh_objs(flash=True)
        self.canvas.update()
        self.status_tip(f"已清空 {n} 个实体")

    # ---------------- 视图 / 保存 ----------------
    def canvas_fit(self):
        self.canvas.mode = "map"
        self.canvas.fit(for_col=(self.canvas.layout == "col"))

    def restore_view(self):
        """4.5「恢复显示」。

        普通模式：整条关卡缩到刚好铺满画布（沿用 canvas_fit）。
        画面框模式：不是简单 fit —— 把画面框框选的那**一屏**尽量放大到
        完整显示，并把框摆到画布正中心（上下、左右都居中）。框在关卡里
        的位置不变，只改 zoom 与 scroll：

            sx(vx) = (vx - scroll_x) * zoom = (W - vw*zoom) / 2
        """
        c = self.canvas
        if not c.show_viewbox or c.doc is None:
            self.canvas_fit()
            return
        vx, vz = c.vb_value()
        W, H = float(c.width()), float(c.height())
        vw, vh = float(c.vw()), float(c.vh())
        if vw <= 0 or vh <= 0 or W <= 24 or H <= 24:
            self.canvas_fit()
            return
        # 留 16px 边距，取能完整显示整块画面的最大缩放
        z = min((W - 16.0) / vw, (H - 16.0) / vh)
        c.zoom = max(0.02, min(4.0, z))
        c.scroll_x = vx - (W - vw * c.zoom) / (2.0 * c.zoom)
        c.scroll_z = vz - (H - vh * c.zoom) / (2.0 * c.zoom)
        c.mode = "map"
        c.update()

    def zoom_by(self, k):
        self.canvas.zoom = min(4.0, max(0.02, self.canvas.zoom * k))
        self.canvas.update()

    def on_scroll_spin(self, v):
        if self._loading:
            return
        self.canvas.mode = "screen"
        self.canvas.scroll_x = float(v)
        self.canvas.update()

    def sync_scroll(self):
        """4.5 「滚动位置」gauge 已删除：画布自己记 scroll_x / scroll_z。

        保留方法是因为画布平移、滚轮、拖画面框都会回调它；这里无需再
        把位置回写到任何控件，直接返回即可。
        """
        return

    def save_level(self):
        self._sync_obj_text(push=False)   # 敲完还没换行的字也要存进去
        d = self.doc
        if d is None:
            return
        try:
            d.save()
        except Exception as ex:
            QMessageBox.warning(self, "保存失败", str(ex))
            return
        self._remember()
        # #141 写回成功不再弹窗，状态栏给一句就够
        self.status_tip("已写回关卡 TXT。")

    def save_hotkey(self):
        """Ctrl+S：直接把当前这一关写回磁盘（不再问一遍）。

        存的是右边正在编辑的**关卡 TXT**；左侧关卡顺序表（levels.txt）
        的改动走「保存列表」按钮，两者分开存。
        """
        self._sync_obj_text(push=False)
        d = self.doc
        if d is None:
            self.status_tip("还没载入关卡，没有可写回的 TXT")
            return
        if not self._dirty():
            self.status_tip(
                f"{os.path.basename(d.path)} 没有改动，不用存")
            return
        try:
            d.save()
        except Exception as ex:
            QMessageBox.warning(self, "保存失败", str(ex))
            return
        self._remember()
        self.status_tip(f"已写回 {os.path.basename(d.path)}")

    def save_levels_txt(self):
        """把左侧关卡列表（levels.txt）的改动写回磁盘。"""
        if self.levels is None:
            self.status_tip("还没载入 levels.txt")
            return
        try:
            cur = self.levels.to_text()
        except Exception:
            cur = None
        if getattr(self, "_levels_saved", None) == cur:
            self.status_tip("关卡列表没有改动")
            return
        try:
            self.levels.save()
        except Exception as ex:
            QMessageBox.warning(self, "保存失败", str(ex))
            return
        self._levels_saved = self.levels.to_text()
        self._refresh_levels_btn()
        self.status_tip("已写回 levels.txt（关卡列表）")

    def _refresh_levels_btn(self):
        """列表有改动时给「保存列表」纯图标按钮加个红框提醒。

        4.4 起这是纯图标按钮，不能再往按钮上写「保存列表 *」文字。
        """
        b = getattr(self, "btn_save_lv", None)
        try:
            dirty = (self.levels is not None
                     and self.levels.to_text()
                     != getattr(self, "_levels_saved", None))
        except Exception:
            dirty = False
        lab = getattr(self, "lbl_levels_dirty", None)
        if lab is not None:
            lab.setText("● 未保存" if dirty else "")
        if b is None:
            return
        b.setToolTip(
            "保存列表：把 levels.txt 的改动写回磁盘"
            + ("\n● 有未保存改动" if dirty else ""))
        qss = ("QPushButton{border:none;background:transparent;"
               "border-radius:4px;padding:2px;}"
               "QPushButton:hover{background:#e8edf3;}"
               "QPushButton:pressed{background:#dbe2ec;}")
        if dirty:
            qss += "QPushButton{border:1px solid #c0392b;}"
        b.setStyleSheet(qss)
        b.setProperty("dirty", bool(dirty))
        b.style().unpolish(b)
        b.style().polish(b)


# ============================================================
# HUD 编辑（原 hud_ui.py，2026.12.12 并入关卡编辑）
# ============================================================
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
    """假屏幕预览：按 video.txt 尺寸画 HUD；组件可拖动。

    overlay=True：关卡画布上的 HUD 叠层模式 —— 不可拖动；点选由
    panel 的锁决定，双击组件回调 overlay_dbl（key）。
    """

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
        self.overlay = False         # 关卡画布叠层模式
        self.overlay_dbl = None      # overlay 双击回调（key）
        self.lock_check = None       # overlay 锁状态查询（关卡页锁按钮）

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
        if not self.overlay:
            # 叠层模式（关卡画布上的 HUD）：整块底色也不画，HUD 直接
            # 叠在画面上，只剩组件本身
            p.fillRect(self.rect(), QColor(34, 38, 44))
        p.setRenderHint(QPainter.Antialiasing, True)
        dd = self.panel.data_dir()
        if not dd or self.panel.model.levels is None:
            if not self.overlay:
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
        if not self.overlay:
            # 叠层模式（关卡画布上）不画假屏幕背景：HUD 直接叠在画面上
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
            icon_pos = ip
        else:
            icon_box(ic[0], ic[1], self._icon(p_ent), "P%d" % pn, (90, 170, 255),
                     "p%dicon" % pn, "p_icon")
            icon_pos = ic
        p_icon_img = self._icon(p_ent)
        icon_h = p_icon_img.height() if p_icon_img is not None else 16

        mp_type = mpb[3]
        # 没写 p{#}mp（0,0）时：MP 条默认画在头像下面，而不是屏幕左上角
        if not mp[0] and not mp[1]:
            mp = [icon_pos[0], icon_pos[1] + icon_h]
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

    def _canvas(self):
        return self.parentWidget()

    def _canvas_dragging(self):
        c = self._canvas()
        return c is not None and bool(getattr(c, "_drag", None))

    def _fwd_mouse(self, e):
        """把鼠标事件显式转交给画布（叠层空白处的透传）。

        不依赖 Qt 的「ignore → 向上传播」——那种路径下画布拿不到
        鼠标抓取，松手事件会落回叠层，画布的 _drag 永远清不掉。
        这里直接按画布坐标构造一份事件调画布的处理函数，再把原事件
        accept 掉，避免 Qt 再传播一次造成重复。
        """
        c = self._canvas()
        if c is None:
            return
        ev = QMouseEvent(e.type(), c.mapFromGlobal(e.globalPos()),
                         e.globalPos(), e.button(), e.buttons(),
                         e.modifiers())
        t = e.type()
        if t == QEvent.MouseButtonPress:
            c.mousePressEvent(ev)
        elif t == QEvent.MouseMove:
            c.mouseMoveEvent(ev)
        elif t == QEvent.MouseButtonRelease:
            c.mouseReleaseEvent(ev)
        elif t == QEvent.MouseButtonDblClick:
            c.mouseDoubleClickEvent(ev)
        e.accept()

    def mousePressEvent(self, e):
        if e.button() != Qt.LeftButton:
            e.ignore()
            return
        if self.overlay:
            # 叠层模式：只选中（锁开着就什么都不做），绝不拖动。
            # 空白处 / 锁定时把事件直接转交画布（画面框可以拖）。
            if self.lock_check is not None and self.lock_check():
                self._fwd_mouse(e)
                return
            hit = self._hit(e.pos())
            self.sel_key = hit[0] if hit is not None else None
            self.update()
            if hit is None:
                self._fwd_mouse(e)
            else:
                e.accept()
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

    def mouseDoubleClickEvent(self, e):
        if not self.overlay or e.button() != Qt.LeftButton:
            e.ignore()
            return
        if self.lock_check is not None and self.lock_check():
            self._fwd_mouse(e)
            return
        hit = self._hit(e.pos())
        if hit is not None and self.overlay_dbl is not None:
            self.overlay_dbl(hit[0])
            e.accept()
            return
        self._fwd_mouse(e)          # 空白处双击：转交画布

    def mouseMoveEvent(self, e):
        if self._drag is None:
            if self.overlay:
                # 画布正在拖（画面框等）时，无论叠层上有没有要素，
                # 移动都要转交画布，拖拽才不会断
                if self._canvas_dragging():
                    self._fwd_mouse(e)
                    return
                over = self._hit(e.pos()) is not None
                if over:
                    self.setCursor(Qt.PointingHandCursor)
                    e.accept()
                else:
                    self.unsetCursor()
                    self._fwd_mouse(e)
                return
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
        if self.overlay:
            if self._canvas_dragging():
                self._fwd_mouse(e)      # 松手转交画布，清掉它的拖拽
                return
            self._drag = None
            self.setCursor(Qt.ArrowCursor)
            e.accept()
            return
        self._drag = None
        self.setCursor(Qt.ArrowCursor)

    def wheelEvent(self, e):
        """Ctrl + 滚轮缩放画布（10% ~ 100%）；只缩放，不拖动画布。"""
        if self.overlay:
            e.ignore()              # 叠层上的滚轮交给关卡画布（平移/缩放）
            return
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
            elif typ in ("enemy", "obstacle"):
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
        # 关卡页的两个实体下拉跟着镜像
        lp = getattr(self.main, "level_panel", None)
        if lp is not None and getattr(lp, "_hud_panel", None) is not None \
                and lp._hud_editor is self:
            try:
                lp._hud_entity_combos()
            except Exception:
                pass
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
