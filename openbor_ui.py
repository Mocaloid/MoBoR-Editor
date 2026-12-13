# -*- coding: utf-8 -*-
"""Mo改OpenBOR编辑器 —— OpenBOR 人物动画编辑面板。

布局：
  左列（窄）—— 导入 DATA 文件夹、实体列表（错误标红）、字典序 / 深度检错
  中列（窄）—— 实体名、模式切换（动画 / 文本 / 对照）、动画列表、Header、问题
  右列     —— 画布 + 设置区 + 时间轴（文本模式=编辑器，对照模式=左右分栏）

已拆分的模块（本文件只放面板逻辑）：
  bor_style     样式常量            bor_widgets  通用控件与布局
  bor_text      高亮 / 一键优化     bor_canvas   画布
  bor_timeline  时间轴              bor_undo     撤销 / 重做
"""
import difflib
import hashlib
import gzip
import json
import os
import re
import time
from html import escape as _esc

from PyQt5.QtCore import QEvent, QProcess, QRect, QSize, Qt, QTimer, QUrl
from PyQt5.QtGui import (QBrush, QColor, QFont, QFontInfo, QFontMetrics,
                         QKeySequence, QPalette, QTextCursor, QTextDocument)
from PyQt5.QtWidgets import (QApplication, QButtonGroup, QCheckBox,
                             QDialog, QFileDialog, QGridLayout, QHBoxLayout,
                             QInputDialog, QLabel, QLineEdit, QListWidget,
                             QListWidgetItem, QMenu, QMessageBox, QPlainTextEdit,
                             QProgressBar, QPushButton, QScrollArea,
                             QShortcut, QSplitter, QStyle,
                             QStackedLayout, QStackedWidget,
                             QStyledItemDelegate, QToolTip, QTreeWidget,
                             QTreeWidgetItem, QVBoxLayout, QWidget, QTextEdit)

# 帧音效播放（可选依赖）。QSoundEffect / QMediaPlayer 都可以设音量，
# 统一压到 SOUND_VOLUME（不超过原来的一半）；QSound / winsound 没有音量
# 接口，只作为前两者都不可用时的最后兜底。
try:                                  # 帧音效播放（可选依赖）
    from PyQt5.QtMultimedia import (QMediaContent, QMediaPlayer, QSound,
                                    QSoundEffect)
except Exception:                     # pragma: no cover
    QSound = None
    QMediaPlayer = None
    QSoundEffect = None

SOUND_VOLUME = 0.4                    # 0.0~1.0；QMediaPlayer 用 int(x*100)

from core import iu
from bor_view import BorCanvas
from bor_data import (MotionTrack, anim_has_attack, ci_key, delay_of,
                      spawn_frames, spawn_index)
from core import (ERR_BG, ERR_FG, FLASH_ADD, FLASH_DEL, FLASH_MOD,
                  MODE_BTN_QSS, MORE_BTN_QSS, QSS,
                  WARN_BG, WARN_FG, YELLOW_BG)
from bor_view import (BorHighlighter, BorTextEdit, SETTINGS_PATH,
                      _load_settings, _save_settings,
                      format_bor_text, res_icon, SPECIAL_ATTACK_TYPES)


def get_volume():
    """全局音量（0.0~1.0），所有音频播放场合共用。"""
    st = _load_settings()
    try:
        return max(0.0, min(1.0, float(st.get("volume", SOUND_VOLUME))))
    except (ValueError, TypeError):
        return SOUND_VOLUME


def set_volume(v):
    """写全局音量设置。"""
    st = _load_settings()
    st["volume"] = round(max(0.0, min(1.0, float(v))), 2)
    _save_settings(st)

# 带图标的按钮：只显示图标，不要文字、不要边框（样式里要把 hover/pressed
# 写全——一旦自定义 stylesheet，全局 QSS 的伪状态就不再生效）
_ICON_BTN_QSS = ("QPushButton{border:none;background:transparent;"
                 "border-radius:4px;padding:2px;}"
                 "QPushButton:hover{background:#e8edf3;}"
                 "QPushButton:pressed{background:#dbe2ec;}")


# 实体类型的排列次序：常用的几类在前，其余按名字排
TYPE_ORDER = ("player", "enemy", "npc", "obstacle", "item")

# GUI 上显示的标签 → 实际写进 txt 的引擎命令名。
# 界面文字可以随意本地化（「耗蓝」「quake帧」…），但**写入必须始终是引擎
# 认得的英文命令**。以前这两者共用同一个字符串，用户把标签改成中文后，
# 中文就被当成属性名插进动画定义段（energycost 变成「耗蓝 10 0 0」）。
#
# 这里用**显式映射表**而不是靠规则猜：每一条本地化标签都写明它对应哪个
# 引擎命令，改显示文字时只要改这里，写入端永远不受影响；新增本地化标签
# 忘了登记，field_cmd 会报警而不是偷偷把汉字写进 txt。
FIELD_LABEL_TO_CMD = {
    "耗蓝": "energycost",
    "快攻": "fastattack",
    "单伤": "attackone",
    "flip帧": "flipframe",
    "quake帧": "quakeframe",
    "weapon帧": "weaponframe",
    "summon帧": "summonframe",
    "spawn帧": "spawnframe",
    "unsummon帧": "unsummonframe",
    "shoot帧": "shootframe",
    "throw帧": "throwframe",
    "toss帧": "tossframe",
}


def field_cmd(label):
    """界面标签 → 真正写进 txt 的命令名。

    1) 显式别名表（完全改名的，如「耗蓝」→ energycost；「xxx帧」→ xxxframe）
    2) 「xxx帧」但没登记的：只认 FRAME_INDEX_ARGS 里已知的帧号命令，
       能还原就还原（兼容以后新加的字段），否则不会瞎猜
    3) 其余原样返回（本来就是英文命令名）

    任何含非 ASCII 的标签若没登记成功，都会走 _warn_bad_label()，
    免得「改了界面文字却忘了登记」这种问题再静默写坏角色 txt。
    """
    if label in FIELD_LABEL_TO_CMD:
        return FIELD_LABEL_TO_CMD[label]
    if label.endswith("帧"):
        cand = label[:-1] + "frame"
        if cand in FRAME_INDEX_ARGS:
            return cand
    if not ascii_only(label):
        _warn_bad_label(label)
    return label


def _warn_bad_label(label):
    """本地化标签没登记到 FIELD_LABEL_TO_CMD 时的显眼提醒。

    不抛异常（不能因为一个标签让整个面板崩掉），但控制台一定要能看到，
    回归测试也会检查所有字段的 cmd 都是纯 ASCII 英文命令。
    """
    print("[字段映射警告] 界面标签 %r 未登记到 FIELD_LABEL_TO_CMD，" % label
          + "写入 txt 时会把这段界面文字当成命令名！"
          "请在 openbor_ui.FIELD_LABEL_TO_CMD 里补一条映射。")

# data 目录扫描缓存：统一放在设置文件旁边的 bor_scan_cache/；
# 默认只保留最近 8 个 data 目录（可在 spriter_settings.json 里改 scan_cache_keep）
SCAN_CACHE_VERSION = 2
SCAN_CACHE_KEEP = 8
# 明确用绝对路径定位：以设置文件所在目录（源码模式=源码目录，打包后=exe 旁）为准，
# 不依赖进程当前工作目录，避免从别处启动时找不到缓存目录。
SCAN_CACHE_DIR = os.path.abspath(os.path.join(os.path.dirname(SETTINGS_PATH),
                                              "bor_scan_cache"))


def _norm_path(p):
    return os.path.normcase(os.path.abspath(p)) if p else ""


def _file_fp(path):
    """文件指纹（mtime + size）：判断深度检错快照是否还对应当前文件。"""
    try:
        st = os.stat(path)
        return (st.st_mtime, st.st_size)
    except OSError:
        return None


def _scan_cache_path(data_dir):
    key = hashlib.sha1(_norm_path(data_dir).encode("utf-8")).hexdigest()
    return os.path.join(SCAN_CACHE_DIR, key + ".json")


def _json_issues(issues):
    """校验结果 → JSON 可存的形式（行号键 tuple 会变成 list）。"""
    return [[s, m, k] for s, m, k in (issues or [])]


def _json_issues_back(rows):
    out = []
    for s, m, k in rows or []:
        out.append((s, m, tuple(k) if isinstance(k, list) else k))
    return out


def _type_rank(t):
    """类型下拉里的排序权重（player → enemy → npc → obstacle → item）。"""
    s = (t or "").strip().lower()
    return (0, TYPE_ORDER.index(s)) if s in TYPE_ORDER else (1, 0)


def _img_btn(icon_name, tip, slot=None):
    """纯图标按钮（无边框、无文字）：图标 20px、按钮 28px，说明放 tooltip。
    注意别和 core._icon_btn（字符字形按钮）撞名。"""
    b = QPushButton("")
    b.setIcon(res_icon(icon_name))
    b.setIconSize(QSize(20, 20))
    b.setFixedSize(28, 28)
    b.setStyleSheet(_ICON_BTN_QSS)
    b.setToolTip(tip)
    if slot is not None:
        b.clicked.connect(slot)
    return b
from bor_view import (ATTACK_PREVIEW_ENABLED, BorTimeline, ascii_only,
                      make_btn)
from core import MOD, BorUndo, State
from bor_view import (CmdField, ColorSwatch, FRAME_INDEX_ARGS, NumEdit,
                      SafeComboBox,
                      _icon_btn, _lbl, _load_settings,
                      _mk_spin, _save_settings, _section, _styled_group,
                      _text_width, _to_int, blocked, refresh_begin,
                      refresh_end)
from bor_data import (ERR, HEADER_CMDS, HEADER_MULTI_CMDS, WARN, Anim,
                     EntityDoc, Line, ModelsTxt, anim_is_slam,
                     anim_slam_calls, bor_dm,
                     canon_line, deep_validate, dm_sub_cmd, is_script_end,
                     is_script_start, resolve_frame_path, script_line_flags,
                     split_comment, validate_entity)
from bor_data import MODELS_HEADER_FIELDS

# 特殊攻击类型（替代 attack{#} 的独立命令）
# ------------------------------------------------------------------
# 字段规格写法（每个字段在下面都是一行：名字 + 规格 + 放在哪一行）
#   ("bi",)                 勾选框（不勾 = 删除该命令行）
#   ("int", lo, hi)         单个整数
#   ("ints", n, lo, hi)     n 个整数
#   ("combo", [选项])       下拉菜单
#   ("path", "wav"/"png")   文件路径（"…" 按钮选文件）
#   ("name",)               实体名 / 动画名文本
#   ("cancel",)             cancel 专用：3 整数 + 输入序列 + 1 整数
#   ("energy",)             energycost 专用：整数 + 0/1/2 + 0/1/2
#   ("grabin",)             grabin 专用：0/1 下拉 + 距离整数
#
# 想改排版：直接把某一行剪切、粘贴到别的 _row(...) 里即可，
# 也可以整行注释掉让字段消失，或整行复制一份换个命令名。
# ------------------------------------------------------------------


def _sev_html(sev, msg):
    """错误信息：红色加粗；警告：琥珀色。"""
    if sev == ERR:
        return ('<div style="color:#ff0000;font-weight:bold">❌ %s</div>'
                % _esc(msg))
    return '<div style="color:#c07a1a">⚠️ %s</div>' % _esc(msg)


class ModelsHeaderDialog(QDialog):
    """游戏全局设置：查看 / 修改 models.txt 的 Header 字段。

    列表只读当前 models.txt 里已有的 Header；「添加」从手册字段表里挑
    尚未出现的字段。保存时按行改写 models.txt（load/know 行原样保留）。
    """

    def __init__(self, panel, models):
        super().__init__(panel)
        self.panel = panel
        self.models = models
        self.setWindowTitle("游戏全局设置（models.txt Header）")
        self.resize(520, 420)
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.addWidget(QLabel(
            "models.txt 的全局设置字段。双击「值」可修改；"
            "「添加」可选手册里未出现的字段。"))
        self.tree = QTreeWidget()
        self.tree.setColumnCount(3)
        self.tree.setHeaderLabels(["字段", "值", "说明"])
        self.tree.setColumnWidth(0, 170)
        self.tree.setColumnWidth(1, 70)
        self.tree.itemDoubleClicked.connect(self._edit_item)
        root.addWidget(self.tree, 1)
        row = QHBoxLayout()
        b_add = QPushButton("＋ 添加")
        b_add.clicked.connect(self._add_field)
        b_del = QPushButton("✕ 删除")
        b_del.clicked.connect(self._del_field)
        b_save = QPushButton("保存")
        b_save.setObjectName("primaryBtn")
        b_save.clicked.connect(self._save)
        b_close = QPushButton("关闭")
        b_close.clicked.connect(self.accept)
        for b in (b_add, b_del, b_save, b_close):
            row.addWidget(b)
        row.addStretch(1)
        root.addLayout(row)
        self._fill()

    def _fill(self):
        """把 models.txt 当前的 Header 字段填进表。"""
        self.tree.clear()
        for f, v in self.models.header:
            spec, desc = MODELS_HEADER_FIELDS.get(f, ("?", ""))
            it = QTreeWidgetItem([f, v, desc])
            it.setData(0, Qt.UserRole, f)
            it.setData(0, Qt.UserRole + 1, spec)
            self.tree.addTopLevelItem(it)
        if not self.models.header:
            self.tree.addTopLevelItem(QTreeWidgetItem(
                ["（当前 models.txt 没有全局设置字段）", "", ""]))

    def _edit_item(self, it, col):
        if it is None or col != 1:
            return
        f = it.data(0, Qt.UserRole)
        if not f:
            return
        cur = it.text(1)
        val, ok = QInputDialog.getText(self, "修改字段", f"{f} 的新值：",
                                       text=cur)
        if not ok:
            return
        it.setText(1, val.strip())

    def _add_field(self):
        present = {f for f, _v in self.models.header}
        choices = [f for f in MODELS_HEADER_FIELDS if f not in present]
        if not choices:
            QMessageBox.information(self, "添加字段",
                                    "手册里的字段都已经在 models.txt 里了。")
            return
        f, ok = QInputDialog.getItem(self, "添加字段", "选择要添加的字段：",
                                     choices, 0, False)
        if not ok or not f:
            return
        spec, desc = MODELS_HEADER_FIELDS.get(f, ("?", ""))
        default = "0" if spec == "0/1" else "1"
        it = QTreeWidgetItem([f, default, desc])
        it.setData(0, Qt.UserRole, f)
        it.setData(0, Qt.UserRole + 1, spec)
        # 去掉占位行
        for i in range(self.tree.topLevelItemCount()):
            p = self.tree.topLevelItem(i)
            if not p.data(0, Qt.UserRole):
                self.tree.takeTopLevelItem(i)
                break
        self.tree.addTopLevelItem(it)

    def _del_field(self):
        it = self.tree.currentItem()
        if it is None or not it.data(0, Qt.UserRole):
            QMessageBox.information(self, "删除字段", "先选中一个字段。")
            return
        self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(it))

    def _save(self):
        fields = []
        for i in range(self.tree.topLevelItemCount()):
            it = self.tree.topLevelItem(i)
            f = it.data(0, Qt.UserRole)
            if not f:
                continue
            fields.append((f, it.text(1).strip()))
        try:
            with open(self.models.path, "r", encoding="utf-8",
                      errors="replace") as fp:
                raw = fp.read()
        except OSError as ex:
            QMessageBox.warning(self, "保存失败", str(ex))
            return
        keep = [f for f, _v in fields]
        lines = raw.splitlines(keepends=True)
        out = []
        for ln in lines:
            code, _c = split_comment(ln)
            t = code.split()
            if t and t[0].lower() in MODELS_HEADER_FIELDS:
                continue              # 旧 Header 行全部去掉，下面统一重写
            out.append(ln)
        # 把新 Header 插到第一条 load/know 之前（或文件末尾）
        new_lines = ["%s\t%s\n" % (f, v) for f, v in fields]
        at = len(out)
        for i, ln in enumerate(out):
            t = ln.split()
            if t and t[0].lower() in ("load", "know"):
                at = i
                break
        out[at:at] = new_lines
        try:
            with open(self.models.path, "w", encoding="utf-8",
                      newline="") as fp:
                fp.write("".join(out))
        except OSError as ex:
            QMessageBox.warning(self, "保存失败", str(ex))
            return
        # 同步内存里的 models 对象
        self.models.header = list(fields)
        self.panel._kind_cache = None
        self._fill()
        QMessageBox.information(self, "游戏全局设置", "已保存到 models.txt。")



class EntItemDelegate(QStyledItemDelegate):
    """实体列表：被别家 load 的（子实体）在行右边缘画个深灰花体 sub。"""

    SUB_FONTS = ("Segoe Script", "Bradley Hand ITC", "Comic Sans MS",
                 "Viner Hand ITC", "Times New Roman")
    SUB_COLOR = QColor(104, 110, 122)          # 深灰
    SUB_COLOR_SEL = QColor(206, 212, 224)      # 选中行上换个浅灰

    def paint(self, p, opt, idx):
        # load 实体：行首画一个 * 标记（仅标记，不参与检索），文字右移
        is_load = bool(idx.data(Qt.UserRole + 2))
        if is_load:
            opt.rect = QRect(opt.rect.left() + 16, opt.rect.top(),
                             max(0, opt.rect.width() - 16), opt.rect.height())
        super().paint(p, opt, idx)
        if is_load:
            sel = bool(opt.state & QStyle.State_Selected)
            p.save()
            f = QFont(opt.font)
            f.setBold(True)
            p.setFont(f)
            p.setPen(QColor(255, 196, 42) if sel else QColor(176, 160, 60))
            p.drawText(QRect(opt.rect.left() - 16, opt.rect.top(), 16,
                             opt.rect.height()),
                       Qt.AlignLeft | Qt.AlignVCenter, "*")
            p.restore()
        if not idx.data(Qt.UserRole + 1):
            return
        sel = bool(opt.state & QStyle.State_Selected)
        f = QFont(opt.font)
        for fam in self.SUB_FONTS:
            f.setFamily(fam)
            if QFontInfo(f).family().replace(" ", "") == fam.replace(" ", ""):
                break
        f.setItalic(True)
        f.setPointSize(max(7, (opt.font.pointSize() or 10) - 1))
        p.setFont(f)
        p.setPen(self.SUB_COLOR_SEL if sel else self.SUB_COLOR)
        fm = QFontMetrics(f)
        w = fm.width("sub") + 8
        r = QRect(opt.rect.right() - w - 4, opt.rect.top(),
                  w, opt.rect.height())
        p.drawText(r, Qt.AlignRight | Qt.AlignVCenter, "sub")


class AnimItemDelegate(QStyledItemDelegate):
    """动画列表项：名称后面追加 Times New Roman 标记。

    A —— 红色加粗：该动画里有攻击框
    f —— 斜体：该动画里有 @script / @cmd 脚本设置
    S —— 金黄色 + Showcard Gothic：摔技（调用了 slamstart 系列）
    """

    MARK_W = 11
    SLAM_FONTS = ("Showcard Gothic", "Impact", "Viner Hand ITC",
                  "Times New Roman")
    SLAM_COLOR = QColor(255, 196, 42)      # 金黄
    SLAM_COLOR_DIM = QColor(176, 132, 20)  # 选中行上，别被高亮吃掉
    SCRIPT_COLOR = QColor(40, 92, 196)     # 深蓝：这一动画里有脚本调用
    SCRIPT_COLOR_SEL = QColor(150, 190, 255)   # 选中行上换个亮一点的蓝

    def paint(self, p, opt, idx):
        name = idx.data(Qt.DisplayRole) or ""
        marks = idx.data(Qt.UserRole) or ""
        sel = bool(opt.state & QStyle.State_Selected)
        if sel:
            p.fillRect(opt.rect, opt.palette.color(QPalette.Highlight))
        else:
            br = idx.data(Qt.BackgroundRole)
            if isinstance(br, QBrush) and br.style() != Qt.NoBrush:
                p.fillRect(opt.rect, br)
            elif idx.row() % 2:
                p.fillRect(opt.rect, opt.palette.color(QPalette.AlternateBase))
        if sel:
            fg = opt.palette.color(QPalette.HighlightedText)
        else:
            fb = idx.data(Qt.ForegroundRole)
            fg = fb.color() if isinstance(fb, QBrush) \
                else opt.palette.color(QPalette.Text)
        r = opt.rect.adjusted(4, 0, -4, 0)
        p.setFont(opt.font)
        fm = QFontMetrics(opt.font)
        w = _text_width(fm, name) + 4
        p.setPen(fg)
        p.drawText(QRect(r.left(), r.top(), w, r.height()),
                   Qt.AlignLeft | Qt.AlignVCenter, name)
        x = r.left() + w + 4
        tf = QFont("Times New Roman", opt.font.pointSize() or 10)
        for ch in marks:
            if x + self.MARK_W > r.right():
                break
            if ch == "A":
                tf.setBold(True)
                tf.setItalic(False)
                p.setPen(QColor(255, 0, 0))
            elif ch == "S":
                # 摔技：换一套更“招摇”的字体，并且比别的标记宽一点
                sf = QFont(opt.font)
                for fam in self.SLAM_FONTS:
                    sf.setFamily(fam)
                    if QFontInfo(sf).family().replace(" ", "") \
                            == fam.replace(" ", ""):
                        break
                sf.setBold(True)
                sf.setPointSize((opt.font.pointSize() or 10) + 2)
                p.setFont(sf)
                p.setPen(self.SLAM_COLOR)
                p.drawText(QRect(int(x) - 1, r.top() - 1,
                                 self.MARK_W + 4, r.height()),
                           Qt.AlignCenter, ch)
                x += self.MARK_W + 3
                p.setFont(tf)
                continue
            else:
                tf.setBold(False)
                tf.setItalic(True)
                # f = 有 @script / @cmd：深蓝色，和名字的灰白分开
                p.setPen(self.SCRIPT_COLOR_SEL if sel
                         else self.SCRIPT_COLOR)
            p.setFont(tf)
            p.drawText(QRect(int(x), r.top(), self.MARK_W, r.height()),
                       Qt.AlignCenter, ch)
            x += self.MARK_W
        p.setFont(opt.font)


# ============================================================ 主面板
class OpenBorPanel(QWidget):
    # 三种编辑模式
    MODE_ANIM, MODE_TEXT, MODE_CMP = "anim", "text", "cmp"

    def __init__(self, parent=None):
        super().__init__(parent)
        self.data_dir = None
        self.root_dirs = []
        self.models = None
        self.entities = []
        self._sub_names = set()   # 被别家 load 的实体名（小写）
        self._sub_loaders = {}    # 子实体名（小写）→ [load 它的实体名]
        self._scan_meta = {}      # 实体路径（规范化）→ {loads, marks}
        self._scan_source = ""    # "缓存" / ""：扫描结果从哪来
        self.doc = None
        self._ent_name = None
        self._loaded_path = None  # #150：最后成功装载的实体路径（列表回滚基准）
        self._cur_issues = []
        # #163：手动深度检错的结果快照，键为规范化实体路径，值为
        # (文件指纹, issues)。问题清单刷新时并进实时浅检错结果一起显示。
        self._deep_issues = {}
        # #166：硬用「注册名与文件内 name 不一致」的已有 txt 时记下注册名，
        # _issues_for_display 会实时追加一条错误（不会被浅检错覆盖）。
        self._name_mismatch = {}
        self.anim_idx = None
        self.frame_idx = 0
        self._saved_text = ""     # 上次装载 / 存盘时的文档文本（判“真改了吗”的基准）
        self._loading = False
        self._mode = self.MODE_ANIM          # 动画编辑 / 文本编辑 / 对照
        self._cmp_sizes = [620, 560]         # 对照模式左右两栏宽度
        self._undo = BorUndo()
        self._undo_base = None        # 上一次“封口”时的稳定状态
        self._undo_pre = None         # 本次操作的前态（封口时用）
        self._seal_timer = QTimer(self)
        self._seal_timer.setSingleShot(True)
        self._seal_timer.timeout.connect(self._undo_seal)
        self._txt_original = ""
        self._txt_line = -1          # 上次同步时光标所在行（换行才算改完一行）
        # 文本模式的列表重建防抖：停止输入一小段后再重扫，避免每个按键都 O(N)
        self._txt_scan_timer = QTimer(self)
        self._txt_scan_timer.setSingleShot(True)
        self._txt_scan_timer.setInterval(250)
        self._txt_scan_timer.timeout.connect(self._refresh_text_lists)
        # 统一撤销栈：文本改动防抖后同步回文档，产生同一条撤销记录
        self._txt_sync_timer = QTimer(self)
        self._txt_sync_timer.setSingleShot(True)
        self._txt_sync_timer.setInterval(400)
        self._txt_sync_timer.timeout.connect(self._sync_text_to_doc)
        self._play_mode = None
        self._play_start = None       # 空格播放的起始帧（播完自动回位）
        self.play_timer = QTimer(self)
        self.play_timer.timeout.connect(self._play_advance)
        # ---- 本地偏好 ----
        st = _load_settings()
        self._settings = st
        self.bbox_color = QColor(st.get("bbox_color", "#3c8cff"))
        self.attack_color = QColor(st.get("attack_color", "#ff4646"))
        self._muted = bool(st.get("muted", False))
        self._night = bool(st.get("night", False))
        cs = st.get("cmp_sizes")
        if isinstance(cs, list) and len(cs) == 2:
            self._cmp_sizes = cs
        self._align = st.get("align", "offset")
        self._show_dm = bool(st.get("dm", True))   # 画布是否显示 drawmethod
        self._dm_new = True          # drawmethod 写法：True=子命令（新）
                                     # False=一整行 10 个整数（老）；随帧自动检测
        self._last_dir = st.get("last_dir", "")
        self._last_img_dir = st.get("last_img_dir", "")   # 上次选图片的目录
        self._ent_order = []          # 实体列表的显示顺序（存实体下标）
        self._sort_alpha = False      # 实体列表是否按字典序
        self._type_filter = ""        # 只看某一类实体（"" = 全部）
        self._ent_type = {}           # 实体下标 -> type 字段
        self._deep_done = False       # 本次导入是否已做过深度检错
        self._deep_running = False    # #163：深度检错进行中，禁止插入重扫
        self._quick_import = False    # 上次导入跳过了浅检错（深度检错要补做）
        self._bbox_clip = None        # BBox 复制 / 粘贴剪贴板
        self._atk_clip = None         # Attack 复制 / 粘贴剪贴板
        self._importing = False       # 正在扫描（防止重入）
        self._abort_scan = False      # 中止载入：后续实体不再继续
        # ---- 动画显示增强 ----
        self._sim_gravity = None      # 跳跃重力；None = 按 jumpframe 初速自动定
        self._sim_imgs = {}           # 生成物 / 假人用的图片缓存（路径 → QImage）
        self._ext_docs = {}           # 别的实体文档缓存（小写名 → EntityDoc）
        self._preview_win = None      # 打开的“攻击预览”窗口
        self._slam_win = None         # 打开的“摔技演示”窗口
        self.setObjectName("borRoot")
        self.setStyleSheet(QSS)
        self._build_ui()
        self._enter_mode(self.MODE_ANIM)     # 默认动画编辑模式
        self.canvas.set_align_mode(self._align)
        self.canvas.btn_mute.setChecked(self._muted)
        self.canvas._apply_mute_look()
        self.canvas.set_show_dm(self._show_dm)
        self._apply_night()
        # ---- 自动载入上次打开的 data 目录 ----
        if self._last_dir and os.path.isdir(self._last_dir) and \
                os.path.exists(os.path.join(self._last_dir, "models.txt")):
            QTimer.singleShot(0, lambda: self.import_folder(self._last_dir))

    def _save_pref(self, key, value):
        self._settings[key] = value
        _save_settings(self._settings)

    def _apply_night(self):
        """文本编辑区夜间模式。"""
        if getattr(self, "highlighter", None) is None:
            return
        self.txt_edit.setStyleSheet(
            "QTextEdit{background:#1e2127;color:#d7dae0;"
            "selection-background-color:#3a6ea5;}" if self._night else "")
        self.txt_edit.set_night(self._night)
        self.highlighter.set_night(self._night)
        # 纯图标按钮：当前是夜间就显示"太阳"（点了回日间），反之显示月亮
        self.btn_night.setIcon(res_icon("icons8-sun.png" if self._night
                                        else "icons8-moon.png"))
        self.btn_night.setToolTip("切到日间模式" if self._night
                                  else "切到夜间模式")

    def _toggle_night(self):
        self._night = not self._night
        self._save_pref("night", self._night)
        self._apply_night()

    def eventFilter(self, obj, e):
        """列表的小快捷键：动画列表 Delete 删除；实体列表点 sub 出提示。"""
        if obj is getattr(self, "anim_list", None) \
                and e.type() == QEvent.KeyPress \
                and e.key() == Qt.Key_Delete:
            self.del_anim()
            return True
        if obj is getattr(self, "ent_list", None) \
                and e.type() == QEvent.MouseButtonPress \
                and e.button() == Qt.LeftButton:
            it = self.ent_list.itemAt(e.pos())
            if it is not None and it.data(Qt.UserRole + 1):
                r = self.ent_list.visualItemRect(it)
                if e.pos().x() >= r.right() - 42:   # sub 标记的命中区
                    QToolTip.showText(
                        e.globalPos(), self._sub_tip(it.text()),
                        self.ent_list, QRect(e.pos(), QSize(1, 1)), 4000)
                    # 不拦截：提示照弹，行也照常选中
            return False
        return super().eventFilter(obj, e)

    # ---------------- UI 构建 ----------------
    def _build_ui(self):
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(0)
        sp = QSplitter(Qt.Horizontal)
        lay.addWidget(sp)

        # ---- 左列 ----
        left = QWidget()
        left.setMinimumWidth(170)
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 6, 0)
        lv.setSpacing(6)
        btn = QPushButton("导入data/pak")
        btn.setObjectName("primaryBtn")
        btn.setToolTip("选择含 models.txt 的 DATA 目录，或一个 .pak 打包文件（自动解包）")
        btn.clicked.connect(self._import_data_or_pak)
        lv.addWidget(btn)
        btn_gset = QPushButton("游戏全局设置")
        btn_gset.setToolTip("查看 / 修改 models.txt 的 Header 全局设置字段")
        btn_gset.clicked.connect(self.open_global_settings)
        lv.addWidget(btn_gset)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.progress.setFixedHeight(8)
        self.progress.setTextVisible(False)
        self.progress.setStyleSheet(
            "QProgressBar::chunk { background-color: #4caf50; }")
        lv.addWidget(self.progress)
        lv.addWidget(_section("实体列表"))
        # 新建实体放在列表**上面**：图标按钮，和排序 / 刷新 / 深度检错一排
        srow = QHBoxLayout()
        srow.setSpacing(4)
        self.btn_ent_new = _img_btn(
            "icons8-add.png",
            "新建实体：起一个名字，再在指定位置建同名 txt（写入 name 行）\n"
            "也可直接选一个已有 txt：name 一致则直接载入，不一致时三选一；\n"
            "两种情况都会在 models.txt 里注册",
            self.new_entity_file)
        # 删除实体：和右键菜单一样，弹出「浅删除 / 深删除」两级选择
        self.btn_ent_del = _img_btn(
            "icons8-close.png",
            "删除选中的实体：\n"
            "浅删除＝只从 models.txt 摘掉注册行；\n"
            "⚠ 深删除＝连同角色 txt 所在文件夹（含所有子文件夹）一起删掉，"
            "不可恢复",
            self.del_entity_current)
        self.btn_mugen = _img_btn(
            "mugen.png",
            "导入 MUGEN 角色：选一个 .def，自动解析同目录的 .sff/.air/"
            ".snd/.act/.cns/.cmd，\n生成带完整 txt、图片、音效的 "
            "OpenBOR 角色文件夹并可注册进 models.txt",
            self.import_mugen_character)
        #self.btn_sort = QPushButton("字典序")
        self.btn_sort = _img_btn(
            "icons8-az.png",
            "按名排序；再按一次恢复文件顺序",
            self._toggle_sort)
        self.btn_sort.setCheckable(True)
        #self.btn_sort.setToolTip("")
        #self.btn_sort.clicked.connect(self._toggle_sort)
        self.btn_deep = _img_btn(
            "icons8-medkit.png",
            "深度检错：逐个实体检查图片/音频引用，并按手册预设函数表 + "
            "@cmd 函数（较慢）",
            self.deep_check)
        self.btn_reload = _img_btn(
            "icons8-restart.png",
            "刷新：重新读一遍 models.txt，按注册信息重建实体列表\n"
            "（失效 / 已注销的条目会被剔除）并重新检错",
            self.reload_folder)
        srow.addWidget(self.btn_ent_new)
        srow.addWidget(self.btn_ent_del)
        srow.addWidget(self.btn_sort)
        srow.addWidget(self.btn_reload)
        srow.addWidget(self.btn_deep)
        srow.addWidget(self.btn_mugen)
        srow.addStretch(1)
        lv.addLayout(srow)
        # 只看某一类实体（player / enemy / npc / …）
        frow = QHBoxLayout()
        frow.setSpacing(4)
        frow.addWidget(_lbl("类别"))
        self.cmb_type = SafeComboBox()
        self.cmb_type.addItem("全部")
        self.cmb_type.setToolTip("只看指定 type 的实体（OpenBOR 的类型）")
        self.cmb_type.set_deferred(self._apply_type_filter)
        frow.addWidget(self.cmb_type, 1)
        lv.addLayout(frow)
        self.ent_list = QListWidget()
        self.ent_list.setAlternatingRowColors(True)
        self.ent_list.setItemDelegate(EntItemDelegate(self.ent_list))
        self.ent_list.currentRowChanged.connect(self._on_entity_selected)
        self.ent_list.installEventFilter(self)   # 点右缘 sub → 原位小提示
        self.ent_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.ent_list.customContextMenuRequested.connect(self._ent_ctx)
        # 「添加实体」（选已有 txt）不再列出按钮：注册新实体从上面的
        # 「新建实体」起步，或直接往 models.txt 里手写一行 load
        lv.addWidget(self.ent_list, 1)
        # 中止载入：放在列表**下方**（上面已经没有空间了）
        self.btn_abort = QPushButton("中止载入")
        self.btn_abort.setToolTip(
            "载入实体时按下：暂停载入并弹窗确认是否中止。\n"
            "已载入的实体会保留，后续实体不再继续载入。\n"
            "没有在载入时按下没有任何效果。")
        self.btn_abort.clicked.connect(self._on_abort_import)
        lv.addWidget(self.btn_abort)
        self.lbl_scan = QLabel("")
        self.lbl_scan.setProperty("role", "dim")
        self.lbl_scan.setWordWrap(True)
        lv.addWidget(self.lbl_scan)
        sp.addWidget(left)

        # ---- 中列（窄） ----
        mid = QWidget()
        mid.setMinimumWidth(220)
        mv = QVBoxLayout(mid)
        mv.setContentsMargins(0, 0, 6, 0)
        mv.setSpacing(6)
        erow = QHBoxLayout()
        erow.setSpacing(6)
        self.lbl_entity = QLabel("（未选择实体）")
        self.lbl_entity.setProperty("role", "title")
        self.lbl_entity.setTextFormat(Qt.RichText)
        erow.addWidget(self.lbl_entity, 1)
        mv.addLayout(erow)
        # 模式切换：三个互斥按钮（动画编辑 / 文本编辑 / 对照模式）
        mrow = QHBoxLayout()
        mrow.setSpacing(4)
        #self.btn_mode_anim = QPushButton("动画编辑")
        #self.btn_mode_text = QPushButton("文本编辑")
        #self.btn_mode_cmp = QPushButton("对照模式")
        self.btn_mode_anim = make_btn("icons8-aedi.png", "动画编辑")
        self.btn_mode_text = make_btn("icons8-tedi.png", "文本编辑")
        self.btn_mode_cmp = make_btn("icons8-dual.png", "对照模式")
        
        
        for b, tip in (
                (self.btn_mode_anim, "画布 + 设置区 + 时间轴"),
                (self.btn_mode_text, "直接编辑 TXT（Ctrl+滚轮缩放字号）"),
                (self.btn_mode_cmp, "左右分栏，两侧同步编辑")):
            b.setCheckable(True)
            b.setToolTip(tip)
            b.setStyleSheet(MODE_BTN_QSS)
            mrow.addWidget(b)
        self.mode_group = QButtonGroup(self)
        self.mode_group.setExclusive(True)
        for i, b in enumerate((self.btn_mode_anim, self.btn_mode_text,
                               self.btn_mode_cmp)):
            self.mode_group.addButton(b, i)
        self.mode_group.buttonClicked[int].connect(self._on_mode_clicked)
        self.btn_mode_anim.setChecked(True)
        mv.addLayout(mrow)

        mv.addWidget(_section("动画列表"))
        self.anim_list = QListWidget()
        self.anim_list.setAlternatingRowColors(True)
        self.anim_list.setItemDelegate(AnimItemDelegate(self.anim_list))
        self.anim_list.currentRowChanged.connect(self._on_anim_selected)
        self.anim_list.installEventFilter(self)  # Delete = 删除选中动画
        self.anim_list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.anim_list.customContextMenuRequested.connect(self._anim_ctx)
        mv.addWidget(self.anim_list, 3)
        arow = QHBoxLayout()
        arow.setSpacing(6)
        b_add = QPushButton("添加")
        b_del = QPushButton("删除")
        b_add.setToolTip("添加动画")
        b_del.setToolTip("删除选中动画")
        b_add.clicked.connect(self.add_anim)
        b_del.clicked.connect(self.del_anim)
        arow.addWidget(b_add)
        arow.addWidget(b_del)
        arow.addStretch(1)
        mv.addLayout(arow)

        mv.addWidget(_section("Header"))
        self.header_tree = QTreeWidget()
        self.header_tree.setColumnCount(2)
        self.header_tree.setHeaderLabels(["字段", "值"])
        self.header_tree.setColumnWidth(0, 132)      # 字段列加宽
        self.header_tree.setColumnWidth(1, 90)       # 值列相应收窄
        self.header_tree.setRootIsDecorated(False)   # 字段列文字顶到最左
        self.header_tree.setAlternatingRowColors(True)
        self.header_tree.itemDoubleClicked.connect(
            lambda *_: self.edit_header_field())
        self.header_tree.itemSelectionChanged.connect(
            self._on_header_item_activated)
        mv.addWidget(self.header_tree, 3)
        hrow = QHBoxLayout()
        hrow.setSpacing(6)
        for text, fn in (("新建", self.add_header_field),
                         ("改值", self.edit_header_field),
                         ("删除", self.del_header_field)):
            b = QPushButton(text)
            b.clicked.connect(fn)
            hrow.addWidget(b)
        hrow.addStretch(1)
        mv.addLayout(hrow)

        mv.addWidget(_section("问题"))
        self.issues = QTextEdit()          # 用富文本：错误红色加粗
        self.issues.setReadOnly(True)
        mv.addWidget(self.issues, 2)
        sp.addWidget(mid)

        # ---- 右列 ----
        # 动画编辑区：画布 + 设置区 + 时间轴（文本模式下整体隐藏）
        self.anim_area = QWidget()
        av = QVBoxLayout(self.anim_area)
        av.setContentsMargins(0, 0, 0, 0)
        av.setSpacing(6)
        self.canvas = BorCanvas(self)
        av.addWidget(self.canvas, 1)

        # 设置区：等宽分组卡片纵向排列，可滚动
        self.ctrl_scroll = QScrollArea()
        self.ctrl_scroll.setWidgetResizable(True)
        self.ctrl_scroll.setMaximumHeight(300)
        self.ctrl_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        ctrl = QWidget()
        self.ctrl_scroll.setWidget(ctrl)
        cv = QVBoxLayout(ctrl)
        cv.setContentsMargins(2, 2, 2, 2)
        cv.setSpacing(8)
        cv.addWidget(self._build_anim_header_box())
        cv.addWidget(self._build_frame_box())
        cv.addWidget(self._build_attack_box())
        cv.addWidget(self._build_jump_box())     # 跳帧命令独占一行
        cv.addWidget(self._build_dm_box())       # DrawMethod 独占一行
        cv.addStretch(1)
        av.addWidget(self.ctrl_scroll)

        # 时间轴 + 帧操作
        self.tbar = QHBoxLayout()
        self.tbar.setSpacing(6)
        self.tbar.setContentsMargins(2, 0, 2, 0)
        self.tbar.addWidget(_section("帧"))
        for icon, fn, tip in (
                ("icons8-add-image.png", self.add_frame,
                 "增加帧：在本帧后插新帧（可多选图片）"),
                ("icons8-delete-image.png", self.del_frame, "删除帧：删除本帧"),
                ("icons8-replace.png", self.replace_frame,
                 "替换帧：换本帧图片（只选一张；双击时间轴上的帧同效）"),
                ("icons8-duplicate.png", self.dup_frame,
                 "复制帧：复制本帧（只复制图片，不带设置）")):
            self.tbar.addWidget(_img_btn(icon, tip, fn))
        self.btn_slam = QPushButton("S 摔技")
        self.btn_slam.setToolTip(
            "摔技演示：新开一个窗口，挑一个受击对象，把这套 slam 动作"
            "按脚本函数的顺序演一遍\n"
            "（只有调用了 slamstart / slamstart2 / slamstart3 的动画才能按）")
        self.btn_slam.setStyleSheet(
            "QPushButton{color:#b07c08;border:1px solid #d8a52a;"
            "border-radius:4px;padding:3px 8px;font-weight:bold;}"
            "QPushButton:hover{background:#fdf1d2;}"
            "QPushButton:pressed{background:#f7e3ae;}"
            "QPushButton:disabled{color:#9aa0a8;border-color:#c8ccd2;"
            "background:transparent;}")
        self.btn_slam.setEnabled(False)
        self.btn_slam.clicked.connect(self.open_slam_preview)
        self.tbar.addWidget(self.btn_slam)
        self.tbar.addStretch(1)
        #hint = QLabel("左键平移　右键画框　中键画点　"
        #              "空格播放　←→切帧")
        #hint.setProperty("role", "dim")
        #self.tbar.addWidget(hint)
        av.addLayout(self.tbar)
        self.timeline = BorTimeline(self)
        av.addWidget(self.timeline)

        # 保存 / 重载
        self.srow = QHBoxLayout()
        self.srow.setSpacing(6)
        self.srow.setContentsMargins(2, 0, 2, 0)
        b_save = QPushButton("保存")
        b_save.setObjectName("primaryBtn")
        b_save.setToolTip("写回当前实体的 TXT")
        b_save.clicked.connect(self.save_entity)
        b_reload = QPushButton("重载")
        b_reload.setToolTip("放弃改动，重读 TXT")
        b_reload.clicked.connect(self.reload_entity)
        # #168：单独给当前实体做一次浅检错 + 深度检错（结果刷新问题清单）
        self.btn_recheck = QPushButton("重新检错")
        self.btn_recheck.setToolTip(
            "重新检错：只对当前实体做一次浅检错 + 深度检错，\n"
            "问题的增减会立即反映到下方问题清单")
        self.btn_recheck.clicked.connect(
            lambda: self.recheck_current_entity())
        self.lbl_dirty = QLabel("")
        self.lbl_dirty.setProperty("role", "warnText")
        self.srow.addWidget(b_save)
        self.srow.addWidget(b_reload)
        self.srow.addWidget(self.btn_recheck)
        self.srow.addStretch(1)
        self.srow.addWidget(self.lbl_dirty)
        av.addLayout(self.srow)

        # ---- 文本编辑区（初始隐藏） ----
        self.text_area = QWidget()
        tv = QVBoxLayout(self.text_area)
        tv.setContentsMargins(0, 0, 0, 0)
        tv.setSpacing(6)
        self.txt_edit = BorTextEdit()
        # 撤销走统一的文档撤销栈（undo_edit），禁用 QTextEdit 自带的另一套
        self.txt_edit.setUndoRedoEnabled(False)
        # #158：动画编辑页的文本区显示行号（纯文本 / 对照模式共用本实例）
        self.txt_edit.set_line_numbers(True)
        f = QFont("Consolas")
        f.setStyleHint(QFont.Monospace)
        f.setPointSize(10)
        self.txt_edit.setFont(f)
        self.txt_edit.setLineWrapMode(QTextEdit.NoWrap)
        self.highlighter = BorHighlighter(self.txt_edit.document())
        self.txt_edit.textChanged.connect(self._on_txt_changed)
        # 光标换行 = 上一行改完，这时才把文本同步回文档
        self.txt_edit.cursorPositionChanged.connect(self._on_txt_cursor)
        # #170：对照模式那串「左侧改动→右侧跳行闪烁」灰色提示已删除
        self._build_find_bar(tv)
        tv.addWidget(self.txt_edit, 1)
        self.erow2 = QHBoxLayout()
        self.erow2.setSpacing(6)
        # 「关闭 / 保存并关闭」已去掉：用中间那排模式按钮切回动画编辑
        self.btn_tsave = _img_btn("icons8-save.png",
                                   "保存：把编辑器里的文本写入 TXT",
                                   self.save_text)
        # 「重载」：第三方编辑软件改完 TXT 后，及时从磁盘重读，
        # 免得编辑器里那份旧文本一保存就把外部改动盖掉（write-after-write）
        self.btn_treload = _img_btn(
            "icons8-restart.png",
            "重载：从磁盘重新读取这个 TXT（放弃编辑器里的改动）\n"
            "第三方软件改完文件后按它，再编辑就不会写回旧内容",
            self.reload_text)
        self.lbl_txt_dirty = QLabel("")
        self.lbl_txt_dirty.setProperty("role", "warnText")
        self.btn_opt = _img_btn("icons8-magic.png",
                                 "一键优化：规整缩进/制表符/空行"
                                 "（需再保存才写入）",
                                 self.optimize_text)
        b_night = _img_btn("icons8-moon.png", "", self._toggle_night)
        b_night.setToolTip("切到夜间模式")
        self.btn_night = b_night
        # #168：文本页工具行（日间/夜间旁）也放一个纯图标检错按钮，
        # 功能与动画页「重新检错」完全一致。
        self.btn_trecheck = _img_btn(
            "icons8-medkit.png",
            "重新检错：只对当前实体做一次浅检错 + 深度检错，\n"
            "问题的增减会立即反映到问题清单",
            lambda: self.recheck_current_entity())
        self.erow2.addWidget(self.btn_tsave)
        self.erow2.addWidget(self.btn_treload)
        self.erow2.addWidget(self.btn_opt)
        self.erow2.addWidget(b_night)
        self.erow2.addWidget(self.btn_trecheck)
        self.erow2.addStretch(1)
        self.erow2.addWidget(self.lbl_txt_dirty)
        w = QWidget()
        w.setLayout(self.erow2)
        self.txt_bar = w
        tv.addWidget(w)

        # ---- 对照模式：左右分栏，分隔条可拖动 ----
        self.cmp_split = QSplitter(Qt.Horizontal)
        self.cmp_split.setChildrenCollapsible(False)
        self.cmp_split.addWidget(self.anim_area)
        self.cmp_split.addWidget(self.text_area)
        self.cmp_split.splitterMoved.connect(self._cmp_split_moved)

        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(0)
        rv.addWidget(self.cmp_split, 1)
        sp.addWidget(right)
        sp.setSizes([185, 240, 1000])
        sp.setStretchFactor(0, 0)
        sp.setStretchFactor(1, 0)
        sp.setStretchFactor(2, 1)

        # 注：Ctrl+Z / Ctrl+Shift+Z 由主窗口统一分发（见 main.undo / redo），
        # 这里不再单独挂快捷键，避免和索引图编辑器的撤销栈抢同一组按键。

    # ============================================================
    # 设置区：一行一行手写
    #
    # 这里刻意写成最笨的样子——不用网格、不用流式、不用列数常量。
    # 每一个 _row(...) 就是界面上的一行；
    # 里面每一个 self._xxx_field("命令名", 规格) 就是那一行上的一个控件。
    #
    # 要调整排版：把某一行整行剪切，粘贴到别的 _row(...) 里即可。
    # 要删掉某个字段：把它那一行注释掉。
    # 要加字段：复制一行，改命令名和规格。
    # ============================================================

    @staticmethod
    def _row(spacing=6):
        """新建一行（横向排布，末尾记得 addStretch）。"""
        r = QHBoxLayout()
        r.setSpacing(spacing)
        return r

    def _anim_field(self, label, spec):
        """动画级字段。label 只管显示，写进 txt 的用 field_cmd(label)。"""
        cmd = field_cmd(label)
        f = CmdField(self, cmd, spec, frame_level=False, label=label)
        self.anim_fields.append(f)
        return f.unit

    def _frame_field(self, label, spec):
        """帧级附加字段：登记进 self.frame_fields。"""
        cmd = field_cmd(label)
        f = CmdField(self, cmd, spec, frame_level=True, label=label)
        self.frame_fields.append(f)
        return f.unit

    def _atk_field(self, label, spec):
        """攻击框附加字段：登记进 self.atk_fields。"""
        cmd = field_cmd(label)
        f = CmdField(self, cmd, spec, frame_level=True, label=label)
        self.atk_fields.append(f)
        return f.unit

    @staticmethod
    def _more_btn(slot):
        b = QPushButton("更多 ▸")
        b.setStyleSheet(MORE_BTN_QSS)
        b.clicked.connect(slot)
        return b

    @staticmethod
    def _collapsed(rows):
        """把若干行装进一个默认隐藏的容器（配合“更多”按钮）。"""
        w = QWidget()
        v = QVBoxLayout(w)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)
        for r in rows:
            v.addLayout(r)
        w.setVisible(False)
        return w

    def _toggle_more(self):
        on = not self.more_widget.isVisible()
        self.more_widget.setVisible(on)
        self.btn_more.setText("更多 ▾" if on else "更多 ▸")

    def _toggle_fx_more(self):
        on = not self.fx_more_widget.isVisible()
        self.fx_more_widget.setVisible(on)
        self.btn_fx_more.setText("更多 ▾" if on else "更多 ▸")

    def _toggle_ax_more(self):
        on = not self.ax_more_widget.isVisible()
        self.ax_more_widget.setVisible(on)
        self.btn_ax_more.setText("更多 ▾" if on else "更多 ▸")

    # ---------------------------------------------------------- 动画 Header
    def _build_anim_header_box(self):
        gb = _styled_group("动画", "anim_header")
        v = QVBoxLayout(gb)
        v.setContentsMargins(10, 8, 10, 10)
        v.setSpacing(6)
        self.anim_fields = []

        # 第 1 行：loop 开关 + 起止帧
        r = self._row()
        self.btn_loop = QPushButton("loop ❌")
        self.btn_loop.setObjectName("loopBtn")
        self.btn_loop.setCheckable(True)
        self.btn_loop.setFlat(True)
        self.btn_loop.setToolTip("按一下启用循环（loop 1），再按关闭（loop 0）")
        self.btn_loop.clicked.connect(self._loop_toggled)
        r.addWidget(self.btn_loop)
        r.addWidget(_lbl("起"))
        self.sp_loop_s = NumEdit(0, 100000, 35)
        r.addWidget(self.sp_loop_s)
        r.addWidget(_lbl("止"))
        self.sp_loop_e = NumEdit(0, 100000, 35)
        r.addWidget(self.sp_loop_e)
        self.sp_loop_s.editingFinished.connect(self._loop_param_changed)
        self.sp_loop_e.editingFinished.connect(self._loop_param_changed)
        self.sp_loop_s.setEnabled(False)
        self.sp_loop_e.setEnabled(False)
        r.addWidget(self._anim_field("hitfx", ("path", "wav")))
        r.addWidget(self._anim_field("hitflash", ("name",)))
        r.addWidget(self._anim_field("followanim", ("int", 1, 10000)))
        r.addWidget(self._anim_field("followcond", ("combo", ["1", "2", "3", "4", "5"])))
        r.addStretch(1)
        v.addLayout(r)

        # 第 2 行
        r = self._row()
        r.addWidget(self._anim_field("mponly", ("combo", ["-1", "0", "1", "2"])))
        r.addWidget(self._anim_field("耗蓝", ("energy",)))
        r.addWidget(self._anim_field("cancel", ("cancel",)))
        r.addWidget(self._anim_field("range", ("ints", 2, -100000, 100000)))
        r.addWidget(self._anim_field("快攻", ("bi",)))
        r.addWidget(self._anim_field("单伤", ("bi",)))
        r.addStretch(1)
        v.addLayout(r)

        # 展开更多：动画 Header 不常用字段
        r = self._row()
        self.btn_more = self._more_btn(self._toggle_more)
        r.addWidget(self.btn_more)
        r.addStretch(1)
        v.addLayout(r)
        
        ma = self._row()
        ma.addWidget(self._anim_field("rangez", ("ints", 2, -100000, 100000)))
        ma.addWidget(self._anim_field("rangea", ("ints", 2, -100000, 100000)))
        ma.addWidget(self._anim_field("rangeb", ("ints", 2, -100000, 100000)))
        ma.addWidget(self._anim_field("flip帧", ("int", 0, 100000)))
        ma.addWidget(self._anim_field("quake帧", ("ints", 3, 0, 100000)))
        ma.addWidget(self._anim_field("weapon帧", ("ints", 2, 0, 100000)))
        ma.addStretch(1)
        
        mb = self._row()
        mb.addWidget(self._anim_field("subentity", ("name",)))
        #ma.addWidget(self._anim_field("custentity", ("name",)))
        mb.addWidget(self._anim_field("summon帧", ("ints", 5, 0, 100000)))
        mb.addWidget(self._anim_field("spawn帧", ("ints", 5, 0, 100000)))
        mb.addWidget(self._anim_field("unsummon帧", ("int", 0, 100000)))
        mb.addStretch(1)

        mc = self._row()
        mc.addWidget(self._anim_field("blockfx", ("path", "wav")))
        mc.addWidget(self._anim_field("blockflash", ("name",)))
        mc.addWidget(self._anim_field("dive", ("ints", 2, -100000, 100000)))
        mc.addWidget(self._anim_field("animheight", ("int", -100000, 100000)))
        mc.addWidget(self._anim_field("sync", ("name",)))
        mc.addWidget(self._anim_field("bouncefactor", ("int", 0, 100000)))
        mc.addStretch(1)

        md = self._row()
        md.addWidget(self._anim_field("chargetime", ("int", 0, 100000)))
        md.addWidget(self._anim_field("ignoreattackid", ("int", 0, 100000)))
        md.addWidget(self._anim_field("counterattack", ("bi",)))
        md.addWidget(self._anim_field("counterframe", ("ints", 3, 0, 100000)))
        md.addWidget(self._anim_field("counterrange", ("ints", 4, 0, 100000)))
        md.addStretch(1)

        me = self._row()
        me.addWidget(self._anim_field("custknife", ("name",)))
        me.addWidget(self._anim_field("custstar", ("name",)))
        me.addWidget(self._anim_field("custboomerang", ("name",)))
        me.addWidget(self._anim_field("custbomb", ("name",)))
        me.addWidget(self._anim_field("custpbomb", ("name",)))
        me.addStretch(1)

        mf = self._row()
        mf.addWidget(self._anim_field("shoot帧", ("ints", 2, 0, 100000)))
        mf.addWidget(self._anim_field("throw帧", ("ints", 2, 0, 100000)))
        mf.addWidget(self._anim_field("toss帧", ("ints", 2, 0, 100000)))
        mf.addStretch(1)

        self.more_widget = self._collapsed([ma, mb, mc, md, me, mf])
        v.addWidget(self.more_widget)
        return gb

    # ---------------------------------------------------------- 帧设置
    def _build_frame_box(self):
        gb = _styled_group("帧", "frame_basic")
        v = QVBoxLayout(gb)
        v.setContentsMargins(10, 8, 10, 10)
        v.setSpacing(6)
        self.frame_fields = []

        # 第 1 行：Delay
        r = self._row()
        r.addWidget(_lbl("Delay"))
        self.sp_delay = NumEdit(0, 100000, 35)
        self.sp_delay.editingFinished.connect(self._delay_changed)
        r.addWidget(self.sp_delay)
        r.addSpacing(6)

        # 第 1 行（续）：Offset
        r.addWidget(_lbl("Offset x,y"))
        self.sp_ox = NumEdit()
        self.sp_oy = NumEdit()
        self.sp_ox.editingFinished.connect(self._offset_changed)
        self.sp_oy.editingFinished.connect(self._offset_changed)
        r.addWidget(self.sp_ox)
        r.addWidget(self.sp_oy)
        r.addSpacing(6)

        # 第 1 行（续）：BBox
        self.sw_bbox = ColorSwatch(
            self.bbox_color, self._pick_bbox_color,
            "点击选择 BBox 框线颜色（背景色相近时换个鲜艳色）")
        r.addWidget(self.sw_bbox)
        r.addWidget(_lbl("BBox x,y,w,h"))
        self.sp_bbox = []
        for i, nm in enumerate(("x", "y", "w", "h")):
            s = NumEdit(w=40)
            s.setToolTip(f"bbox {nm}")
            s.editingFinished.connect(self._bbox_changed)
            r.addWidget(s)
            self.sp_bbox.append(s)
        r.addWidget(_lbl("z"))
        s1 = NumEdit(w=40)
        s1.setToolTip("bbox z")
        s1.editingFinished.connect(self._bbox_changed)
        r.addWidget(s1)
        self.sp_bbox.append(s1)
        r.addSpacing(6)
        r.addWidget(_icon_btn("✕", "#d0342c", "清除：写入 bbox 0 0 0 0 0（无框）",
                              self.clear_bbox))
        r.addWidget(_icon_btn("▶", "#2f6db3",
                              "继承：删除本帧 bbox，沿用前一帧设定",
                              self.inherit_bbox))
        r.addWidget(_icon_btn("⧉", "#2f6db3",
                              "复制：记下当前帧的完整 BBox 设置",
                              self.copy_bbox))
        r.addWidget(_icon_btn("⤵", "#2f9267",
                              "粘贴：把复制的 BBox 设置覆盖到当前帧",
                              self.paste_bbox))
        r.addStretch(1)
        v.addLayout(r)

        # 展开更多：帧附加命令
        r = self._row()
        self.btn_fx_more = self._more_btn(self._toggle_fx_more)
        r.addWidget(self.btn_fx_more)
        r.addStretch(1)
        v.addLayout(r)

        fa = self._row()
        fa.addWidget(self._frame_field("move", ("int", -100000, 100000)))
        fa.addWidget(self._frame_field("movea", ("int", -100000, 100000)))
        fa.addWidget(self._frame_field("movez", ("int", -100000, 100000)))
        fa.addWidget(self._frame_field("seta", ("int", -100000, 100000)))
        fa.addWidget(self._frame_field("sound", ("path", "wav")))
        fa.addStretch(1)

        fb = self._row()
        fb.addWidget(self._frame_field("alphamask", ("path", "png")))
        fb.addWidget(self._frame_field("idle", ("bi",)))
        fb.addWidget(self._frame_field("fshadow", ("int", 0, 100000)))
        fb.addWidget(self._frame_field("shadowcoords", ("ints", 2, -100000, 100000)))
        fb.addStretch(1)

        fc = self._row()
        fc.addWidget(self._frame_field("itembox", ("ints", 4, -100000, 100000)))
        fc.addWidget(self._frame_field("platform", ("ints", 8, -100000, 100000)))
        fc.addStretch(1)

        self.fx_more_widget = self._collapsed([fa, fb, fc])
        v.addWidget(self.fx_more_widget)
        return gb

    # ---------------------------------------------------------- 攻击框设置
    def _build_attack_box(self):
        gb = _styled_group("攻击框", "attack")
        v = QVBoxLayout(gb)
        v.setContentsMargins(10, 8, 10, 10)
        v.setSpacing(6)
        self.atk_fields = []

        # 第 1 行：颜色 + 类型 + 特殊类型 + 四个按钮
        r = self._row()
        self.sw_atk = ColorSwatch(
            self.attack_color, self._pick_attack_color,
            "点击选择攻击框框线颜色（背景色相近时换个鲜艳色）")
        r.addWidget(self.sw_atk)
        r.addWidget(_lbl("attack(#)"))
        self.sp_atk_no = NumEdit(1, 99, 35)
        self.sp_atk_no.editingFinished.connect(self._attack_changed)
        r.addWidget(self.sp_atk_no)
        r.addSpacing(16)
        # 勾选框控制“是否用特殊类型”：不勾就是普通 attack{#}
        self.ck_atk_special = QCheckBox("特殊")
        self.ck_atk_special.setToolTip(
            "勾选才使用特殊攻击类型（burn/shock/blast/freeze/steal）；\n"
            "取消勾选则回到普通 attack{#}")
        self.ck_atk_special.stateChanged.connect(self._atk_special_toggled)
        r.addWidget(self.ck_atk_special)
        self.cmb_atk_special = SafeComboBox()
        self.cmb_atk_special.addItem("无")
        self.cmb_atk_special.addItems(SPECIAL_ATTACK_TYPES)
        self.cmb_atk_special.setToolTip(
            "特殊攻击类型：选中后替代 attack{#}，类型(#) 失效")
        # 延迟提交：滚轮连换类型只在停手 / 鼠标移出后算一次修改
        self.cmb_atk_special.set_deferred(self._attack_changed)
        r.addWidget(self.cmb_atk_special)
        r.addSpacing(6)
        r.addWidget(_icon_btn("✕", "#d0342c", "清除：写入 attack 0（攻击判定结束）",
                              self.clear_attack))
        r.addWidget(_icon_btn("▶", "#2f6db3",
                              "继承：删除本帧 attack，沿用前一帧设定",
                              self.inherit_attack))
        r.addWidget(_icon_btn("⧉", "#2f6db3",
                              "复制：记下当前帧的完整 Attack 设置",
                              self.copy_attack))
        r.addWidget(_icon_btn("⤵", "#2f9267",
                              "粘贴：把复制的 Attack 设置覆盖到当前帧",
                              self.paste_attack))
        r.addSpacing(6)

        # 第 1 行（续）：坐标 / 伤害 / 标志位 / pause / z
        r.addWidget(_lbl("x/y/w/h"))
        self.sp_atk = []
        for nm in ("x", "y", "w", "h"):    
            s = NumEdit(w=40)
            s.setToolTip(f"攻击框 {nm}")
            s.editingFinished.connect(self._attack_changed)
            r.addWidget(s)
            self.sp_atk.append(s)
        r.addWidget(_lbl("伤害"))
        self.sp_atk_dmg = NumEdit(0, 100000, 35, double=True)
        self.sp_atk_dmg.editingFinished.connect(self._attack_changed)
        r.addWidget(self.sp_atk_dmg)
        r.addSpacing(16)
        r.addStretch(1)
        v.addLayout(r)
        
        r = self._row()
        self.ck_atk_kd = QCheckBox("击倒")
        self.ck_atk_kd.setToolTip("knockdown（freeze=冰冻秒数；blast 无此项）")
        self.ck_atk_block = QCheckBox("无法格挡")
        self.ck_atk_noflash = QCheckBox("无Flash")
        for ck in (self.ck_atk_kd, self.ck_atk_block, self.ck_atk_noflash):
            ck.stateChanged.connect(self._attack_changed)
            r.addWidget(ck)
        r.addSpacing(16)
        r.addWidget(_lbl("pause"))
        self.sp_atk_pause = NumEdit(0, 100000, 35)
        self.sp_atk_pause.editingFinished.connect(self._attack_changed)
        r.addWidget(self.sp_atk_pause)
        r.addWidget(_lbl("z"))
        self.sp_atk_z = NumEdit(0, 100000, 35)
        self.sp_atk_z.editingFinished.connect(self._attack_changed)
        r.addWidget(self.sp_atk_z)
        r.addStretch(1)
        v.addLayout(r)

        # 展开更多：攻击框附加命令
        r = self._row()
        self.btn_ax_more = self._more_btn(self._toggle_ax_more)
        r.addWidget(self.btn_ax_more)
        r.addStretch(1)
        v.addLayout(r)

        aa = self._row()
        aa.addWidget(self._atk_field("grabin", ("grabin",)))
        aa.addWidget(self._atk_field("jugglecost", ("int", 0, 100000)))
        aa.addWidget(self._atk_field("otg", ("combo", ["0", "1", "2"])))
        aa.addWidget(self._atk_field("dropv", ("ints", 3, -100000, 100000)))
        aa.addWidget(self._atk_field("nokill", ("bi",)))
        aa.addStretch(1)

        ab = self._row()
        ab.addWidget(self._atk_field("staydown", ("ints", 2, -100000, 100000)))
        ab.addWidget(self._atk_field("forcedirection", ("combo", ["-2", "-1", "0", "1", "2"])))
        ab.addWidget(self._atk_field("guardcost", ("int", 0, 100000)))
        ab.addWidget(self._atk_field("seal", ("ints", 2, 0, 100000)))
        ab.addWidget(self._atk_field("damageonlanding", ("int", -100000, 100000)))
        ab.addStretch(1)

        ac = self._row()
        ac.addWidget(self._atk_field("stun", ("int", 0, 100000)))
        ac.addWidget(self._atk_field("noreflect", ("bi",)))
        ac.addWidget(self._atk_field("forcemap", ("ints", 2, 0, 100000)))
        ac.addWidget(self._atk_field("dot", ("ints", 5, 0, 100000)))
        ac.addStretch(1)

        self.ax_more_widget = self._collapsed([aa, ab, ac])
        v.addWidget(self.ax_more_widget)
        return gb

    # ---------------------------------------------------------- 跳帧命令
    def _build_jump_box(self):
        gb = _styled_group("跳帧", "jump")
        r = self._row()
        gb.setLayout(r)
        r.setContentsMargins(10, 8, 10, 10)
        self._jf_rows = {}

        # ---- jumpframe：帧 / vy / vx / vz ----
        ck = QCheckBox("jumpframe")
        ck.stateChanged.connect(self._frame_cmd_changed)
        r.addWidget(ck)
        spins = []
        for nm in ("帧", "vy", "vx", "vz"):
            r.addWidget(_lbl(nm))
            s = _mk_spin(0, 100000, 46, deferred=True)
            s.setToolTip(f"jumpframe {nm}")
            s.setEnabled(False)
            s.set_deferred(self._frame_cmd_changed)   # 滚轮连改只算一次
            r.addWidget(s)
            spins.append(s)
        ck.toggled.connect(lambda on, ss=spins:
                           [w.setEnabled(on) for w in ss])
        self._jf_rows["jumpframe"] = (ck, spins)
        r.addSpacing(16)

        # ---- dropframe：帧 ----
        ck = QCheckBox("dropframe")
        ck.stateChanged.connect(self._frame_cmd_changed)
        r.addWidget(ck)
        spins = []
        r.addWidget(_lbl("帧"))
        s = _mk_spin(0, 100000, 46, deferred=True)
        s.setToolTip("dropframe")
        s.setEnabled(False)
        s.set_deferred(self._frame_cmd_changed)
        r.addWidget(s)
        spins.append(s)
        ck.toggled.connect(lambda on, ss=spins:
                           [w.setEnabled(on) for w in ss])
        self._jf_rows["dropframe"] = (ck, spins)
        r.addSpacing(16)

        # ---- landframe：帧 / 尘 ----
        ck = QCheckBox("landframe")
        ck.stateChanged.connect(self._frame_cmd_changed)
        r.addWidget(ck)
        spins = []
        for nm in ("帧", "尘"):
            r.addWidget(_lbl(nm))
            s = _mk_spin(0, 100000, 46, deferred=True)
            s.setToolTip(f"landframe {nm}")
            s.setEnabled(False)
            s.set_deferred(self._frame_cmd_changed)
            r.addWidget(s)
            spins.append(s)
        ck.toggled.connect(lambda on, ss=spins:
                           [w.setEnabled(on) for w in ss])
        self._jf_rows["landframe"] = (ck, spins)
        r.addSpacing(16)

        r.addStretch(1)
        return gb

    # ---------------------------------------------------------- DrawMethod
    # ---- DrawMethod 子命令面板 ----
    # 每个子命令一行：启用框 + 带合法范围校验的控件。
    # 规格：(子命令, 控件规格, 提示)
    #   ("f", lo, hi) / ("f2"/"f3", lo, hi)   1/2/3 个浮点（倍数，1=原样）
    #   ("i", lo, hi) / ("i4", lo, hi)        1/4 个整数
    #   ("chk",)                              勾选框：勾=写 1，不勾=不写这行
    #   ("combo",)                            下拉（alpha 0-6 / tintmode 1-6）
    #   ("color",)                            色表索引 或 R_G_B（手动校验）
    _DM_DEFS = (
        ("scale", ("f2", -8.0, 8.0), "整体缩放（1=原大，负数=镜像翻转）"),
        ("scalex", ("f", -8.0, 8.0), "只缩放宽；和 scale 同开时覆盖它的 x"),
        ("scaley", ("f", -8.0, 8.0), "只缩放高；和 scale 同开时覆盖它的 y"),
        ("shiftx", ("f", -8.0, 8.0), "倾斜（lean），1=顶部横移一个图宽"),
        ("rotate", ("i", 0, 359), "旋转角度（度）"),
        ("alpha", ("combo",), "混合模式（1=半透明 … 6=五成）"),
        ("remap", ("i", 0, 255), "换色表编号"),
        ("fillcolor", ("color",), "整图填充色：色表索引 或 R_G_B"),
        ("flipx", ("chk",), "水平翻转"),
        ("flipy", ("chk",), "垂直翻转"),
        ("fliprotate", ("chk",), "先翻转再旋转"),
        ("tintcolor", ("color",), "染色颜色：色表索引 或 R_G_B"),
        ("tintmode", ("combo",), "染色强度（要和 tintcolor 配套）"),
        ("channel", ("f3", 0.0, 1.0), "RGB 三通道乘数（0~1，1=不变）"),
        ("channelr", ("f", 0.0, 1.0), "红通道乘数"),
        ("channelg", ("f", 0.0, 1.0), "绿通道乘数"),
        ("channelb", ("f", 0.0, 1.0), "蓝通道乘数"),
        ("clip", ("i4", -99999, 99999), "裁剪窗口 x y w h（图内坐标）"),
        ("clipx", ("i", -99999, 99999), "裁剪窗口的 x"),
        ("clipy", ("i", -99999, 99999), "裁剪窗口的 y"),
        ("clipw", ("i", 0, 99999), "裁剪窗口的宽"),
        ("cliph", ("i", 0, 99999), "裁剪窗口的高"),
    )
    _DM_SPEC = {d[0]: d[1] for d in _DM_DEFS}
    # GUI 管得着的子命令（重写时其余子命令行原样保留）
    _DM_GUI_SUBS = tuple(d[0] for d in _DM_DEFS)
    # 值全是这些时就不再写这行（免得保存出一堆“等于没设”的行）
    _DM_SKIP_WHEN = {
        "scale": ("1", "1"), "scalex": ("1",), "scaley": ("1",),
        "shiftx": ("0",), "rotate": ("0",), "alpha": ("0",),
        "remap": ("0",), "fillcolor": ("0",), "tintcolor": ("0",),
        "tintmode": ("1",),
        "channel": ("1", "1", "1"), "channelr": ("1",), "channelg": ("1",),
        "channelb": ("1",),
        "clip": ("0", "0", "0", "0"), "clipx": ("0",), "clipy": ("0",),
        "clipw": ("0",), "cliph": ("0",),
    }
    # 子命令没出现在文件里时控件显示的默认值
    _DM_DEFVALS = {
        "scale": ("1", "1"), "scalex": ("1",), "scaley": ("1",),
        "shiftx": ("0",), "rotate": ("0",), "remap": ("0",),
        "channel": ("1", "1", "1"), "channelr": ("1",), "channelg": ("1",),
        "channelb": ("1",),
        "clip": ("0", "0", "0", "0"), "clipx": ("0",), "clipy": ("0",),
        "clipw": ("0",), "cliph": ("0",),
    }

    def _build_dm_box(self):
        gb = _styled_group("DrawMethod", "dm")
        v = QVBoxLayout(gb)
        v.setContentsMargins(10, 8, 10, 10)
        v.setSpacing(4)
        top = QHBoxLayout()
        top.setSpacing(10)
        self.ck_nodm = QCheckBox("nodrawmethod")
        self.ck_nodm.setToolTip("忽略 drawmethod")
        self.ck_nodm.stateChanged.connect(self._nodm_changed)
        top.addWidget(self.ck_nodm)
        # 写法切换：子命令（新，一行一项）/ 一整行 10 个整数（老）
        self.btn_dm_mode = QPushButton("写法：子命令")
        self.btn_dm_mode.setToolTip(
            "drawmethod 的两种写法（二者择一）：\n"
            "子命令 —— drawmethod scale 1.5 / drawmethod flipx 1 …"
            "一行一项（默认，推荐）\n"
            "传统模式 —— drawmethod 256 256 1 0 0 0 0 0 0 0（一整行老写法）\n"
            "检测到传统写法的帧会自动切成传统模式；\n"
            "手动切换时，本帧已有的另一种写法会被删除重写（会提示）")
        self.btn_dm_mode.clicked.connect(self._dm_mode_clicked)
        top.addWidget(self.btn_dm_mode)
        top.addStretch(1)
        # 文件里超出控件合法范围的值：显示时被夹取，保存时改写成夹取值
        self.lbl_dm_warn = QLabel("")
        self.lbl_dm_warn.setStyleSheet("color:#b04040;")
        self.lbl_dm_warn.setToolTip(
            "文件里的值超出了控件的合法范围：\n"
            "显示时按夹取后的值来，保存时这一行会被改写。")
        top.addWidget(self.lbl_dm_warn)
        v.addLayout(top)
        # 两种写法各一套控件，切换时只显示对应的一套：
        #   页 0 = 子命令（新写法，22 行：启用框 + 值控件）
        #   页 1 = 一串数（老写法，10 个整数对应的控件）
        self._dm_stack = QStackedWidget()
        self._dm_rows = {}          # 子命令 -> (启用框, [值控件...])
        self._dm_widgets = []       # nodrawmethod 时整体禁用
        page_new = QWidget()
        grid = QGridLayout(page_new)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(22)
        grid.setVerticalSpacing(3)
        n = len(self._DM_DEFS)
        rows = (n + 2) // 3              # 3 列排布
        for i, (sub, spec, tip) in enumerate(self._DM_DEFS):
            grid.addWidget(self._mk_dm_row(sub, spec, tip), i % rows, i // rows)
        self._dm_stack.addWidget(page_new)              # 0 = 子命令
        self._dm_stack.addWidget(self._build_dm_legacy_page())  # 1 = 传统模式
        # 只按当前页算高度：传统模式控件只有一行，组的高度随之变矮
        self._dm_stack.layout().setStackingMode(QStackedLayout.StackOne)
        v.addWidget(self._dm_stack)
        self.ck_nodm.toggled.connect(lambda _on: self._dm_sync_enable())
        return gb

    # 老写法 10 个整数的含义顺序（scale / shiftx 以 256=100%）
    _DM_LEGACY_ORDER = ("scale_x", "scale_y", "flipx", "flipy", "shiftx",
                        "alpha", "remap", "fillcolor", "rotate", "fliprotate")

    def _build_dm_legacy_page(self):
        """传统模式（一整行 10 个整数）的专用控件页：所有控件挤一行，
        整个组的高度也随之变矮。

        每个整数一个控件，控件上直接标含义，不再借用子命令那套；
        scale / shiftx 按“倍数”显示（1 = 100% = 文件里的 256）。
        """
        page = QWidget()
        h = QHBoxLayout(page)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(4)
        self._dm_leg = {}           # 字段名 -> 控件（scale 是两个）
        self._dm_leg_widgets = []   # nodrawmethod 时整体禁用

        def num(key, lo, hi, double=False, tip=""):
            e = NumEdit(lo, hi, 46, double=double)
            e.setToolTip(tip)
            e.editingFinished.connect(lambda: self._dm_changed(False))
            self._dm_leg[key] = e
            self._dm_leg_widgets.append(e)
            return e

        def chk(key, text, tip=""):
            c = QCheckBox(text)
            c.setToolTip(tip)
            c.stateChanged.connect(lambda _s: self._dm_changed(False))
            self._dm_leg[key] = c
            self._dm_leg_widgets.append(c)
            return c

        h.addWidget(_lbl("scale"))
        num("scale_x", -8.0, 8.0, double=True,
            tip="整体缩放 x（1=原大，负数=镜像翻转；文件里按 256=100%）")
        h.addWidget(self._dm_leg["scale_x"])
        h.addWidget(_lbl("x"))
        num("scale_y", -8.0, 8.0, double=True,
            tip="整体缩放 y（1=原大，负数=镜像翻转；文件里按 256=100%）")
        h.addWidget(self._dm_leg["scale_y"])
        h.addWidget(_lbl("y"))
        chk("flipx", "flipx", "水平翻转")
        h.addWidget(self._dm_leg["flipx"])
        chk("flipy", "flipy", "垂直翻转")
        h.addWidget(self._dm_leg["flipy"])
        h.addWidget(_lbl("shiftx"))
        num("shiftx", -8.0, 8.0, double=True,
            tip="倾斜（lean），1=顶部横移一个图宽（文件里按 256=100%）")
        h.addWidget(self._dm_leg["shiftx"])
        h.addWidget(_lbl("alpha"))
        cb = SafeComboBox()
        cb.addItems(self._dm_combo_items("alpha"))
        cb.setFixedWidth(88)
        cb.setToolTip("混合模式（1=半透明 … 6=五成）")
        cb.set_deferred(self._dm_changed)
        self._dm_leg["alpha"] = cb
        self._dm_leg_widgets.append(cb)
        h.addWidget(cb)
        h.addWidget(_lbl("remap"))
        num("remap", 0, 255, tip="换色表编号")
        h.addWidget(self._dm_leg["remap"])
        h.addWidget(_lbl("fillcolor"))
        num("fillcolor", 0, 255, tip="整图填充色（传统模式只支持色表索引）")
        h.addWidget(self._dm_leg["fillcolor"])
        h.addWidget(_lbl("rotate"))
        num("rotate", 0, 359, tip="旋转角度（度）")
        h.addWidget(self._dm_leg["rotate"])
        chk("fliprotate", "fliprotate", "先翻转再旋转")
        h.addWidget(self._dm_leg["fliprotate"])
        h.addStretch(1)
        return page

    def _mk_dm_row(self, sub, spec, tip):
        """一个 drawmethod 子命令的编辑行（启用框 + 值控件）。"""
        kind = spec[0]
        box = QWidget()
        h = QHBoxLayout(box)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(5)
        ck = QCheckBox(sub)
        ck.setToolTip(tip)
        ctrls = []
        if kind == "chk":
            # 勾选框本身就是取值：勾上 = drawmethod sub 1
            ck.setToolTip(tip + "（勾上 = drawmethod %s 1）" % sub)
            ck.stateChanged.connect(lambda _s: self._dm_changed(True))
            self._dm_rows[sub] = (ck, [])
            self._dm_widgets.append(ck)
            h.addWidget(ck)
            h.addStretch(1)
            return box
        h.addWidget(ck)
        if kind in ("f", "i"):
            e = NumEdit(spec[1], spec[2], 54, double=(kind == "f"))
            ctrls.append(e)
        elif kind in ("f2", "f3"):
            n = 2 if kind == "f2" else 3
            for k in range(n):
                e = NumEdit(spec[1], spec[2], 54, double=True)
                ctrls.append(e)
        elif kind == "i4":
            for _k in range(4):
                e = NumEdit(spec[1], spec[2], 54)
                ctrls.append(e)
        elif kind == "combo":
            cb = SafeComboBox()
            cb.addItems(self._dm_combo_items(sub))
            cb.setFixedWidth(96)
            cb.set_deferred(self._dm_changed)
            ctrls.append(cb)
        elif kind == "color":
            e = QLineEdit()
            e.setFixedWidth(88)
            e.setPlaceholderText("索引 / R_G_B")
            e.editingFinished.connect(lambda e=e: self._dm_color_check(e))
            e.editingFinished.connect(self._dm_changed)
            ctrls.append(e)
        if kind == "f2":
            for k, lab in ((0, "x"), (1, "y")):
                h.addWidget(ctrls[k])
                h.addWidget(_lbl(lab))
        elif kind == "f3":
            for k, lab in ((0, "R"), (1, "G"), (2, "B")):
                h.addWidget(ctrls[k])
                h.addWidget(_lbl(lab))
        elif kind == "i4":
            for k, lab in ((0, "x"), (1, "y"), (2, "w"), (3, "h")):
                h.addWidget(ctrls[k])
                h.addWidget(_lbl(lab))
        else:
            for e in ctrls:
                h.addWidget(e)
        ck.toggled.connect(lambda on, c=tuple(ctrls):
                           [w.setEnabled(on) for w in c])
        for w in ctrls:
            if isinstance(w, NumEdit):
                w.editingFinished.connect(lambda: self._dm_changed(False))
        ck.toggled.connect(lambda _on: self._dm_changed(True))
        self._dm_rows[sub] = (ck, ctrls)
        self._dm_widgets.append(ck)
        self._dm_widgets.extend(ctrls)
        h.addStretch(1)
        return box

    @staticmethod
    def _dm_combo_items(sub):
        if sub == "alpha":
            items = ["0 关"]
            for k in (1, 2, 3, 4, 5, 6):
                items.append("%d %s" % (k, bor_dm.ALPHA_MODES[k][0]))
            return items
        return ["%d %s" % (k, bor_dm.ALPHA_MODES[k][0])
                for k in (1, 2, 3, 4, 5, 6)]      # tintmode

    @staticmethod
    def _dm_color_ok(t):
        """fillcolor / tintcolor 的合法格式：色表索引（非负整数）
        或 R_G_B（三个 0~255）。"""
        t = (t or "").strip()
        if not t:
            return False
        if "_" in t:
            parts = t.split("_")
            if len(parts) != 3:
                return False
            return all(p.isdigit() and 0 <= int(p) <= 255 for p in parts)
        return t.isdigit()

    def _dm_color_check(self, e):
        t = e.text().strip()
        bad = bool(t) and not self._dm_color_ok(t)
        e.setStyleSheet("background:%s;" % WARN_BG if bad else "")
        e.setToolTip("合法写法：色表索引（如 15）或 R_G_B（如 255_128_0）"
                     if bad else "")

    def _dm_sync_enable(self):
        """按“子命令启用框 + nodrawmethod”刷新两套控件的可用状态。"""
        nodm = self.ck_nodm.isChecked()
        for ck, ctrls in self._dm_rows.values():
            for w in ctrls:
                w.setEnabled(ck.isChecked() and not nodm)
        for w in self._dm_leg_widgets:
            w.setEnabled(not nodm)

    # ---------------- 播放（按 delay 还原游戏速度） ----------------
    def start_play(self, mode):
        a = self.current_anim()
        if a is None or not a.frames():
            return
        self._play_mode = mode
        self._play_start = self.frame_idx      # 播完自动回到这里
        self._play_land_to = None             # 空中落地 → 跳到 landframe 的目标帧
        self._play_frame_elapsed = 0          # 当前帧已过的 10ms 刻
        self._play_track = MotionTrack(a, self._sim_gravity)
        self._play_show()

    def stop_play(self, restore=False):
        self._play_mode = None
        self._play_land_to = None
        self._play_track = None
        self._play_frame_elapsed = 0
        self.play_timer.stop()
        # 播放结束：位移 / 生成物一律从画布上撤掉
        self.canvas.set_motion(None)
        self.canvas.set_overlay([], [])
        if restore and self._play_start is not None:
            self.frame_idx = self._play_start
            self._play_start = None
            self._refresh_frame_ui()
        self._play_start = None
        self._refresh_frame_ui()      # 播放结束后恢复编辑区可用性
        self.timeline.update()

    def _loop_start(self):
        a = self.current_anim()
        if a:
            _, ln = a.find_cmd("loop")
            if ln and ln.args() and ln.args()[0] == "1" and len(ln.args()) >= 2:
                return _to_int(ln.args()[1])
        return 0

    def _play_show(self):
        """显示当前帧 + 刷新画布；随后按 10ms 刻推进（连续位移/高度）。"""
        if self._play_mode is None:
            return
        a = self.current_anim()
        frames = a.frames() if a else []
        if not frames:
            self.stop_play()
            return
        i = min(self.frame_idx, len(frames) - 1)
        self.frame_idx = i
        self._refresh_frame_ui()
        self._update_sim()          # 位移 / 跳跃高度 / 生成物
        self._play_frame_sound(frames[i])
        self.play_timer.start(10)   # 固定 10ms 一个“游戏刻”

    # ---- 帧音效（sound 命令） ----
    def _sound_path(self, rel):
        if not rel or rel.lower() == "none":
            return None
        rel = rel.replace("\\", "/")
        for root in self.root_dirs:
            p = os.path.join(root, rel.replace("/", os.sep))
            if os.path.exists(p):
                return p
            for e in (".wav", ".WAV", ".ogg", ".mp3"):
                if os.path.exists(p + e):
                    return p + e
        return None

    def _play_sound(self, path):
        """真正发声，音量统一压到 SOUND_VOLUME（原来的一半以下）。

        顺序：QSoundEffect(wav，可设音量) → QMediaPlayer(ogg/mp3/wav，
        可设音量) → QSound(wav) → winsound(wav)。后两条是 QtMultimedia
        整体不可用时的最后兜底，它们没有音量接口，所以排在最后。
        之前 QSound.play 是首位且满音量，用户反馈播放动画时音效太吵。
        """
        is_wav = path.lower().endswith(".wav")
        vol = get_volume()
        if QSoundEffect is not None and is_wav:
            try:
                if getattr(self, "_sfx", None) is None:
                    self._sfx = QSoundEffect(self)
                self._sfx.setSource(QUrl.fromLocalFile(path))
                self._sfx.setVolume(vol)
                self._sfx.play()
                return True
            except Exception:
                pass
        if QMediaPlayer is not None:
            try:
                if getattr(self, "_player", None) is None:
                    self._player = QMediaPlayer(self)
                self._player.setVolume(int(vol * 100))
                self._player.setMedia(QMediaContent(QUrl.fromLocalFile(path)))
                self._player.play()
                return True
            except Exception:
                pass
        if QSound is not None and is_wav:
            try:
                QSound.play(path)
                return True
            except Exception:
                pass
        if os.name == "nt" and is_wav:
            try:
                import winsound
                winsound.PlaySound(
                    path, winsound.SND_FILENAME | winsound.SND_ASYNC)
                return True
            except Exception:
                pass
        return False

    def _play_frame_sound(self, fr):
        if self._muted:
            return
        for _, c, args in fr["extras"]:
            if c == "sound" and args:
                path = self._sound_path(args[0])
                if path:
                    self._play_sound(path)
                return

    def _play_advance(self):
        """10ms 刻：连续更新位移/高度；delay 到了才换帧（含落地跳帧）。"""
        if self._play_mode is None:
            return
        a = self.current_anim()
        frames = a.frames() if a else []
        if not frames:
            self.stop_play()
            return
        self._play_frame_elapsed += 1
        self._update_sim()                       # 连续推进位移 / 高度
        i = min(self.frame_idx, len(frames) - 1)
        d = delay_of(frames[i])
        # 空中落地：本帧 delay 内就落地 → 提前跳到 landframe（不等剩余 delay）
        if self._play_land_to is None and self._play_track is not None:
            lt = self._play_track.land_tick_at(i)
            if lt is not None and self._play_frame_elapsed >= lt:
                if self._play_track.jump.get("land") is not None:
                    self._play_land_to = self._play_track.jump["land"][0]
        if self._play_land_to is not None:
            self.frame_idx = self._play_land_to
            self._play_land_to = None
            self._play_frame_elapsed = 0
            self._play_show()
            return
        if self._play_frame_elapsed >= d:
            self._play_frame_elapsed = 0
            nxt = self.frame_idx + 1
            if nxt >= len(frames):
                if self._play_mode == "loop":
                    nxt = self._loop_start()
                else:
                    self.stop_play(restore=True)  # 自然播完 → 光标回到起点
                    return
            self.frame_idx = nxt
            self._play_show()

    # ---------------- 攻击预览（暂时停用，代码保留） ----------------
    def open_attack_preview(self):
        """时间轴右下角按钮：开一个“关卡场景试打”窗口。

        功能暂时弃用：入口按钮已 disabled，这里再挡一道，避免别的调用
        路径把窗口弹出来。整个 AttackPreview 代码保留，不删除。
        """
        if not ATTACK_PREVIEW_ENABLED:
            QMessageBox.information(
                self, "攻击预览",
                "攻击预览窗口暂时停用（代码保留，未启用）。")
            return
        a = self.current_anim()
        if a is None:
            QMessageBox.information(self, "攻击预览", "先选一个动画。")
            return
        if not anim_has_attack(a):
            QMessageBox.information(
                self, "攻击预览", f"动画 {a.name} 里没有攻击框，没法试打。")
            return
        self.stop_play()
        try:
            from bor_view import AttackPreview
        except Exception as ex:
            QMessageBox.warning(self, "攻击预览", f"加载失败：{ex}")
            return
        if self._preview_win is not None:
            try:
                self._preview_win.close()
            except Exception:
                pass
            self._preview_win = None
        win = AttackPreview(self, a)
        self._preview_win = win
        win.destroyed.connect(lambda _=None: setattr(self, "_preview_win",
                                                     None))
        win.show()

    # ---------------- 摔技演示 ----------------
    def open_slam_preview(self):
        """时间轴那排的「S 摔技」：开一个摔技演示 / 编辑窗口。"""
        a = self.current_anim()
        if a is None:
            QMessageBox.information(self, "摔技演示", "先选一个动画。")
            return
        if not anim_is_slam(a):
            QMessageBox.information(
                self, "摔技演示",
                f"动画 {a.name} 里没有调用 slamstart / slamstart2 / "
                "slamstart3，不是摔技。")
            return
        self.stop_play()
        try:
            from bor_slam import SlamPreview
        except Exception as ex:
            QMessageBox.warning(self, "摔技演示", f"加载失败：{ex}")
            return
        if self._slam_win is not None:
            try:
                self._slam_win.close()
            except Exception:
                pass
            self._slam_win = None
        win = SlamPreview(self, a)
        self._slam_win = win
        win.destroyed.connect(
            lambda _=None: setattr(self, "_slam_win", None))
        win.show()

    # ---------------- 编辑模式（动画 / 文本 / 对照） ----------------
    def _on_mode_clicked(self, mid):
        """三个互斥按钮：0=动画编辑 1=文本编辑 2=对照模式。"""
        want = (self.MODE_ANIM, self.MODE_TEXT, self.MODE_CMP)[mid]
        if want == self._mode:
            return
        if not self._leave_mode(want):
            self._sync_mode_buttons()      # 放弃切换 → 按钮弹回
            return
        self._enter_mode(want)

    def _sync_mode_buttons(self):
        btn = {self.MODE_ANIM: self.btn_mode_anim,
               self.MODE_TEXT: self.btn_mode_text,
               self.MODE_CMP: self.btn_mode_cmp}.get(self._mode)
        if btn is not None:
            btn.setChecked(True)

    def _leave_mode(self, want):
        """离开当前模式前确认；返回 False 表示取消切换。"""
        if self._mode == self.MODE_TEXT and self._txt_modified():
            r = self._ask_three(
                "未保存修改", "文本编辑有未保存的修改。",
                "保存并切换", "放弃修改", "取消")
            if r == 2:
                return False
            if r == 0 and not self.save_text():
                return False
        return True

    def _enter_mode(self, mode):
        self.stop_play()
        self._mode = mode
        text_on = mode != self.MODE_ANIM
        anim_on = mode != self.MODE_TEXT
        self.anim_area.setVisible(anim_on)
        self.text_area.setVisible(text_on)
        # 分隔条：单栏时把另一栏压成 0 宽，双栏时用记住的比例
        if mode == self.MODE_CMP:
            self._load_text_into_editor()
            self.cmp_split.setSizes(list(self._cmp_sizes))
        else:
            total = max(1, self.cmp_split.width())
            self.cmp_split.setSizes(
                [0, total] if mode == self.MODE_TEXT else [total, 0])
        # 对照模式同样可以直接改文本，按钮行与文本模式完全一致
        self.txt_edit.setReadOnly(False)
        self.txt_bar.setVisible(mode != self.MODE_ANIM)
        self._sync_mode_buttons()
        if mode == self.MODE_TEXT:
            # 进文本模式前先把当前文档的文本倒进编辑器，并把基准一并重置：
            # 否则编辑器里可能还是上一次（甚至上一个实体）的文本，
            # 一动实体列表就会被当成“文本有未保存修改”。
            self._load_text_into_editor()
            self.lbl_txt_dirty.setText("")
            self._refresh_text_lists()
        elif mode == self.MODE_ANIM:
            self._refresh_all()
        else:
            self._refresh_all()

    def _cmp_split_moved(self, pos, index):
        """记住对照模式的分栏比例，下次进入时恢复。"""
        if self._mode == self.MODE_CMP:
            sizes = self.cmp_split.sizes()
            if len(sizes) == 2 and min(sizes) > 40:
                self._cmp_sizes = sizes
                self._save_pref("cmp_sizes", list(sizes))

    @property
    def _text_mode(self):
        """是否处于“文本编辑”模式（对照模式不算：它左侧仍是动画编辑）。"""
        return self._mode == self.MODE_TEXT

    @property
    def _cmp_mode(self):
        return self._mode == self.MODE_CMP

    def _load_text_into_editor(self):
        if self.doc is None:
            return
        self._txt_original = self.doc.to_text()
        self.txt_edit.blockSignals(True)
        self.txt_edit.setPlainText(self._txt_original)
        self.txt_edit.blockSignals(False)
        self.txt_edit.document().setModified(False)
        # setPlainText 会把光标带回开头，这里同步一下，免得误判成“换行了”
        self._txt_line = self.txt_edit.textCursor().blockNumber()

    # ---------------- 文本编辑：Ctrl+F 查找 / 批量替换 ----------------
    def _build_find_bar(self, tv):
        """编辑器顶部的查找 / 替换条：两行，默认隐藏，Ctrl+F 唤出。

        #140：匹配永远不区分大小写（去掉「区分大小写」开关）；上一个 /
        下一个 / 关闭换成纯图标按钮；查找框与替换框上下叠放、左边缘对齐。
        """
        self.find_bar = QWidget()
        outer = QVBoxLayout(self.find_bar)
        outer.setContentsMargins(2, 2, 2, 2)
        outer.setSpacing(3)

        # ---- 第一行：查找 ----
        r1 = QHBoxLayout()
        r1.setSpacing(4)
        lab_find = QLabel("查找")
        lab_find.setFixedWidth(46)
        r1.addWidget(lab_find)
        self.ed_find = QLineEdit()
        self.ed_find.setFixedWidth(220)
        self.ed_find.setPlaceholderText("要找的字符串")
        self.ed_find.textChanged.connect(self._find_refresh)
        self.ed_find.returnPressed.connect(self._find_next)
        r1.addWidget(self.ed_find)
        self.b_find_prev = _img_btn(
            "icons8-up.png", "上一个匹配（Shift+F3）", self._find_prev)
        self.b_find_next = _img_btn(
            "icons8-down.png", "下一个匹配（F3 / 回车）", self._find_next)
        r1.addWidget(self.b_find_prev)
        r1.addWidget(self.b_find_next)
        self.lbl_find_count = QLabel("0/0")
        self.lbl_find_count.setFixedWidth(58)
        self.lbl_find_count.setToolTip("第几个 / 共几个匹配")
        r1.addWidget(self.lbl_find_count)
        r1.addStretch(1)
        self.b_find_close = _img_btn(
            "icons8-close.png", "关闭查找条（Esc）", self._hide_find_bar)
        r1.addWidget(self.b_find_close)
        outer.addLayout(r1)

        # ---- 第二行：替换（与查找框左边缘严格对齐）----
        r2 = QHBoxLayout()
        r2.setSpacing(4)
        lab_repl = QLabel("替换为")
        lab_repl.setFixedWidth(46)
        r2.addWidget(lab_repl)
        self.ed_repl = QLineEdit()
        self.ed_repl.setFixedWidth(220)
        self.ed_repl.setPlaceholderText("新字符串（留空＝删除）")
        self.ed_repl.returnPressed.connect(self._find_replace_all)
        r2.addWidget(self.ed_repl)
        b_one = QPushButton("替换")
        b_all = QPushButton("全部替换")
        b_one.setToolTip("只替换当前选中的这一处")
        b_all.setToolTip("把全文里所有匹配一次性换掉（一次 Ctrl+Z 可撤回）")
        b_one.clicked.connect(self._find_replace_one)
        b_all.clicked.connect(self._find_replace_all)
        r2.addWidget(b_one)
        r2.addWidget(b_all)
        r2.addStretch(1)
        outer.addLayout(r2)

        self.find_bar.setVisible(False)
        tv.addWidget(self.find_bar)
        self._find_matches = []
        self._find_index = -1
        # 只有焦点落在文本编辑器上才响应 Ctrl+F（WidgetShortcut）
        sc = QShortcut(QKeySequence("Ctrl+F"), self.txt_edit)
        sc.setContext(Qt.WidgetShortcut)
        sc.activated.connect(self._show_find_bar)
        for key, fn in (("F3", self._find_next),
                        ("Shift+F3", self._find_prev)):
            s = QShortcut(QKeySequence(key), self.find_bar)
            s.setContext(Qt.WidgetWithChildrenShortcut)
            s.activated.connect(fn)
        s = QShortcut(QKeySequence(Qt.Key_Escape), self.find_bar)
        s.setContext(Qt.WidgetWithChildrenShortcut)
        s.activated.connect(self._hide_find_bar)

    def _show_find_bar(self):
        if self._mode == self.MODE_ANIM:
            return
        self.find_bar.setVisible(True)
        cur = self.txt_edit.textCursor()
        if cur.hasSelection():
            self.ed_find.setText(cur.selectedText())
        else:
            self.ed_find.selectAll()
        self.ed_find.setFocus()
        self._find_refresh()

    def _hide_find_bar(self):
        self.find_bar.setVisible(False)
        self.txt_edit.set_find_marks([])
        self.txt_edit.setFocus()

    def _find_refresh(self, *_a):
        """重新扫一遍全文，把所有匹配高亮，并把当前项挪到光标之后的第一处。"""
        s = self.ed_find.text()
        self._find_matches = []
        self._find_index = -1
        if not s:
            self.txt_edit.set_find_marks([])
            self.lbl_find_count.setText("0/0")
            return
        doc = self.txt_edit.document()
        # #140 匹配永远不区分大小写
        flags = QTextDocument.FindFlags(0)
        cur = QTextCursor(doc)
        out = []
        while len(out) < 2000:               # 上限保护，别把超大文件拖死
            cur = doc.find(s, cur, flags)
            if cur.isNull():
                break
            b = doc.findBlock(cur.selectionStart())
            if not b.isValid():
                break
            out.append((b.blockNumber(),
                        cur.selectionStart() - b.position(),
                        cur.selectionEnd() - cur.selectionStart()))
        self._find_matches = out
        self.txt_edit.set_find_marks(
            [(blk, st, ln, "#ffb02e") for blk, st, ln in out[:600]])
        if not out:
            self.lbl_find_count.setText("0/0")
            return
        # 默认落在光标所在位置之后的第一处，而不是每次都跳回文件开头
        cp = self.txt_edit.textCursor().position()
        idx = 0
        for k, (blk, st, _ln) in enumerate(out):
            b = doc.findBlockByNumber(blk)
            if b.position() + st >= cp:
                idx = k
                break
        self._find_goto(idx)

    def _find_goto(self, i):
        if not self._find_matches:
            return
        i %= len(self._find_matches)
        self._find_index = i
        blk, st, ln = self._find_matches[i]
        doc = self.txt_edit.document()
        b = doc.findBlockByNumber(blk)
        if not b.isValid():
            return
        c = QTextCursor(b)
        c.setPosition(b.position() + st)
        c.setPosition(b.position() + st + ln, QTextCursor.KeepAnchor)
        self.txt_edit.setTextCursor(c)
        self.txt_edit.ensureCursorVisible()
        self.lbl_find_count.setText(f"{i + 1}/{len(self._find_matches)}")

    def _find_next(self):
        if not self._find_matches:
            self._find_refresh()
            return
        self._find_goto(self._find_index + 1 if self._find_index >= 0 else 0)

    def _find_prev(self):
        if not self._find_matches:
            self._find_refresh()
            return
        self._find_goto(self._find_index - 1 if self._find_index >= 0 else 0)

    def _find_replace_one(self):
        if self._find_index < 0 or self._find_index >= len(self._find_matches):
            return
        blk, st, ln = self._find_matches[self._find_index]
        doc = self.txt_edit.document()
        b = doc.findBlockByNumber(blk)
        if not b.isValid():
            return
        c = QTextCursor(b)
        c.setPosition(b.position() + st)
        c.setPosition(b.position() + st + ln, QTextCursor.KeepAnchor)
        c.insertText(self.ed_repl.text())
        self._find_refresh()

    def _find_replace_all(self):
        s = self.ed_find.text()
        if not s or not self._find_matches:
            return
        r = self.ed_repl.text()
        doc = self.txt_edit.document()
        # 从后往前替换：前面的位置不会因前面插入/删除而串位
        cur = QTextCursor(doc)
        cur.beginEditBlock()             # 整批算一次撤销
        for blk, st, ln in reversed(self._find_matches):
            b = doc.findBlockByNumber(blk)
            if not b.isValid():
                continue
            c = QTextCursor(b)
            c.setPosition(b.position() + st)
            c.setPosition(b.position() + st + ln, QTextCursor.KeepAnchor)
            c.insertText(r)
        cur.endEditBlock()
        n = len(self._find_matches)
        self._find_refresh()
        self._status_tip(f"已替换 {n} 处")

    # ---------------- 文本编辑：重载（防 write-after-write） ----------------
    def reload_text(self):
        """从磁盘重读 TXT：第三方编辑软件改完文件后及时同步。

        编辑器里那份文本若还是旧的，直接「保存」就会把外部改动整个盖掉
        （write-after-write）。这里以**磁盘原文**为准重建文档和编辑器，
        并把「已存盘基准」一并立起来，之后的保存就不会再写旧内容。
        """
        if self.doc is None:
            return
        if self._txt_modified():
            r = QMessageBox.question(
                self, "重载确认",
                "编辑器里有未保存的修改，重载会丢弃它们并从磁盘重新读取。\n"
                "是否继续？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if r != QMessageBox.Yes:
                return
        try:
            with open(self.doc.path, "r", encoding="utf-8",
                      errors="replace") as fp:
                txt = fp.read()
        except Exception as ex:
            QMessageBox.warning(self, "重载失败", str(ex))
            return
        self.doc.load_text(txt, self.doc.path)
        self.anim_idx = min(self.anim_idx or 0,
                            max(0, len(self.doc.anims) - 1))
        self.frame_idx = 0
        self._txt_original = txt
        self.txt_edit.blockSignals(True)
        self.txt_edit.setPlainText(txt)
        self.txt_edit.blockSignals(False)
        self.txt_edit.document().setModified(False)
        self._txt_line = self.txt_edit.textCursor().blockNumber()
        self.dirty = False
        self.lbl_txt_dirty.setText("")
        self.lbl_dirty.setText("")
        self.timeline.clear_cache()
        # 磁盘文件已变化：浅 + 深一起重做，并整份替换旧深度快照。
        self.recheck_current_entity()
        self._undo_reset()
        self._status_tip("已从磁盘重载 TXT。")

    # ---------------- 播放锁：播放中禁止任何修改 ----------------
    @property
    def _editing_locked(self):
        """时间轴正在播放动画：此时不接受任何编辑。"""
        return self._play_mode is not None

    def _guard_edit(self, silent=False):
        """播放中拦截修改。返回 False 表示本次编辑应放弃。"""
        if not self._editing_locked:
            return True
        if not silent:
            QMessageBox.information(
                self, "播放中", "请先停止播放（空格）再改。")
        return False

    # ---------------- 对照模式：左侧编辑 → 右侧文本跳转 + 着色闪烁 ----------------
    @staticmethod
    def _diff_marks(old, new):
        """两份文本的差异行：增=绿 / 删=红 / 改=黄。"""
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

    def _sync_compare(self):
        """对照模式：把最新文本刷到右侧，并闪烁标注改动行（不抢焦点）。"""
        if not self._cmp_mode or self.doc is None:
            return
        old = self.txt_edit.toPlainText()
        new = self.doc.to_text()
        if old == new:
            return
        marks = self._diff_marks(old, new)
        self.txt_edit.blockSignals(True)
        self.txt_edit.setPlainText(new)
        self.txt_edit.blockSignals(False)
        self.txt_edit.document().setModified(False)
        self._txt_line = self.txt_edit.textCursor().blockNumber()
        # 程序替它换了文本，就得同时把“已存盘基准”挪过来。
        # 不挪的话 _txt_modified() 会一直为真，于是什么都没改也弹“未保存”。
        self._txt_original = new
        if marks:
            self.txt_edit.flash_lines(marks, focus=False)

    # ---------------- 右侧文本 → 文档（txt 才是最终依据） ----------------
    @staticmethod
    def _multi_line_selection(cur):
        """选区是否跨了多行（跨行时不移动动画编辑区）。"""
        if not cur.hasSelection():
            return False
        d = cur.document()
        return (d.findBlock(cur.selectionStart()).blockNumber()
                != d.findBlock(cur.selectionEnd()).blockNumber())

    def _on_txt_cursor(self):
        """光标换到别的行 → 上一行改完了：定位 + 把文本同步回文档。"""
        if self.doc is None or self._mode == self.MODE_ANIM:
            return
        cur = self.txt_edit.textCursor()
        line = cur.blockNumber()
        if line == self._txt_line:
            return
        self._txt_line = line
        if self._cmp_mode and not self._multi_line_selection(cur):
            self._goto_line_location(line)
        self._sync_text_to_doc()

    def _line_location(self, line_no):
        """文本第 line_no 行（0 起）属于哪个动画的第几帧。

        帧的归属：数光标之前出现过几个 frame 行。
        frame 行前面的空行与设置行跟着它**后面**那一帧（它们本来就是给那一帧用的），
        只有光标正落在某个 frame 行上时才算这一帧自己。
        返回 (动画下标, 帧下标)；落在 Header 区则动画下标为 None。
        """
        anim_i = -1
        n_frame = 0
        for i, raw in enumerate(self.txt_edit.toPlainText().splitlines()):
            if i > line_no:
                break
            t = raw.split()
            if not t:
                continue
            c = t[0].lower()
            if c == "anim":
                anim_i += 1
                n_frame = 0
                continue
            if i == line_no:
                break                   # 光标所在行本身不计数
            if c == "frame":
                n_frame += 1
        if anim_i < 0:
            return None, 0
        return anim_i, n_frame

    def _goto_line_location(self, line_no):
        """对照模式：把动画编辑区跳到光标所在的动画 / 帧。"""
        ai, fi = self._line_location(line_no)
        if ai is None or ai >= len(self.doc.anims):
            return False                # Header 区：不动动画编辑区
        a = self.doc.anims[ai]
        fi = min(fi, max(0, len(a.frames()) - 1))
        if ai == self.anim_idx and fi == self.frame_idx:
            return False
        self.anim_idx = ai
        self.frame_idx = fi
        if 0 <= ai < self.anim_list.count():
            self.anim_list.blockSignals(True)
            self.anim_list.setCurrentRow(ai)
            self.anim_list.blockSignals(False)
        self.canvas.clear_pending()
        self._refresh_frame_ui()
        return True

    def _flash_row(self, view, row, color="#ffe680"):
        """给列表 / 树的第 row 行闪一下底色（结构变动时提示）。

        QTreeWidget 用 topLevelItem(row) 且底色要带列号，QListWidget 用 item(row)，
        两者签名不同，这里分一下。
        """
        tree = hasattr(view, "topLevelItem")
        it = view.topLevelItem(row) if tree else view.item(row)
        if it is None:
            return
        old = it.background(0) if tree else it.background()
        col = QColor(color)

        def back():
            try:
                it2 = view.topLevelItem(row) if tree else view.item(row)
                if it2 is None:
                    return
                if tree:
                    it2.setBackground(0, old)
                else:
                    it2.setBackground(old)
            except RuntimeError:
                pass
        if tree:
            it.setBackground(0, col)
        else:
            it.setBackground(col)
        QTimer.singleShot(700, back)

    def _flash_widget(self, w, color="#ffe680"):
        """给整个控件闪一下底色（时间轴没有“某一格”的概念，整条闪）。"""
        old = w.styleSheet()
        w.setStyleSheet((old + "\n" if old else "") + f"* {{background:{color};}}")

        def back():
            try:
                w.setStyleSheet(old)
            except RuntimeError:
                pass
        QTimer.singleShot(700, back)

    def _sync_text_to_doc(self, touch=True):
        """把编辑器里的文本倒回文档：txt 才是最终依据，界面只是辅助。

        anim / frame / Header 字段有增删时，时间轴、动画列表、Header 列表
        一并重建，并给变动处闪一下。
        touch=False：撤销/重做后的同步，不产生新的撤销记录。
        """
        if self.doc is None:
            return False
        txt = self.txt_edit.toPlainText()
        if txt == self.doc.to_text():
            return False
        a = self.current_anim()
        old_name = a.name if a else None
        old_nf = len(a.frames()) if a else 0
        old_na = len(self.doc.anims)
        # 连“值”一起比：只比字段名字的话，改了个值列表就不会刷新，
        # 于是左列表里还显示着旧值（第 9 条反馈的那个现象）。
        old_hdr = [(c.lower(), tuple(v))
                   for _i, c, v in self.doc.header_entries()]
        self.doc.load_text(txt, self.doc.path)
        self.anim_idx = self._anim_index_by_name(old_name)
        new_a = self.current_anim()
        new_nf = len(new_a.frames()) if new_a else 0
        new_hdr = [(c.lower(), tuple(v))
                   for _i, c, v in self.doc.header_entries()]
        ch_frame = new_nf != old_nf
        ch_anim = len(self.doc.anims) != old_na
        ch_hdr = new_hdr != old_hdr
        self.frame_idx = min(self.frame_idx, max(0, new_nf - 1))
        self.timeline.clear_cache()
        if ch_anim or ch_hdr:
            self._refresh_all()          # 动画列表 / Header 列表重建
        else:
            self._refresh_frame_ui()
        self._undo_touch() if touch else None   # 文本改动同样要能 Ctrl+Z 撤回
        self.lbl_dirty.setText("● 未保存" if self.dirty else "")
        # ---- 结构变了：对应列表闪一下 ----
        if ch_anim and self.anim_idx is not None:
            self._flash_row(self.anim_list, self.anim_idx)
        if ch_hdr:
            for i, h in enumerate(new_hdr):
                if i >= len(old_hdr) or old_hdr[i] != h:
                    self._flash_row(self.header_tree, i)
                    break
        if ch_frame:
            self._flash_widget(self.timeline)
        return True

    def _flash_anim_line(self, name):
        """对照模式：把右侧文本跳到某个 anim 所在行。"""
        if not self._cmp_mode or not name:
            return
        anims, _ = self._text_scan()
        for nm, line, _m in anims:
            if nm == name:
                self.txt_edit.flash_line(line, focus=False)
                return

    # ---------------- 撤销 / 重做 ----------------
    SEAL_MS = 400          # 连续修改停手多久算“一次”可回溯操作

    def _undo_state(self, label="", kind=MOD):
        a = self.current_anim()
        return State(self.doc.path if self.doc else "",
                     self.doc.to_text() if self.doc else "",
                     a.name if a else "", self.frame_idx, label, kind)

    def _undo_rebase(self):
        """切换实体 / 动画后：撤销栈保留，只把基准挪到新文本。

        切换本身不产生撤销记录，但栈里旧实体的记录仍在——
        回溯到别的实体时会自动切回去（见 _apply_state）。
        """
        if self.doc is None:
            self._undo_base = None
        else:
            self._undo.set_current(self._undo_state())
            self._undo_base = self._undo.current
        self._undo_pre = None
        self._seal_timer.stop()

    def _undo_reset(self):
        """重载 / 文本另存：文本换了一份，撤销栈整体作废。"""
        self._undo.clear(None)
        self._undo_rebase()

    def _undo_touch(self):
        """编辑刚发生：记下前态，并预约停手后封口。

        控件层（下拉框 / 数字滚轮）已经做了“鼠标移开才算一次”的延迟提交，
        这里的定时器再兜一层底：连续输入不会产生几十条撤销记录。
        """
        if self.doc is None:
            return
        if self._undo_pre is None:
            if self._undo_base is None:
                self._undo_base = self._undo_state()
            self._undo_pre = self._undo_base
        self._seal_timer.start(self.SEAL_MS)

    def _undo_seal(self):
        """把这一段修改封成一条撤销记录（内容没变则不记）。"""
        pre = self._undo_pre
        self._undo_pre = None
        if pre is None or self.doc is None:
            return
        self._undo.begin(pre)
        self._undo.commit(self._undo_state())
        self._undo_base = self._undo.current

    def _undo_available(self):
        return (not self._editing_locked and self.doc is not None)

    def undo_edit(self):
        if not self._undo_available():
            return
        # 文本/对照模式：先把刚敲下、还没同步的文本并进文档，再撤销
        if self._mode != self.MODE_ANIM and self._txt_modified():
            self._sync_text_to_doc()
        self._undo_seal()
        st = self._undo.undo()
        if st is None:
            return
        self._undo_pre = None
        self._undo_base = st
        self._apply_state(st)

    def redo_edit(self):
        if not self._undo_available():
            return
        self._undo_seal()
        st = self._undo.redo()
        if st is None:
            return
        self._undo_pre = None
        self._undo_base = st
        self._apply_state(st)

    def undo_text(self):
        """焦点在文本编辑框时的撤销：走同一个文档撤销栈（不再用
        QTextEdit 自带的另一套栈）。"""
        self.undo_edit()

    def redo_text(self):
        """焦点在文本编辑框时的重做（同 undo_text）。"""
        self.redo_edit()

    def _anim_index_by_name(self, name):
        """回溯时定位动画：找不到就退回第一个。"""
        if self.doc is None or not self.doc.anims:
            return None
        if not name:
            if self.anim_idx is not None and self.anim_idx < len(self.doc.anims):
                return self.anim_idx
            return 0
        for i, a in enumerate(self.doc.anims):
            if a.name == name:
                return i
        return 0

    def _row_of_path(self, path):
        for r, i in enumerate(self._ent_order):
            if 0 <= i < len(self.entities) and self.entities[i][1] == path:
                return r
        return None

    def _apply_state(self, st):
        """把撤销栈里的状态装回界面（必要时自动切换实体 / 动画）。"""
        if st is None or not st.path:
            return
        if self.doc is None or self.doc.path != st.path:
            row = self._row_of_path(st.path)
            if row is None:
                QMessageBox.information(self, "撤回", "目标实体已不在列表。")
                return
            idx = self._ent_order[row]
            name, path, issues = self.entities[idx]
            try:
                self.doc = EntityDoc(path)          # 先切实体，再倒回文本
            except Exception as ex:
                QMessageBox.warning(self, "解析失败", str(ex))
                return
            self._ent_name = name
            self._cur_issues = issues
            self._loaded_path = path        # #150：撤销切实体也要更新回滚基准
            self.stop_play()
            self.timeline.clear_cache()
            self.ent_list.blockSignals(True)
            self.ent_list.setCurrentRow(row)
            self.ent_list.blockSignals(False)
        self.doc.load_text(st.text, st.path)
        self.anim_idx = self._anim_index_by_name(st.anim)
        a = self.current_anim()
        n = len(a.frames()) if a else 0
        self.frame_idx = min(max(0, st.frame), max(0, n - 1))
        # 脏标记不在这里置位：dirty 是属性，会拿当前文本和存盘快照逐字符比
        self.canvas.clear_pending()
        self.timeline.clear_cache()
        self._refresh_all()
        # 撤回 / 重做改的是文档，右侧文本必须跟着走：
        # 少了这一步就会出现“框已经没了，文本里还写着 attack”的不同步假象。
        self._sync_compare()
        if self._text_mode:
            self._load_text_into_editor()

    def _txt_modified(self):
        # 用 QTextDocument 自带脏标记（O(1)），不再每个按键 toPlainText() 全文比对
        return self.txt_edit.document().isModified()

    def close_text(self):
        if not self._text_mode:
            return
        if self._txt_modified():
            r = QMessageBox.question(
                self, "未保存修改", "文本编辑有未保存的修改，确定放弃？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if r != QMessageBox.Yes:
                return
        self._exit_text_mode()

    def save_text(self):
        if self.doc is None:
            return False
        try:
            with open(self.doc.path, "w", encoding="utf-8") as fp:
                fp.write(self.txt_edit.toPlainText())
        except Exception as ex:
            QMessageBox.warning(self, "保存失败", str(ex))
            return False
        self._txt_original = self.txt_edit.toPlainText()
        self.txt_edit.document().setModified(False)
        self.lbl_txt_dirty.setText("")
        try:
            self.doc.load(self.doc.path)     # 先按存盘后的文件重建文档
        except Exception as ex:
            QMessageBox.warning(self, "重读失败", str(ex))
        self.dirty = False                   # 再以这份文本立为新基准
        self.timeline.clear_cache()
        self._update_scan_cache_current()   # 先同步 sub / 动画标记等元数据
        # 保存使文件指纹变化：不能只做浅检错让旧深度结果失效后消失，
        # 必须立刻浅 + 深重跑；修好的项删除，未修的项保留。
        self.recheck_current_entity()
        self._undo_reset()         # 文本另存了一份，撤销栈作废
        return True

    def save_close_text(self):
        if self.save_text():
            self._exit_text_mode()

    def optimize_text(self):
        """一键优化：规整格式；有改动就走普通「未保存」状态（#149）。"""
        if self.doc is None:
            return
        txt = self.txt_edit.toPlainText()
        new = format_bor_text(txt)
        if new == txt:
            QMessageBox.information(self, "一键优化", "文本已经是规整格式。")
            return
        cur = self.txt_edit.textCursor()
        line = cur.blockNumber()
        col = cur.positionInBlock()
        self._txt_line = line       # setPlainText 会重置光标，先同步行号避免误触发
        self.txt_edit.setPlainText(new)
        # 按**行号**恢复光标：setTextCursor 是按字符偏移恢复的，文本变长/变短
        # 后会错位甚至跳到文档末尾；这里固定回到原来的行，列位置做 clamp。
        nc = self.txt_edit.textCursor()
        nc.movePosition(QTextCursor.Start)
        if line > 0:
            nc.movePosition(QTextCursor.Down, QTextCursor.MoveAnchor, line)
        blk = nc.block()
        nc.movePosition(QTextCursor.Right, QTextCursor.MoveAnchor,
                        min(col, max(0, blk.length() - 1)))
        self.txt_edit.setTextCursor(nc)
        if self._cmp_mode:
            self._sync_text_to_doc()    # 对照模式下改动直接落回文档
        # #149：不再设「未保存（已优化）」特殊标签、也不再弹说明窗。
        # setPlainText 触发的 textChanged 本来就会按普通 dirty 链路刷新
        # 标记；这里显式补一次，保证文本/对照模式都落到普通未保存状态。
        self._on_txt_changed()

    def save_hotkey(self):
        """Ctrl+S：直接保存当前角色 TXT，不再弹确认框。"""
        if self.doc is None:
            return
        if self._cmp_mode:
            self._sync_text_to_doc()     # 刚敲完还没换行的字也要算进去
        if self._text_mode:
            # 两个都干净才跳过：文本没动过、但动画面板改过文档时也要能存
            # （右侧文本此时与文档一致，存它就是存文档）。
            if not self._txt_modified() and not self.dirty:
                return                      # 无改动：不弹任何提示
            self.save_text()
            return
        if not self.dirty:
            return                          # 无改动：不弹任何提示
        self.save_entity()

    def _exit_text_mode(self):
        """退出文本编辑模式（内部用）：回到动画编辑。"""
        if self._mode != self.MODE_TEXT:
            return
        self._enter_mode(self.MODE_ANIM)

    # ---------------- 导入 / 扫描缓存 ----------------
    @staticmethod
    def _doc_loads(doc):
        """实体 header 里所有 load 的名字（load 可以写多行）。"""
        out = []
        for ln in getattr(doc, "pre_lines", []) or []:
            if ln.cmd() != "load":
                continue
            a = ln.args()
            if a and a[0] and a[0] not in out:
                out.append(a[0])
        return out

    def _doc_anim_marks(self, doc):
        """实体各动画的列表标记：A 攻击框 / f 脚本 / S 摔技。"""
        out = []
        for a in getattr(doc, "anims", []) or []:
            frames = a.frames()
            marks = ""
            if any(fr["attack"] and self._has_atk_box(fr["attack"][1])
                   for fr in frames):
                marks += "A"
            if any(fr.get("script") or fr.get("atcmd") for fr in frames):
                marks += "f"
            if anim_is_slam(a):
                marks += "S"
            out.append([a.name, marks])
        return out

    def _resolve_model_path(self, rel):
        for root in self.root_dirs:
            p = os.path.join(root, rel.replace("/", os.sep))
            if os.path.exists(p):
                return os.path.abspath(p)
        return None

    def _scan_signature(self):
        """data 目录当前状态的指纹：models.txt + 每个实体 txt 的mtime/size。"""
        if self.models is None:
            return None
        try:
            st = os.stat(self.models.path)
            msig = [st.st_mtime_ns, st.st_size]
        except OSError:
            return None
        ents = []
        for kind, name, rel in self.models.entities:
            p = self._resolve_model_path(rel)
            rec = [kind, name, rel, p]
            if p:
                try:
                    st = os.stat(p)
                    rec += [st.st_mtime_ns, st.st_size]
                except OSError:
                    rec += [None, None]
            else:
                rec += [None, None]
            ents.append(rec)
        return {"models": msig, "entities": ents}

    def _cache_keep(self):
        try:
            return max(1, int(self._settings.get("scan_cache_keep",
                                                 SCAN_CACHE_KEEP)))
        except Exception:
            return SCAN_CACHE_KEEP

    def _prune_scan_cache(self):
        """只留最近打开/写入的 N 个 data 目录缓存。"""
        try:
            files = [os.path.join(SCAN_CACHE_DIR, f)
                     for f in os.listdir(SCAN_CACHE_DIR)
                     if f.endswith(".json")]
            files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
            for p in files[self._cache_keep():]:
                try:
                    os.remove(p)
                except OSError:
                    pass
        except OSError:
            pass

    def _read_scan_cache(self, sig):
        """同目录且指纹一致才用缓存；命中也算“最近使用”。"""
        if not self.data_dir or sig is None:
            return None
        path = _scan_cache_path(self.data_dir)
        try:
            with open(path, "rb") as fp:
                raw = fp.read()
            # v2 起缓存是 gzip 压缩的；老版本是明文 json，做个兼容
            try:
                d = json.loads(gzip.decompress(raw).decode("utf-8"))
            except Exception:
                d = json.loads(raw.decode("utf-8"))
            if d.get("version") != SCAN_CACHE_VERSION \
                    or _norm_path(d.get("data_dir")) != _norm_path(self.data_dir) \
                    or d.get("signature") != sig:
                return None
            os.utime(path, None)       # 触碰一下，最近 N 个按它排
            self._prune_scan_cache()
            return d
        except Exception:
            return None

    def _write_scan_cache(self):
        """把当前实体列表、检错结果、sub 关系、动画 A/f/S 标记落盘。

        v2 压缩：不再存绝对路径（rel + data_dir 反算）、报错消息进
        共享消息池按序号引用、整包 gzip 压缩。
        """
        if not self.data_dir or self.models is None:
            return
        sig = self._scan_signature()
        if sig is None:
            return
        entries = []
        msg_table = []
        msg_idx = {}
        for i, (name, path, issues) in enumerate(self.entities):
            # #171：对齐后 entities 与 models.entities 不再保证下标一一对应
            # （失效条目会被剔除），rel 直接按路径反算，别再按下标取。
            rel = (self._ent_rel(path) or "") if path else ""
            meta = self._scan_meta.get(_norm_path(path), {}) if path else {}
            rows = []
            for s, m, k in (issues or []):
                key = str(m)
                j = msg_idx.get(key)
                if j is None:
                    j = len(msg_table)
                    msg_idx[key] = j
                    msg_table.append(key)
                rows.append([s, j, list(k) if isinstance(k, tuple) else k])
            entries.append({
                "name": name, "rel": rel,
                "type": self._ent_type.get(i, ""),
                "issues": rows,
                "loads": list(meta.get("loads", [])),
                "marks": list(meta.get("marks", [])),
            })
        d = {
            "version": SCAN_CACHE_VERSION,
            "data_dir": self.data_dir,
            "saved_at": time.time(),
            "signature": sig,
            "quick": bool(getattr(self, "_quick_import", False)),
            # #163：深度检错结果也进了 entities[i].issues，落盘时记一笔，
            # 下次从缓存恢复才能把它重新挂回问题清单。
            "deep": bool(getattr(self, "_deep_done", False)),
            "entities": entries,
            "sub_loaders": {k: list(v) for k, v in self._sub_loaders.items()},
            "msg_table": msg_table,
        }
        try:
            os.makedirs(SCAN_CACHE_DIR, exist_ok=True)
            path = _scan_cache_path(self.data_dir)
            tmp = path + ".tmp"
            with open(tmp, "wb") as fp:
                fp.write(gzip.compress(
                    json.dumps(d, ensure_ascii=False,
                               separators=(",", ":")).encode("utf-8"), 6))
            os.replace(tmp, path)
            self._prune_scan_cache()
        except Exception:
            pass                         # 缓存只是加速，失败不影响主功能

    def _scan_from_cache(self, cache, total):
        """指纹一致：直接从 JSON 恢复实体列表，不逐个读实体 / 检错。"""
        # 缓存是「快速导入」产生的，标记要一起恢复：深度检错得补做浅检错
        self._quick_import = bool(cache.get("quick"))
        self._deep_done = bool(cache.get("deep"))   # #163
        self._sub_loaders = {
            str(k).lower(): [str(x) for x in v]
            for k, v in (cache.get("sub_loaders") or {}).items()}
        self._sub_names = set(self._sub_loaders)
        msg_table = cache.get("msg_table") or []
        for i, e in enumerate(cache.get("entities") or []):
            name = e.get("name") or ""
            # v2：不再存绝对路径，按 rel + root_dirs 反算
            path = e.get("path")
            if not path:
                rel = e.get("rel") or ""
                p = self._resolve_model_path(rel)
                path = p if p else os.path.join(self.data_dir, rel)
            rows = e.get("issues") or []
            issues = [(s, (msg_table[m] if isinstance(m, int)
                           and 0 <= m < len(msg_table) else str(m)),
                       tuple(k) if isinstance(k, list) else k)
                      for s, m, k in rows]
            self.entities.append((name, path, issues))
            if path and self._deep_done:
                # #163：缓存里存的是上次深度检错的结果，恢复成快照，
                # 否则问题清单只会显示实时浅检错、深度错误又「看不见」。
                self._deep_issues[_norm_path(path)] = (_file_fp(path), issues)
            self._ent_type[i] = e.get("type") or ""
            self._ent_order.append(i)
            if path:
                self._scan_meta[_norm_path(path)] = {
                    "loads": list(e.get("loads") or []),
                    "marks": [list(x) for x in (e.get("marks") or [])],
                }
            self.ent_list.addItem(self._ent_item(i))
            self.progress.setValue(i + 1)
        self.lbl_scan.setText(
            f"共 {len(self.entities)} 个实体（读取扫描缓存，已跳过检错）")
        self.progress.setValue(max(1, total))
        QApplication.processEvents()

    def _remove_loader(self, loader):
        """某个实体重存前，先摘掉它旧 load 行留下的 sub 关系。"""
        low = str(loader or "").lower()
        if not low:
            return
        for sub in list(self._sub_loaders):
            vals = [x for x in self._sub_loaders[sub]
                    if str(x).lower() != low]
            if vals:
                self._sub_loaders[sub] = vals
            else:
                del self._sub_loaders[sub]
        self._sub_names = set(self._sub_loaders)

    def _update_scan_cache_current(self):
        """当前实体保存后：刷新它在缓存里的检错 / sub / A/f/S 信息。"""
        doc = self.doc
        if doc is None or not self.data_dir or not doc.path:
            return
        name = doc.header_get("name")
        loader = name[0] if name and name[0] else self._ent_name
        old = self._ent_name
        for x in {str(old or ""), str(loader or "")}:
            self._remove_loader(x)
        self._note_subs(doc)
        self._scan_meta[_norm_path(doc.path)] = {
            "loads": self._doc_loads(doc),
            "marks": self._doc_anim_marks(doc),
        }
        # type 也可能被改：列表过滤与缓存一起跟上
        t = doc.header_get("type")
        typ = t[0].lower() if t and t[0] else ""
        for i, (_n, p, _issues) in enumerate(self.entities):
            if p == doc.path:
                self._ent_type[i] = typ
                break
        self._write_scan_cache()

    # ---------------- 导入 / 扫描 ----------------
    def _on_abort_import(self):
        """中止载入：只在正在扫描实体时生效；弹窗确认后设中止标记。"""
        if not getattr(self, "_importing", False):
            return                     # 没在载入：无效果，也不弹窗
        r = QMessageBox.question(
            self, "中止载入",
            "确定要中止载入实体吗？\n\n"
            "已载入的实体会保留，后续实体不再继续载入；\n"
            "本次不会写入扫描缓存。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if r == QMessageBox.Yes:
            self._abort_scan = True

    # ---------------- 导入 data 目录 / .pak ----------------
    def _borpak_exe(self):
        """paxplode 的 borpak.exe（源码运行取 paxplode 目录，封装后取 exe 旁）。"""
        from bor_view import res_path
        p = res_path("paxplode", "borpak.exe")
        if p and os.path.exists(p):
            return p
        local = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "paxplode", "borpak.exe")
        return local if os.path.exists(local) else None

    def _import_data_or_pak(self):
        """「导入data/pak」入口：先问导入目录还是 .pak。"""
        box = QMessageBox(self)
        box.setWindowTitle("导入 data/pak")
        box.setText("选择要导入的东西：")
        b_dir = box.addButton("data 文件夹", QMessageBox.AcceptRole)
        b_pak = box.addButton(".pak 文件（自动解包）", QMessageBox.AcceptRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.exec_()
        if box.clickedButton() is b_dir:
            self.import_folder()
        elif box.clickedButton() is b_pak:
            self._import_pak()

    def _import_pak(self):
        """选一个 .pak：问解包方式，跑 borpak.exe 解包，再导入生成的 data。"""
        pak, _ = QFileDialog.getOpenFileName(
            self, "选择 .pak 打包文件", getattr(self, "_last_dir", "") or "",
            "OpenBOR 打包文件 (*.pak);;所有文件 (*)")
        if not pak:
            return
        box = QMessageBox(self)
        box.setWindowTitle("解包 .pak")
        box.setText(f"把 {os.path.basename(pak)} 解包到哪里？")
        b_here = box.addButton("解包到 pak 所在目录（原地生成 data）",
                               QMessageBox.AcceptRole)
        b_else = box.addButton("解包到指定位置…", QMessageBox.AcceptRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.exec_()
        if box.clickedButton() is b_here:
            target = os.path.dirname(os.path.abspath(pak))
        elif box.clickedButton() is b_else:
            target = QFileDialog.getExistingDirectory(
                self, "选择解包目标目录（data 会生成在这里）")
            if not target:
                return
        else:
            return
        exe = self._borpak_exe()
        if exe is None:
            QMessageBox.warning(self, "解包 .pak",
                                "找不到 paxplode/borpak.exe。")
            return
        # 跑 borpak.exe -d <目录> <pak>（默认动作就是解包）
        proc = QProcess(self)
        proc.setProgram(exe)
        proc.setArguments(["-d", target, pak])
        dlg = QDialog(self)
        dlg.setWindowTitle("解包 .pak")
        dlg.resize(520, 340)
        lay = QVBoxLayout(dlg)
        bar = QProgressBar(dlg)
        bar.setRange(0, 0)               # 不确定进度
        lay.addWidget(bar)
        from PyQt5.QtWidgets import QTextEdit as _QTE
        log = _QTE(dlg)
        log.setReadOnly(True)
        lay.addWidget(log, 1)
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(dlg.accept)
        lay.addWidget(btn_close)
        state = {"done": False}

        def on_out():
            data = bytes(proc.readAllStandardOutput())
            if data:
                log.append(data.decode("utf-8", errors="replace").rstrip())

        def on_err():
            data = bytes(proc.readAllStandardError())
            if data:
                log.append(data.decode("utf-8", errors="replace").rstrip())

        def on_done(rc, _status):
            state["done"] = True
            bar.setRange(0, 1)
            bar.setValue(1)
            log.append("—— 解包结束（退出码 %d）——" % rc)
            data_dir = os.path.join(target, "data")
            if rc == 0 and os.path.isdir(data_dir) \
                    and os.path.exists(os.path.join(data_dir, "models.txt")):
                btn_close.setText("关闭并导入 data")
                btn_close.clicked.disconnect()
                btn_close.clicked.connect(dlg.accept)
                btn_close.clicked.connect(lambda: self.import_folder(data_dir))

        proc.readyReadStandardOutput.connect(on_out)
        proc.readyReadStandardError.connect(on_err)
        proc.finished.connect(on_done)
        proc.start()
        dlg.exec_()
        if not state["done"]:
            try:
                proc.kill()
            except Exception:
                pass

    def import_folder(self, folder=None, use_cache=True, ask_check=None,
                      force_quick=None):
        """导入 data 目录；folder 为空则弹窗选择。路径会记到本地，下次自动载入。

        use_cache=False 是「刷新」按钮专用：强制重扫，不吃扫描缓存。
        ask_check：是否弹窗问「要不要做浅检错」；None = 只在用户**主动选目录**
        时问（启动自动载入不打扰）。force_quick：不为 None 时强制快速/检错
        模式（跳过缓存判定和弹窗）。
        """
        if getattr(self, "_importing", False) or \
                getattr(self, "_deep_running", False):
            # #163：扫描 / 深度检错进行中。deep_check 里的 processEvents 会让
            # 待处理的启动自动载入（singleShot(0)）插进来重扫，把刚算出的
            # 深度结果连同 entities / doc 一起清空 —— 那正是「点了没结果」。
            return
        if self._text_mode:
            QMessageBox.information(self, "文本编辑中", "请先关闭文本编辑。")
            return
        d = folder or QFileDialog.getExistingDirectory(
            self, "选择 OpenBOR DATA 文件夹")
        if not d:
            return
        mp = os.path.join(d, "models.txt")
        if not os.path.exists(mp):
            if folder:                 # 自动载入失败时静默跳过
                return
            QMessageBox.warning(self, "导入失败",
                                "没有 models.txt，已拒绝导入。")
            return
        # ---- 先设目录 / models（缓存判定要用，但先不清空旧列表）----
        self._last_dir = os.path.abspath(d)
        self._save_pref("last_dir", self._last_dir)
        self.data_dir = os.path.abspath(d)
        self.root_dirs = [os.path.dirname(self.data_dir), self.data_dir]
        self.models = ModelsTxt(mp)
        total = len(self.models.entities)
        sig = self._scan_signature()
        cache = self._read_scan_cache(sig) if use_cache else None
        # ---- 浅检错 / 快速导入 决策 ----
        # 缓存命中：不再弹窗问，直接按缓存里记录的方式导入（#3）。
        quick = False
        if force_quick is not None:
            quick = bool(force_quick)
        elif cache is not None:
            quick = bool(cache.get("quick"))
        else:
            if ask_check is None:
                ask_check = (folder is None)
            if ask_check:
                box = QMessageBox(self)
                box.setWindowTitle("导入设置")
                box.setIcon(QMessageBox.Question)
                box.setText("导入时要不要顺带做一次浅检错？")
                box.setInformativeText(
                    "浅检错会检查实体 Header 字段、动画名 / 编号 / 重复等，"
                    "并把问题直接在实体列表里标红 —— 推荐做一次，只多花一点时间。\n\n"
                    "「快速导入」只解析实体、跳过检错；之后点「深度检错」时，"
                    "会把这次跳过的浅检错一起补做。")
                b_check = box.addButton("浅检错并导入（推荐）",
                                        QMessageBox.AcceptRole)
                b_quick = box.addButton("快速导入", QMessageBox.DestructiveRole)
                b_cancel = box.addButton("取消", QMessageBox.RejectRole)
                box.setDefaultButton(b_check)
                box.exec_()
                clicked = box.clickedButton()
                if clicked is None or clicked is b_cancel:
                    return
                quick = (clicked is b_quick)
        # ---- 现在清空旧状态，开始扫描 ----
        # #157：顺序表必须先于数据清空，列表清空全程屏蔽信号，避免
        # clear() 触发的 currentRowChanged 在 entities 已空、_ent_order
        # 还是旧下标时滚进 _revert_entity_row 造成 IndexError。
        self._ent_order = []
        self.entities = []
        self.ent_list.blockSignals(True)
        self.ent_list.clear()
        self.ent_list.blockSignals(False)
        self._ent_type = {}          # 实体下标 -> type 字段（给过滤下拉用）
        self._sub_names = set()      # 换目录时旧目录的 sub 关系不能带过去
        self._sub_loaders = {}
        self._scan_meta = {}
        self._scan_source = ""
        self._deep_issues = {}   # #163：换目录，旧目录的深度检错快照作废
        self._name_mismatch = {}  # #166：换目录，name 不一致标记一并作废
        self._deep_done = False
        self._quick_import = quick   # 快速导入：浅检错留到深度检错时补做
        self._abort_scan = False
        self.doc = None
        self._ent_name = None
        self._loaded_path = None    # #150：换目录后没有「当前条目」可回滚
        self._cur_issues = []
        self._refresh_all()
        self._importing = True
        self.progress.setVisible(True)
        self.progress.setRange(0, max(1, total))
        try:
            if cache is not None:
                self._scan_source = "缓存"
                self._scan_from_cache(cache, total)
            else:
                self._scan_entities(total, quick)
                if not self._abort_scan:
                    self._write_scan_cache()
        finally:
            self._importing = False
            self.progress.setVisible(False)
        if self._abort_scan:
            self.lbl_scan.setText(
                f"已中止：只载入了 {len(self.entities)}/{total} 个实体（未写缓存）")
        else:
            # #171：正常完成才对齐（剔除失效 / 多余条目）；中止时保留
            # 当前部分列表，不再把没扫到的实体补回来。
            self._align_list_with_models()
            if quick:
                self.lbl_scan.setText(
                    f"共 {len(self.entities)} 个实体（快速导入：未做浅检错，"
                    "点「深度检错」会一起补做）")
        self._rebuild_type_combo()
        self._rebuild_ent_list()      # 无条件重建 UI（带排序 / 过滤）

    def _align_list_with_models(self):
        """#171：让实体列表严格与当前 models.txt 的注册信息一致。

        每次导入 / 重载（含扫描缓存恢复）之后调用。以 models.entities
        为权威：解析每个注册项的实际路径，txt 文件不存在的注册项直接
        不建条目（连条目都不留，避免「点开毫无反应」的空壳）；列表里
        残留、models 里已经没有的条目一律剔除；models 里新加但列表
        还没有的注册项补上。旧的检错结果 / 类型按路径复用，省重解析。
        """
        if self.models is None:
            return
        old = {}
        for i, (name, path, issues) in enumerate(self.entities):
            if path:
                old[_norm_path(path)] = (issues, self._ent_type.get(i, ""))
        quick = bool(getattr(self, "_quick_import", False))
        ents, types = [], {}
        for _kind, name, rel in self.models.entities:
            path = None
            for root in self.root_dirs:
                p = os.path.join(root, rel.replace("/", os.sep))
                if os.path.exists(p):
                    path = p
                    break
            if path is None:
                continue                  # 失效注册：连条目都不留
            key = _norm_path(path)
            rec = old.get(key)
            if rec is not None:
                issues, typ = rec
            else:
                typ, issues = "", []
                if not quick:
                    try:
                        doc = EntityDoc(path)
                        issues = validate_entity(doc, self.models,
                                                 self.root_dirs)
                        t = doc.header_get("type")
                        typ = t[0].lower() if t and t[0] else ""
                    except Exception as ex:
                        issues = [(ERR, f"解析失败: {ex}", None)]
            ents.append((name, path, issues))
            types[len(ents) - 1] = typ
        # 路径类映射同步收敛，失效 key 不再挂着旧数据
        keep = set(_norm_path(p) for _n, p, _i in ents)
        self._scan_meta = {k: v for k, v in self._scan_meta.items()
                           if k in keep}
        self._deep_issues = {k: v for k, v in self._deep_issues.items()
                             if k in keep}
        self._name_mismatch = {k: v for k, v in self._name_mismatch.items()
                               if k in keep}
        self.entities = ents
        self._ent_type = types
        self._ent_order = list(range(len(ents)))
        # 当前打开的实体若已失效，清掉，否则问题清单 / 画布还挂着它
        cur = (_norm_path(self.doc.path)
               if (self.doc and self.doc.path) else None)
        if cur is not None and cur not in keep:
            self.doc = None
            self._ent_name = None
            self._loaded_path = None
            self._cur_issues = []
            self._refresh_all()           # 清单 / 画布同步清成「未选择」
        self.ent_list.blockSignals(True)
        self.ent_list.clear()
        self.ent_list.blockSignals(False)

    def _scan_entities(self, total, quick=False):
        """逐个解析实体；每扫完一个就加进列表，已扫描的实体立即可点击。

        quick=True：只读 Header（type / load / 动画标记照常收集），**跳过
        浅检错**，也**不完整解析动画帧**（快速导入要快、且不产生检错结果）。
        """
        for i, (kind, name, rel) in enumerate(self.models.entities):
            if getattr(self, "_abort_scan", False):
                break                # 中止载入：后续实体不再继续
            path = None
            for root in self.root_dirs:
                p = os.path.join(root, rel.replace("/", os.sep))
                if os.path.exists(p):
                    path = p
                    break
            typ = ""
            if path is None:
                issues = [(ERR, f"实体文件不存在: {rel}", None)]
            else:
                try:
                    if quick:
                        typ, nm, loads = self._quick_scan_entity(path)
                        issues = []
                        loader = nm or os.path.splitext(os.path.basename(path))[0]
                        for sub in loads:
                            key = str(sub).lower()
                            self._sub_names.add(key)
                            vals = self._sub_loaders.setdefault(key, [])
                            if loader not in vals:
                                vals.append(loader)
                        self._scan_meta[_norm_path(path)] = {
                            "loads": loads, "marks": [],
                        }
                    else:
                        doc = EntityDoc(path)
                        issues = validate_entity(doc, self.models,
                                                 self.root_dirs)
                        self._note_subs(doc)
                        self._scan_meta[_norm_path(path)] = {
                            "loads": self._doc_loads(doc),
                            "marks": self._doc_anim_marks(doc),
                        }
                        t = doc.header_get("type")
                        typ = (t[0].lower() if t and t[0] else "")
                except Exception as ex:
                    issues = [(ERR, f"解析失败: {ex}", None)]
            self.entities.append((name, path, issues))
            self._ent_type[i] = typ
            self._ent_order.append(i)
            self.ent_list.addItem(self._ent_item(i))
            self.progress.setValue(i + 1)
            self.lbl_scan.setText(
                f"扫描中 {i + 1}/{total} …（已扫描的实体可直接点击）")
            QApplication.processEvents()

    def _quick_scan_entity(self, path):
        """快速导入专用：只读 Header（到第一个 anim），返回 (type, name, loads)。

        不完整解析动画帧 —— 这是「快速导入」比「浅检错」快的根本原因。
        """
        typ = name = ""
        loads = []
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fp:
                for raw in fp:
                    code, _ = split_comment(raw)
                    t = code.split()
                    if not t:
                        continue
                    c = t[0].lower()
                    if c == "anim":
                        break                 # Header 区结束
                    if c == "type" and not typ:
                        typ = (t[1] if len(t) > 1 else "").lower()
                    elif c == "name" and not name:
                        name = " ".join(t[1:])
                    elif c == "load" and len(t) > 1 and t[1] not in loads:
                        loads.append(t[1])
        except Exception:
            pass
        return typ, name, loads

    # ---------------- 实体列表 ----------------
    def _note_subs(self, doc):
        """记下这个实体 load 了谁，以及“它是被谁 load 的”反向关系。

        只从已经解析好的 doc 里取 header 的 load 行（不额外读盘），
        扫描时顺手累积；sub 标记的点击提示靠这份反向关系。
        """
        if doc is None:
            return
        try:
            nm = doc.header_get("name")
            loader = nm[0] if nm and nm[0] else \
                os.path.splitext(os.path.basename(doc.path))[0]
            for sub in self._doc_loads(doc):
                key = str(sub).lower()
                self._sub_names.add(key)
                vals = self._sub_loaders.setdefault(key, [])
                if loader not in vals:
                    vals.append(loader)
        except Exception:
            pass

    def _is_sub(self, name):
        return (str(name or "").lower() in getattr(self, "_sub_names", set()))

    def _sub_tip(self, name):
        """sub 标记的点击提示：这个实体被哪些实体 load。"""
        loaders = self._sub_loaders.get(str(name or "").lower(), [])
        if loaders:
            return "被这些实体 load：\n" + "\n".join("· " + x
                                                   for x in loaders)
        return "被别的实体 load（加载者暂未被扫描到）"

    def _entity_kind(self, name):
        """注册名当前在 models.txt 里的 load / know 状态（带缓存）。

        按 models.entities 这个列表的身份失效缓存：models 没变时只做一次
        O(1) 字典查找，避免 _rebuild_ent_list 对每个实体都 O(M) 遍历
        models.entities（N 个实体 × M 条注册会 O(N·M)）。切 load/know、
        增删注册都会换掉这个列表，缓存自动作废。
        """
        ents = self.models.entities if self.models is not None else None
        cache = getattr(self, "_kind_cache", None)
        key = (id(ents), len(ents)) if ents is not None else None
        if cache is None or cache.get("_key") != key:
            cache = {"_key": key}
            if ents is not None:
                for kind, n, _rel in ents:
                    cache[str(n).lower()] = kind
            self._kind_cache = cache
        return cache.get(str(name or "").lower(), "")

    def _ent_item(self, i):
        """按实体下标生成列表项；load 用委托画 * 标记（不参与检索），
        know 保持原名。"""
        name, path, issues = self.entities[i]
        it = QListWidgetItem(name)
        errs = [m for s, m, _ in issues if s == ERR]
        warns = [m for s, m, _ in issues if s == WARN]
        if errs:
            it.setBackground(ERR_BG)
            it.setForeground(ERR_FG)
        elif warns:
            it.setBackground(WARN_BG)
            it.setForeground(WARN_FG)
        # hover 提示**只给带 sub 标记的条目**：内容就是它被哪些实体 load。
        # 以前这里还附带“有没有问题”，但那条信息看列表底色就够了，
        # 弹出来反而盖住画面（有问题的条目底色已经是红的/黄的）。
        if self._is_sub(name):
            it.setData(Qt.UserRole + 1, True)     # 委托照这个画 sub
            it.setToolTip(self._sub_tip(name))
        else:
            it.setToolTip("")
        it.setData(Qt.UserRole, i)
        # load 标记：只当标记用（画 *），不进入列表检索文本
        it.setData(Qt.UserRole + 2, self._entity_kind(name) == "load")
        return it

    # ---------------- 列表右键菜单 ----------------
    def _ent_ctx(self, pos):
        """实体列表右键：切换 load/know、删除、替换定义文件等。"""
        it = self.ent_list.itemAt(pos)
        if it is None:
            return
        i = it.data(Qt.UserRole)
        if not isinstance(i, int) or not (0 <= i < len(self.entities)):
            return
        name = self.entities[i][0]
        kind = self._entity_kind(name)
        m = QMenu(self)
        a_kind = None
        if kind in ("load", "know"):
            target = "know" if kind == "load" else "load"
            a_kind = m.addAction("切换为" + target)
        a_del = m.addAction(f"删除该实体（{name}）")
        a_repl = m.addAction("替换实体定义文件…")
        a_open = m.addAction("在索引图编辑器打开")
        act = m.exec_(self.ent_list.viewport().mapToGlobal(pos))
        if act is a_kind and a_kind is not None:
            self.toggle_entity_kind(i)
        elif act is a_del:
            self.del_entity(i)
        elif act is a_repl:
            self.replace_entity_file(i)
        elif act is a_open:
            self._open_in_sprite(self._entity_frame_paths(i), name)

    def toggle_entity_kind(self, i):
        """把第 i 个注册实体在 load / know 间切换，并同步列表与缓存。"""
        if self.models is None or not (0 <= i < len(self.entities)):
            return False
        name = self.entities[i][0]
        old = self._entity_kind(name)
        if old not in ("load", "know"):
            return False
        new = "know" if old == "load" else "load"
        if not self.models.set_entity_kind(name, new):
            QMessageBox.warning(self, "切换 load/know",
                                "写入 models.txt 失败，实体状态未改变。")
            return False
        self._rebuild_ent_list()
        self._write_scan_cache()
        self._status_tip("已把 %s 切换为%s" % (name, new))
        return True

    def _anim_ctx(self, pos):
        """动画列表右键：删除该动画 / 在索引图编辑器打开（这条动画的帧）。"""
        it = self.anim_list.itemAt(pos)
        if it is None:
            return
        row = self.anim_list.row(it)
        if self.doc is None or row < 0:
            return
        a = self.doc.anims[row] if row < len(self.doc.anims) else None
        if a is None:
            return
        m = QMenu(self)
        a_del = m.addAction(f"删除该动画（{a.name}）")
        a_open = m.addAction("在索引图编辑器打开")
        act = m.exec_(self.anim_list.viewport().mapToGlobal(pos))
        if act is a_del:
            # del_anim 删的是“当前动画”，先把光标落到这一条上
            self.anim_list.setCurrentRow(row)
            self.del_anim()
        elif act is a_open:
            paths = self._anim_frame_paths(a)
            title = f"{self._ent_name or ''} / {a.name}".strip(" /")
            self._open_in_sprite(paths, title)

    # ---- 帧图片收集（给「在索引图编辑器打开」） ----
    def _anim_frame_paths(self, a):
        """一条动画的帧图片绝对路径，按出现顺序；找不到的直接跳过。

        连续重复的同一张图只留一张：OpenBOR 里“本帧没写图”就是接着用
        上一帧的图（= 保持），平铺到时间轴时那只是一个停留，不是新帧。
        """
        out = []
        for fr in a.frames():
            rel = (fr.get("path") or "").strip()
            if not rel or rel.lower() == "none":
                continue
            p = resolve_frame_path(self.root_dirs, rel)
            if not p or not os.path.isfile(p):
                continue                       # 找不到就忽略，不报错
            if out and out[-1] == p:
                continue
            out.append(p)
        return out

    def _entity_frame_paths(self, i):
        """一个实体的**所有动画**的帧图片，按动画 / 帧的出现顺序。"""
        if not (0 <= i < len(self.entities)):
            return []
        _name, path, _issues = self.entities[i]
        doc = None
        if self.doc is not None and self.doc.path == path:
            doc = self.doc                     # 已经装载的直接用，省一次解析
        elif path and os.path.isfile(path):
            try:
                doc = EntityDoc(path)
            except Exception:
                doc = None
        if doc is None:
            return []
        out = []
        for a in doc.anims:
            for p in self._anim_frame_paths(a):
                if out and out[-1] == p:
                    continue
                out.append(p)
        return out

    def _open_in_sprite(self, paths, title=""):
        """把帧图片交给主窗口的索引图编辑器（新开一条轨道平铺）。"""
        if not paths:
            QMessageBox.information(
                self, "在索引图编辑器打开", "没找到可用的帧图片。")
            return
        w = self.window()
        fn = getattr(w, "open_frames_in_sprite", None)
        if fn is None:
            QMessageBox.information(self, "在索引图编辑器打开",
                                    "拿不到主窗口的索引图编辑器。")
            return
        fn(paths, title)

    def del_entity_current(self):
        """实体列表上方的「删除」按钮：删当前选中项（和右键菜单同流程）。"""
        it = self.ent_list.currentItem()
        i = it.data(Qt.UserRole) if it is not None else None
        if not isinstance(i, int) or not (0 <= i < len(self.entities)):
            QMessageBox.information(self, "删除实体",
                                    "请先在列表里选中一个实体。")
            return
        self.del_entity(i)

    def _remove_entity_folder(self, folder):
        """深删除：删掉角色 txt 所在的整个文件夹（含所有子文件夹）。

        安全闸：必须是当前 data 目录之内的具体子文件夹；不能是 data
        根目录，也不能把别的实体一起删掉（同文件夹里有别的实体就拒绝）。
        """
        import shutil
        folder = os.path.abspath(folder or "")
        data = os.path.abspath(self.data_dir or "")
        if not folder or not os.path.isdir(folder):
            QMessageBox.warning(self, "深删除", "角色文件夹不存在，未删除。")
            return False
        if not data or os.path.normcase(folder) == os.path.normcase(data) \
                or not os.path.normcase(folder).startswith(
                    os.path.normcase(data) + os.sep):
            QMessageBox.warning(
                self, "深删除",
                "这个文件夹不在当前 data 目录内（或者是 data 根目录本身），"
                "为安全起见拒绝删除。")
            return False
        # 同一文件夹里还挂着别的实体 → 删整个文件夹会连累别人，拒绝
        in_folder = [n for n, p, _ in self.entities
                     if p and os.path.normcase(os.path.dirname(
                         os.path.abspath(p))) == os.path.normcase(folder)]
        if len(in_folder) > 1:
            QMessageBox.warning(
                self, "深删除",
                "这个文件夹里还注册了 %d 个实体，删整个文件夹会连累它们。\n"
                "请改用浅删除，或到文件管理器里手动处理。" % len(in_folder))
            return False
        try:
            shutil.rmtree(folder)
        except Exception as ex:
            QMessageBox.warning(self, "深删除失败", str(ex))
            return False
        return True

    def del_entity(self, i):
        """删除实体：两级选择。

        浅删除 = 只从 models.txt 摘掉注册行，实体 txt / 素材全保留。
        深删除 = 浅删除 + 永久删掉角色 txt 所在文件夹（含所有子文件夹），
                 有醒目的红色按钮与二次确认，且带目录安全闸。
        列表上方按钮和右键菜单都走这里。
        """
        if not (0 <= i < len(self.entities)):
            return
        name, path, _issues = self.entities[i]
        folder = os.path.dirname(os.path.abspath(path)) if path else ""
        box = QMessageBox(self)
        box.setWindowTitle(f"删除实体 {name}")
        box.setIcon(QMessageBox.Warning)
        box.setText(f"要怎么删除 “{name}”？\n\n"
                    f"实体文件：{path or '（无）'}\n"
                    f"所在文件夹：{folder or '（无）'}")
        box.setInformativeText(
            "浅删除：只从 models.txt 摘掉注册行，文件与素材全部保留。\n"
            "⚠ 深删除：连同整个角色文件夹（含所有子文件夹）永久删除，"
            "不可恢复，请慎重！")
        b_soft = box.addButton("浅删除（仅 models.txt）",
                               QMessageBox.AcceptRole)
        b_hard = box.addButton("⚠ 深删除（连同文件夹）",
                               QMessageBox.DestructiveRole)
        b_cancel = box.addButton("取消", QMessageBox.RejectRole)
        b_hard.setStyleSheet(
            "QPushButton{color:#ffffff;background:#b3261e;font-weight:bold;"
            "border:1px solid #8c1d16;border-radius:4px;padding:4px 10px;}"
            "QPushButton:hover{background:#c8372a;}")
        box.setDefaultButton(b_cancel)
        box.exec_()
        clicked = box.clickedButton()
        if clicked is None or clicked is b_cancel:
            return
        deep = (clicked is b_hard)
        if deep:
            r = QMessageBox.warning(
                self, "⚠ 慎重：深删除不可恢复",
                f"即将永久删除整个角色文件夹及其所有子文件夹：\n\n"
                f"{folder}\n\n"
                "里面的实体 txt、帧图、音效、色表等全部素材都会消失，"
                "此操作不能撤销。\n确定继续？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if r != QMessageBox.Yes:
                return
            if not self._remove_entity_folder(folder):
                return
        if self.models is not None:
            self.models.remove_entity(name)
        if self.doc is not None and self.doc.path == path:
            self.doc = None
            self._loaded_path = None    # #150：当前条目被删，回滚基准作废
            self.anim_idx = None
            self.frame_idx = 0
            self.dirty = False
        del self.entities[i]
        # 下标整体前移：类型表按新顺序重排（被删的那个丢掉）
        old = self._ent_type
        self._ent_type = {}
        for k, v in old.items():
            if k == i:
                continue
            self._ent_type[k - 1 if k > i else k] = v
        self._rebuild_type_combo()
        self._rebuild_ent_list()
        if self.doc is None and self._ent_order:
            if not self._load_entity_row(self._ent_order[0]):
                self._refresh_all()
        elif self.doc is None:
            self._refresh_all()
        self._write_scan_cache()
        self._status_tip(
            f"已深删除 {name}（角色文件夹一并移除）" if deep
            else f"已把 {name} 从 models.txt 摘掉（文件保留）")

    def replace_entity_file(self, i):
        """右键「替换实体定义文件」：把某个实体的定义临时指向另一份 txt（#159）。

        只改本次会话里 entities[] 的引用，**不写 models.txt、不搬动文件**：
        这是调试 / 临时对比用的，点「刷新」重扫会回到 models.txt 的登记。
        打开对话框的起始目录默认是当前 txt 所在目录。
        """
        if not (0 <= i < len(self.entities)):
            return
        name, old_path, _old_issues = self.entities[i]
        start = (os.path.dirname(os.path.abspath(old_path))
                 if old_path
                 else (getattr(self, "data_dir", "") or
                       getattr(self, "_last_dir", "") or ""))
        path, _ = QFileDialog.getOpenFileName(
            self, "替换实体定义文件（%s）" % name, start,
            "TXT 文件 (*.txt);;所有文件 (*)")
        if not path:
            return
        path = os.path.abspath(path)
        # #150 同款：先解析成功再动任何状态，失败要彻底 no-op
        try:
            doc = EntityDoc(path)
        except Exception as ex:
            QMessageBox.warning(self, "解析失败", str(ex))
            return
        # 未保存的改动不能悄悄丢掉（纯文本模式的改动还没同步进 doc，
        # 所以 dirty 与 _txt_modified() 都要看）
        if self.dirty or (self._text_mode and self._txt_modified()):
            r = QMessageBox.question(
                self, "未保存修改",
                "替换定义文件会丢弃当前未保存的修改，是否继续？")
            if r != QMessageBox.Yes:
                return
        # ---- 实体表 + 扫描缓存（检错 / type / sub / A·f·S 标记）----
        try:
            issues = validate_entity(doc, self.models, self.root_dirs)
        except Exception:
            issues = []
        self.entities[i] = (name, path, issues)
        t = doc.header_get("type")
        self._ent_type[i] = (t[0].lower() if t and t[0] else "")
        try:
            self._scan_meta[_norm_path(path)] = {
                "loads": self._doc_loads(doc),
                "marks": self._doc_anim_marks(doc),
            }
            self._note_subs(doc)
            self._write_scan_cache()
        except Exception:
            pass                    # 缓存刷新失败不影响本次替换
        # ---- 右侧全量刷新：动画列表 / 画布 / 时间轴 / 文本 ----
        if not self._load_entity_row(i):
            self._refresh_all()
            return
        self._rebuild_ent_list()    # 按 doc.path（新路径）自动选中并刷新标记
        if self._text_mode or self._cmp_mode:
            self._load_text_into_editor()
            self.lbl_txt_dirty.setText("")
            self._refresh_text_lists()
        self._undo_reset()          # 换了文档，旧撤销栈作废
        self._status_tip("已把「%s」的定义替换为 %s（仅本次会话）"
                         % (name, path))

    def _rebuild_ent_list(self):
        """按当前排序方式与类别过滤重建实体列表；项里存实体下标（UserRole）。"""
        order = list(range(len(self.entities)))
        f = getattr(self, "_type_filter", "") or ""
        if f:
            order = [i for i in order
                     if (self._ent_type.get(i, "") or "（无）") == f]
        if self._sort_alpha:
            order.sort(key=lambda i: (self.entities[i][0] or "").lower())
        self._ent_order = order
        self.ent_list.blockSignals(True)
        sel = self.doc.path if self.doc else None
        self.ent_list.clear()
        sel_row = -1
        for r, i in enumerate(order):
            self.ent_list.addItem(self._ent_item(i))
            if self.entities[i][1] == sel:
                sel_row = r
        self.ent_list.blockSignals(False)
        if sel_row >= 0:
            self.ent_list.blockSignals(True)
            self.ent_list.setCurrentRow(sel_row)
            self.ent_list.blockSignals(False)
        self._update_scan_label()

    def _update_scan_label(self):
        total = len(self.entities)
        shown = self.ent_list.count()
        f = getattr(self, "_type_filter", "") or ""
        src = "（缓存）" if getattr(self, "_scan_source", "") == "缓存" else ""
        self.lbl_scan.setText(
            f"共 {total} 个实体{src}" if not f
            else f"{f}：{shown} 个（共 {total} 个实体{src}）")

    def load_entity_by_name(self, name):
        """按实体名定位并载入（供关卡编辑页跳转用）。

        实体被类别筛选隐藏时先清掉筛选，保证能选中。返回 True=找到并载入。
        """
        key = (name or "").lower()
        for i, (n, _path, _issues) in enumerate(self.entities):
            if (n or "").lower() != key:
                continue
            if getattr(self, "_type_filter", ""):
                self._type_filter = ""
                self.cmb_type.blockSignals(True)
                self.cmb_type.setCurrentText("全部")
                self.cmb_type.blockSignals(False)
                self._rebuild_ent_list()
            for r, ei in enumerate(self._ent_order):
                if ei == i:
                    if self.ent_list.currentRow() != r:
                        self.ent_list.setCurrentRow(r)
                    self.ent_list.setFocus()
                    return True
            return False
        return False

    # ---------------- 添加 / 新建实体（写 models.txt） ----------------
    def _status_tip(self, msg):
        w = self.window()
        sb = w.statusBar() if hasattr(w, "statusBar") else None
        if sb is not None:
            sb.showMessage(msg, 4000)

    def _ent_rel(self, path):
        """绝对路径 → models.txt 的 data/... 写法（正斜杠）。

        OpenBOR 的注册路径从 data 开始；旧的 chars/... 注册仍可由
        root_dirs 中的 data 目录兼容读取。在 data 目录之外返回 None。
        """
        try:
            rel = os.path.relpath(path, self.data_dir)
        except ValueError:
            return None
        rel = rel.replace(os.sep, "/")
        return None if rel == ".." or rel.startswith("../") else "data/" + rel

    def _register_entity(self, name, path):
        """实体 txt + models.txt 行都已就绪：加进列表、检错、选中它。"""
        try:
            doc = EntityDoc(path)
            issues = validate_entity(doc, self.models, self.root_dirs)
            self._note_subs(doc)
            self._scan_meta[_norm_path(path)] = {
                "loads": self._doc_loads(doc),
                "marks": self._doc_anim_marks(doc),
            }
            t = doc.header_get("type")
            typ = t[0].lower() if t and t[0] else ""
        except Exception as ex:
            issues = [(ERR, f"解析失败: {ex}", None)]
            typ = ""
        i = len(self.entities)
        self.entities.append((name, path, issues))
        self._ent_type[i] = typ
        self._rebuild_type_combo()
        self._rebuild_ent_list()
        for r, k in enumerate(self._ent_order):
            if k == i:
                self.ent_list.setCurrentRow(r)     # 触发装载
                break
        self._write_scan_cache()       # models.txt / 实体列表变了，缓存同步
        self._status_tip(f"已注册实体 {name}（models.txt 已写盘）")

    def add_entity_file(self):
        """添加实体：选已存在的 txt，读 name 字段，写进 models.txt。"""
        if self.models is None or not self.data_dir:
            QMessageBox.information(self, "添加实体", "先导入 data 目录。")
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "选择实体 txt", self.data_dir,
            "实体 txt (*.txt);;所有文件 (*)")
        if not path:
            return
        try:
            doc = EntityDoc(path)
        except Exception as ex:
            QMessageBox.warning(self, "添加实体", f"读不了这个文件：{ex}")
            return
        nm = doc.header_get("name")
        if not nm or not nm[0].strip():
            QMessageBox.warning(
                self, "添加实体",
                "这个文件里没有 name 字段，已拒绝插入。\n"
                "（models.txt 注册的实体必须有自己的名字）")
            return
        name = nm[0].strip()
        if self.models.has_entity(name):
            QMessageBox.information(self, "添加实体",
                                    f"实体 {name} 已在 models.txt 里。")
            return
        rel = self._ent_rel(path)
        if rel is None:
            QMessageBox.warning(
                self, "添加实体",
                "这个文件不在 data 目录里，models.txt 里没法引用它。")
            return
        if not self.models.add_entity(name, rel):
            QMessageBox.warning(self, "添加实体", "写入 models.txt 失败。")
            return
        self._register_entity(name, path)
        # #167：添加实体同样是「文件导入形式创建」，静默跑一次浅 + 深检错
        self.recheck_current_entity(path)

    def new_entity_file(self):
        """新建实体：起名字 → 选位置（可新建 / 也可选一个已有 txt）→ 注册。

        #166：选中已有 txt 时按文件内 name 字段分流：
          · 有 name 且与输入名大小写不敏感一致 → 不用确认，直接把原文件
            载入为实体源码（绝不覆盖），并在 models.txt 里注册；
          · name 不一致或没有 name → 三选一：① 硬用（记为错误并提醒改
            name）② 空文档覆盖（提示风险）③ 返回文件选择界面重选。
        #167：通过「选定已有 txt」创建完成后，静默跑一次浅 + 深检错。
        """
        if self.models is None or not self.data_dir:
            QMessageBox.information(self, "新建实体", "先导入 data 目录。")
            return
        name, ok = QInputDialog.getText(
            self, "新建实体", "实体名：", QLineEdit.Normal, "new_entity")
        if not ok or not name.strip():
            return
        name = name.strip().split()[0]
        if self.models.has_entity(name):
            QMessageBox.information(self, "新建实体",
                                    f"实体 {name} 已在 models.txt 里。")
            return
        ent_dir = os.path.join(self.data_dir, "entities")
        if not os.path.isdir(ent_dir):
            ent_dir = self.data_dir
        imported = False
        while True:
            path, _ = QFileDialog.getSaveFileName(
                self, "新建实体文件（也可直接选一个已有 txt）",
                os.path.join(ent_dir, name + ".txt"),
                "实体 txt (*.txt)",
                options=QFileDialog.DontConfirmOverwrite)
            if not path:
                return
            if not path.lower().endswith(".txt"):
                path += ".txt"
            rel = self._ent_rel(path)
            if rel is None:
                QMessageBox.warning(
                    self, "新建实体",
                    "文件必须在 data 目录里，models.txt 才引得到它。")
                continue                  # ③ 语义：回到文件选择界面
            if os.path.exists(path):
                # ---- 已有 txt：按 name 字段分流（#166）----
                try:
                    old_doc = EntityDoc(path)
                except Exception as ex:
                    QMessageBox.warning(self, "新建实体",
                                        f"读不了这个文件：{ex}")
                    continue
                nm = old_doc.header_get("name")
                cur = " ".join(str(x) for x in nm).strip() if nm else ""
                if cur and cur.lower() == name.lower():
                    # 一致：不确认、不覆盖，直接载入原文件
                    imported = True
                    break
                desc = (f"文件内 name 字段为 “{cur}”" if cur
                        else "文件里没有 name 字段")
                c = self._ask_three(
                    "新建实体：name 不一致",
                    f"{desc}，与你输入的实体名 “{name}” 不一致"
                    "（大小写不敏感比较）。\n\n"
                    "① 仍用这个文件：保留原内容直接注册，但「注册名与 "
                    "name 不一致」会作为一条错误显示在检错报告中，"
                    "你需要手动把 name 后面的取值改掉；\n"
                    "② 用空文档覆盖：清空该文件全部内容（不可恢复），"
                    "只写入一行 name；\n"
                    "③ 返回文件选择界面重新选择。",
                    "① 仍用这个文件（记为错误）",
                    "② 用空文档覆盖（有风险）",
                    "③ 重新选择文件")
                if c == 2:
                    continue              # 返回文件选择界面重新选择
                if c == 1:
                    r = QMessageBox.question(
                        self, "新建实体：覆盖风险",
                        f"⚠ 即将清空并覆盖：\n{path}\n\n"
                        "该文件原有内容会被全部丢弃且不可恢复，"
                        "确定要继续吗？",
                        QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                    if r != QMessageBox.Yes:
                        continue
                    try:
                        with open(path, "w", encoding="utf-8") as fp:
                            fp.write(f"name\t{name}\n")
                    except Exception as ex:
                        QMessageBox.warning(self, "新建实体",
                                            f"覆盖文件失败：{ex}")
                        return
                    imported = False       # 覆盖＝新建，不算文件导入
                    break
                # c == 0：硬用原文件，记下注册名让清单实时报错
                self._name_mismatch[_norm_path(path)] = name
                imported = True
                break
            # ---- 路径不存在：在选定位置新建空 txt ----
            try:
                with open(path, "w", encoding="utf-8") as fp:
                    fp.write(f"name\t{name}\n")
            except Exception as ex:
                QMessageBox.warning(self, "新建实体",
                                    f"创建文件失败：{ex}")
                return
            break
        if not self.models.add_entity(name, rel):
            QMessageBox.warning(self, "新建实体", "写入 models.txt 失败。")
            return
        self._register_entity(name, path)
        if imported:
            # #167：文件导入形式创建 → 静默浅 + 深检错，不弹任何提示框
            self.recheck_current_entity(path)

    def import_mugen_character(self):
        """导入 MUGEN 角色 -> 生成 OpenBOR 角色文件夹 -> 可选注册。

        解析 / 解码 / 生成逻辑全在单独新增的 mugen_import.py 里，
        这里只做 UI：开对话框、取结果、写 models.txt、刷新实体列表。
        """
        if not self.data_dir:
            QMessageBox.information(
                self, "导入 MUGEN 角色",
                "先导入 data 目录，才知道该把角色文件夹放在哪儿。")
            return
        try:
            import mugen_import as mi
        except Exception as ex:
            QMessageBox.warning(self, "导入 MUGEN 角色",
                                "载入转换模块失败：%s" % ex)
            return
        dlg = mi.MugenImportDialog(self, self.data_dir)
        if dlg.exec_() != QDialog.Accepted or not dlg.result:
            return
        name, txt = dlg.result
        notes = []
        registered = False
        if dlg.opt.register and self.models is not None:
            rel = self._ent_rel(txt)
            if rel is None:
                notes.append("生成的 txt 不在 data 目录里，models.txt "
                             "未自动注册；请把角色文件夹搬进 chars/ 再注册。")
            else:
                mp = os.path.join(self.data_dir, "models.txt")
                ok, changes = mi.register_in_models(
                    mp, name, rel, dlg.models_requirements)
                if not ok:
                    notes.append("注册失败：" + "；".join(changes))
                else:
                    try:
                        self.models.load(mp)   # 同步 limits，否则检错还用旧上限
                    except Exception:
                        pass
                    registered = True
                    if changes:
                        notes.append("models.txt 已更新：\n  " +
                                     "\n  ".join(changes))
                    self.reload_folder()
        tail = "\n".join(notes) if notes else (
            "已在 models.txt 注册。" if registered else
            "未勾选自动注册；如需使用，请把角色文件夹放进 data 目录"
            "并在 models.txt 里加 load 行。")
        QMessageBox.information(
            self, "导入 MUGEN 角色",
            "已生成角色 %s：\n%s\n\n%s" % (name, txt, tail))

    def _rebuild_type_combo(self):
        """按扫出来的 type 重建过滤下拉（保留当前选择）。

        顺序按 OpenBOR 里常用的那几类排：player → enemy → npc →
        obstacle → item，其余（自定义 / 无）排在后面，按名字排。
        """
        cur = getattr(self, "_type_filter", "") or ""
        types = sorted({(t or "（无）") for t in self._ent_type.values()},
                       key=lambda t: (_type_rank(t), ci_key(t)))
        self.cmb_type.blockSignals(True)
        self.cmb_type.clear()
        self.cmb_type.addItem("全部")
        for t in types:
            self.cmb_type.addItem(t)
        idx = self.cmb_type.findText(cur) if cur else 0
        self.cmb_type.setCurrentIndex(max(0, idx))
        self.cmb_type.blockSignals(False)

    def _apply_type_filter(self):
        """过滤下拉：只看某一类实体（「全部」= 不过滤）。"""
        t = self.cmb_type.currentText()
        self._type_filter = "" if t in ("全部", "", None) else t
        self._rebuild_ent_list()

    def reload_folder(self):
        """重新载入当前 data 目录：弹窗选快速导入 / 浅检错 / 深检错。"""
        d = self.data_dir
        if not d:
            QMessageBox.information(self, "刷新", "还没导入 data 目录。")
            return
        if not os.path.exists(os.path.join(d, "models.txt")):
            QMessageBox.warning(self, "刷新",
                                f"目录里没有 models.txt 了：\n{d}")
            return
        if self._text_mode:
            QMessageBox.information(self, "刷新",
                                    "请先关闭文本编辑再刷新。")
            return
        # 有未保存改动先问一句，免得一键把辛苦改的东西冲掉
        if self.dirty:
            r = QMessageBox.question(
                self, "刷新",
                "当前实体有未保存的修改，刷新会重新载入并丢弃它们。继续？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if r != QMessageBox.Yes:
                return
        box = QMessageBox(self)
        box.setWindowTitle("刷新方式")
        box.setIcon(QMessageBox.Question)
        box.setText("请选择刷新方式：")
        box.setInformativeText(
            "① 仅重载：不做任何检错、检错结果也不更新，只重扫一遍 models.txt。\n"
            "② 浅检错：重新解析实体并检查 Header/动画等。\n"
            "③ 深检错：浅检错 + 深度检错一起做（需要花更长时间）。")
        b_quick = box.addButton("仅重载", QMessageBox.ActionRole)
        b_shallow = box.addButton("浅检错（推荐）", QMessageBox.AcceptRole)
        b_deep = box.addButton("深检错", QMessageBox.ActionRole)
        b_cancel = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(b_shallow)
        box.exec_()
        clicked = box.clickedButton()
        if clicked is b_cancel or clicked is None:
            return
        keep = self.doc.path if self.doc else None
        if clicked is b_quick:
            self._quick_reload(d)
        elif clicked is b_deep:
            self.import_folder(d, use_cache=False, force_quick=False)
            self.deep_check()
        else:
            self.import_folder(d, use_cache=False, force_quick=False)
        if clicked is not b_quick:
            self._rebuild_type_combo()
            self._apply_type_filter()
        if keep is not None:
            for r in range(self.ent_list.count()):
                it = self.ent_list.item(r)
                i = it.data(Qt.UserRole)
                if i is not None and self.entities[i][1] == keep:
                    self.ent_list.setCurrentRow(r)
                    break

    def _quick_reload(self, d):
        """「快速导入」刷新：只重扫 models.txt，复用旧实体列表的 type /
        检错结果，不重新读实体文件、不重新检错（因此很快）。"""
        self.data_dir = os.path.abspath(d)
        self.root_dirs = [os.path.dirname(self.data_dir), self.data_dir]
        self.models = ModelsTxt(os.path.join(d, "models.txt"))
        self._quick_import = True
        self._align_list_with_models()
        self._rebuild_type_combo()
        self._apply_type_filter()
        self.lbl_scan.setText(
            f"共 {len(self.entities)} 个实体（快速导入：仅重扫 models.txt，"
            "未重新检错）")

    # ---------------- 游戏全局设置（models.txt Header） ----------------
    def open_global_settings(self):
        """「游戏全局设置」窗口：查看 / 修改 models.txt 的 Header 字段。"""
        if self.models is None or not getattr(self.models, "path", ""):
            QMessageBox.information(self, "游戏全局设置",
                                    "还没导入 data 目录（没有 models.txt）。")
            return
        ModelsHeaderDialog(self, self.models).exec_()

    def _toggle_sort(self):
        self._sort_alpha = not self._sort_alpha
        self.btn_sort.setChecked(self._sort_alpha)
        self._rebuild_ent_list()
        n = len(self.entities)
        self.lbl_scan.setText(
            f"共 {n} 个实体（{'字典序' if self._sort_alpha else '文件顺序'}）")

    def deep_check(self):
        """深度检错：文件引用 + @cmd 函数来源（手册预设 / 脚本链定义）。"""
        if not self.entities:
            QMessageBox.information(self, "深度检错", "还没导入实体。")
            return
        was_quick = bool(getattr(self, "_quick_import", False))
        r = QMessageBox.question(
            self, "深度检错",
            "逐个实体检查：\n"
            "① 图片存在性\n"
            "② 音频存在性\n"
            "③ 函数存在性\n"
            "实体较多时较慢，是否继续？"
            + ("\n\n● 上次是快速导入，本次会连「浅检错」一起补做。"
               if was_quick else ""),
            # #163：用户主动点了「深度检错」按钮，默认就应是「是」。以前
            # 默认是「否」，点完按钮顺手回车会直接取消，看着像没反应。
            QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if r != QMessageBox.Yes:
            return
        # #163：深检期间禁止重扫插进来（processEvents 会放行启动自动载入）
        self._deep_running = True
        n = len(self.entities)
        try:
            self.progress.setVisible(True)
            self.progress.setRange(0, n)
            self.progress.setTextVisible(True)
            self.progress.setFormat("%v/%m (%p%)")
            self.progress.setFixedHeight(16)
            nerr = nwarn = 0
            for k in range(n):
                name, path, _ = self.entities[k]
                if path is None:
                    self.progress.setValue(k + 1)
                    self.lbl_scan.setText(
                        f"深度检错中 {k + 1}/{n}（{100 * (k + 1) // n}%）")
                    QApplication.processEvents()
                    continue
                try:
                    doc = EntityDoc(path)
                    # deep=True 本身已包含浅检错（Header / 动画编号 / 重复…），
                    # 所以快速导入跳过的那部分在这里自然一起补上。
                    issues = validate_entity(doc, self.models, self.root_dirs,
                                              deep=True) \
                        + deep_validate(doc, self.root_dirs, self.models)
                except Exception as ex:
                    issues = [(ERR, f"深度检错失败: {ex}", None)]
                self.entities[k] = (name, path, issues)
                # #163：留一份快照给问题清单用（_refresh_all 会用浅检错覆盖
                # _cur_issues，不存下来就永远显示不到界面上）
                self._deep_issues[_norm_path(path)] = (_file_fp(path),
                                                       list(issues))
                nerr += sum(1 for s, _, _ in issues if s == ERR)
                nwarn += sum(1 for s, _, _ in issues if s == WARN)
                self.progress.setValue(k + 1)
                self.lbl_scan.setText(
                    f"深度检错中 {k + 1}/{n}（{100 * (k + 1) // n}%）")
                QApplication.processEvents()
            self.progress.setTextVisible(False)
            self.progress.setFixedHeight(8)
            self.progress.setVisible(False)
            self._deep_done = True
            self._rebuild_ent_list()
            # _refresh_all() 会自己把 _deep_issues 快照并进问题清单（#163），
            # 这里不要再手动写 _cur_issues，写了也会被浅检错冲掉。
            self._refresh_all()
            # 深度检错（deep=True）已经把快速导入跳过的浅检错一起补做完了，
            # 标记要清掉并同步进缓存，否则下次导入还会提示「上次是快速导入」、
            # 且缓存里写着 quick 会让同目录重新扫一遍。
            self._quick_import = False
            self._write_scan_cache()       # 深度检错的结果也进缓存
            self.lbl_scan.setText(
                f"共 {n} 个实体　深度检错：❌ {nerr} / ⚠️ {nwarn}")
            QMessageBox.information(
                self, "深度检错完成",
                f"共 {n} 个实体：错误 {nerr} / 警告 {nwarn}。")
        finally:
            self._deep_running = False

    def recheck_current_entity(self, path=None, silent=True):
        """#167/#168：单独给一个实体做一次「浅检错 + 深度检错」。

        静默完成（不弹任何提示框），结果**整份替换**该实体的深度快照，
        再由 _refresh_all → _issues_for_display 重算问题清单，因此问题
        变多或变少都会即时反映。两个「重新检错」按钮、以及「文件导入
        形式创建实体后」的静默检错都走这里。
        """
        doc = self.doc
        if path and (doc is None or
                     _norm_path(doc.path or "") != _norm_path(path)):
            try:
                doc = EntityDoc(path)
            except Exception:
                doc = None
        if doc is None or not doc.path or not os.path.isfile(doc.path):
            if not silent:
                self._status_tip("当前没有可检错的实体")
            return []
        key = _norm_path(doc.path)
        try:
            # deep=True 本身已含浅检错（Header / 动画名编号 / 必备动画 /
            # 帧图…），deep_validate 再补 @cmd 函数来源、脚本 include 链、
            # 音频引用等 —— 合起来就是一次完整的「浅 + 深」。
            issues = (validate_entity(doc, self.models, self.root_dirs,
                                      deep=True)
                      + deep_validate(doc, self.root_dirs, self.models))
        except Exception as ex:
            issues = [(ERR, f"检错失败: {ex}", None)]
        # 整份替换而不是累加，指纹跟随当前文件；问题增减都能体现。
        self._deep_issues[key] = (_file_fp(doc.path), list(issues))
        for k, (n, p, _old) in enumerate(self.entities):
            if p and _norm_path(p) == key:
                self.entities[k] = (n, p, issues)
                break
        self._deep_done = True
        self._write_scan_cache()
        if self.doc is not None and \
                _norm_path(self.doc.path or "") == key:
            self._refresh_all()
        else:
            # 检的是别的实体（如刚注册完还没切过去）：只更新问题清单，
            # 不动动画列表 / 画布，避免把当前编辑状态冲掉。
            self._cur_issues = self._issues_for_display(doc)
            self._show_issues(self._cur_issues)
        return issues

    # ---------------- 实体选择 ----------------
    def _revert_entity_row(self, path=None):
        """把实体列表选中项恢复到切换前的那一条（#150）。

        基准用 _loaded_path 而不是 self.doc.path：切换失败 / 放弃修改时
        self.doc 可能仍是旧对象、甚至被清空，只有最后一次成功装载的路径
        才代表「当前真正打开的条目」。
        """
        if path is None:
            path = self._loaded_path
        self.ent_list.blockSignals(True)
        try:
            for r, i in enumerate(self._ent_order):
                # #157：点「刷新」时 entities 会先被清空、_ent_order 才重建，
                # 这中间列表信号若滚进来，旧下标就会越界。跳过无效下标，
                # 刷新过程本身就是一次合法的「无当前条目」状态。
                if not (0 <= i < len(self.entities)):
                    continue
                if self.entities[i][1] == path:
                    self.ent_list.setCurrentRow(r)
                    break
        finally:
            self.ent_list.blockSignals(False)

    def _ask_three(self, title, text, b1, b2, b3="取消"):
        """三选一询问：返回 0/1/2 分别对应 b1/b2/b3。"""
        box = QMessageBox(self)
        box.setWindowTitle(title)
        box.setText(text)
        box.setIcon(QMessageBox.Question)
        ba = box.addButton(b1, QMessageBox.AcceptRole)
        bb = box.addButton(b2, QMessageBox.DestructiveRole)
        box.addButton(b3, QMessageBox.RejectRole)
        box.setDefaultButton(ba)
        box.exec_()
        clicked = box.clickedButton()
        if clicked is ba:
            return 0
        if clicked is bb:
            return 1
        return 2

    def _on_entity_selected(self, row):
        if not (0 <= row < len(self._ent_order)):
            # #150：选中被清空（如列表重建）时也维持原条目
            self._revert_entity_row()
            return
        idx = self._ent_order[row]
        if self._text_mode:
            if self._txt_modified():
                r = self._ask_three(
                    "未保存修改",
                    f"文本编辑有未保存的修改（{os.path.basename(self.doc.path)}）。",
                    "保存并切换", "放弃修改", "取消")
                if r == 2:
                    self._revert_entity_row()
                    return
                if r == 0 and not self.save_text():
                    self._revert_entity_row()
                    return
            self._enter_mode(self.MODE_ANIM)
        else:
            if self._cmp_mode:
                self._sync_text_to_doc()   # 刚敲完还没换行的字也算改动
            self._undo_seal()          # 切换实体前先把未封口的改动封上
        if self.dirty:
            r = QMessageBox.question(
                self, "未保存修改",
                "当前实体有未保存的修改，切换后将丢弃。是否继续？")
            if r != QMessageBox.Yes:
                self._revert_entity_row()
                return
        # #150：装载失败（无路径 / 解析失败）也要把列表选中退回原条目
        if not self._load_entity_row(idx):
            self._revert_entity_row()

    @staticmethod
    def _default_anim_index(doc):
        """默认选中 idle 动画（没有就取第一个）。"""
        if not doc or not doc.anims:
            return None
        for i, a in enumerate(doc.anims):
            if a.name.lower() in ("idle", "idle1"):
                return i
        return 0

    def _load_entity_row(self, idx):
        """装载第 idx 个实体（不含“未保存”提示，供选择 / 撤回共用）。

        返回是否成功。无路径 / 解析失败时保持当前文档与状态不变，由调用方
        回滚列表选中（#150）—— 切换失败应当是彻底的 no-op，不能出现
        「列表选中了新条目、内容却空了」的错位。
        """
        name, path, issues = self.entities[idx]
        if path is None:
            return False
        try:
            doc = EntityDoc(path)
        except Exception as ex:
            QMessageBox.warning(self, "解析失败", str(ex))
            return False
        self._ent_name = name
        self._cur_issues = issues
        self.stop_play()
        self.doc = doc
        self._loaded_path = path
        self.anim_idx = self._default_anim_index(self.doc)
        self.frame_idx = 0
        self.dirty = False
        self.canvas.clear_pending()
        self.timeline.clear_cache()
        self._refresh_all()
        self._undo_rebase()
        if self._cmp_mode:
            self._load_text_into_editor()
        return True

    # ---------------- 刷新 ----------------
    def _show_issues(self, issues, none_text="✅ 无问题"):
        """错误信息红色加粗，警告琥珀色。"""
        if not issues:
            self.issues.setHtml('<div style="color:#3f8f5f">%s</div>'
                                % _esc(none_text))
            return
        self.issues.setHtml("".join(_sev_html(s, m) for s, m, _ in issues))

    def _merge_deep_issues(self, doc, shallow):
        """#163：把手动深度检错的结果并进实时浅检错结果。

        deep_check() 把结果写进 self.entities 后马上调 _refresh_all()，
        而 _refresh_all() 以前会用 validate_entity() 重新算一遍浅检错并
        覆盖 _cur_issues —— 深度检错独有的错误（例如 @cmd 函数找不到
        定义）根本进不了问题清单，于是「点了深度检错却看不到结果」。

        深度结果按规范化路径存成会话内快照；文件 mtime/size 一变就自动
        作废，避免改完实体后清单里还挂着旧错误。
        """
        key = _norm_path(doc.path)
        rec = self._deep_issues.get(key)
        if not rec:
            return shallow
        fp, deep = rec
        if fp != _file_fp(doc.path):
            self._deep_issues.pop(key, None)
            return shallow
        out = list(shallow)
        seen = set(out)
        for it in deep:
            if it not in seen:
                seen.add(it)
                out.append(it)
        return out

    def _issues_for_display(self, doc):
        """问题清单用：实时浅检错 + 仍有效的深度额外项 + name 不一致。"""
        try:
            shallow = validate_entity(doc, self.models, self.root_dirs)
        except Exception as ex:
            shallow = [(ERR, f"校验失败: {ex}", None)]
        out = self._merge_deep_issues(doc, shallow)
        # #166：硬用「注册名与文件内 name 不一致」的已有 txt 时，这条错误
        # 由显示链路实时追加，绝不写进 entities / _deep_issues 快照
        # （否则就会被浅检错覆盖 —— 用户特别叮嘱别再出 #163 那种事）。
        # 用户手动把 name 改成注册名后比较自动不成立，错误自然消失。
        want = self._name_mismatch.get(_norm_path(doc.path))
        if want:
            nm = doc.header_get("name")
            cur = " ".join(str(x) for x in nm).strip() if nm else ""
            if cur.lower() != want.lower():
                out = list(out) + [(ERR,
                    f"models.txt 注册的实体名 “{want}” 与该文件内 name "
                    f"字段 “{cur or '（缺少）'}” 不一致：请把 name 后面的"
                    f"取值手动改成 “{want}”",
                    ("header", "name"))]
        return out

    @staticmethod
    def _has_atk_box(args):
        """攻击框 x,y,w,h 里是否有非零值。"""
        vals = list(args or [])[:4]
        try:
            return any(float(v) != 0.0 for v in vals)
        except ValueError:
            return bool(vals)

    def _text_scan(self):
        """把编辑器文本扫成两个列表（用于文本模式下的双向同步）。

        anims:   [(名称, 行号, 标记)]     标记含 A=有攻击框 / f=有脚本
        headers: [(字段名, 值, 行号)]
        """
        lines = self.txt_edit.toPlainText().splitlines()
        # #165：script / end_script 全局配对（行内标记、状态跨 anim 延续）
        scr_flags = script_line_flags(lines)
        anims, headers = [], []
        cur = None
        cur_atk = cur_scr = False
        for i, raw in enumerate(lines):
            low = raw.strip().lower()
            if scr_flags[i]:
                if cur is not None:
                    cur_scr = True
                continue
            t = raw.split()
            if not t:
                continue
            w = t[0].lower()
            if w == "anim":
                if cur is not None:
                    cur[2] = ("A" if cur_atk else "") + ("f" if cur_scr else "")
                cur = [t[1] if len(t) > 1 else "", i, ""]
                anims.append(cur)
                cur_atk = cur_scr = False
            elif cur is None:
                headers.append((t[0], " ".join(t[1:]), i))
            else:
                if low.startswith("@cmd"):
                    cur_scr = True
                elif re.match(r"attack\d*$", w) or w in SPECIAL_ATTACK_TYPES:
                    if self._has_atk_box(t[1:5]):
                        cur_atk = True
        if cur is not None:
            cur[2] = ("A" if cur_atk else "") + ("f" if cur_scr else "")
        return anims, headers

    def _refresh_text_lists(self):
        """文本模式：动画列表 / Header 列表直接由编辑器文本生成。"""
        if not self._text_mode:
            return          # 防抖定时器可能在切走后才触发，挡掉
        anims, headers = self._text_scan()
        self.anim_list.blockSignals(True)
        self.anim_list.clear()
        for nm, line, marks in anims:
            it = QListWidgetItem(nm)
            it.setData(Qt.UserRole, marks)
            it.setData(Qt.UserRole + 1, line)
            self.anim_list.addItem(it)
        if self.anim_idx is not None and 0 <= self.anim_idx < len(anims):
            self.anim_list.setCurrentRow(self.anim_idx)
        self.anim_list.blockSignals(False)
        self.header_tree.blockSignals(True)
        self.header_tree.clear()
        for cmd, val, line in headers:
            it = QTreeWidgetItem(self.header_tree, [cmd, val])
            it.setData(0, Qt.UserRole, line)
        self.header_tree.blockSignals(False)

    def _refresh_all(self):
        doc = self.doc
        self.lbl_dirty.setText("● 未保存" if self.dirty else "")
        if self._text_mode and doc is not None:
            self._refresh_text_lists()
            # #163：文本 / 对照模式也不能漏掉深度检错结果
            self._cur_issues = self._issues_for_display(doc)
            self._show_issues(self._cur_issues)
            return
        if doc is None:
            if self._ent_name:
                self.lbl_entity.setText(f"<b>{self._ent_name}</b>"
                                         f"（实体文件不存在）")
                self._show_issues(self._cur_issues, "无问题")
            else:
                self.lbl_entity.setText("（未选择实体）")
                self._show_issues([], "")
            self.anim_list.clear()
            self.header_tree.clear()
            self.canvas.show_frame(None, None)
            self.timeline.set_attack_enabled(False)
            self.timeline.update()
            self.btn_slam.setEnabled(False)
            self._refresh_frame_ui()
            return
        name = doc.header_get("name")
        self.lbl_entity.setText(
            f"<b>{name[0] if name else '（缺）'}　</b>"
            f"<b>({os.path.basename(doc.path)})</b>"
            )
        # #163：实时浅检错 + 最近一次深度检错多出来的项，一起进问题清单
        issues = self._issues_for_display(doc)
        self._cur_issues = issues
        # 每校验一次就同步一次实体列表行色，否则“问题栏已无问题、
        # 列表还高亮”会一直挂着。
        self._apply_validation_colors(issues)
        anim_sev, header_sev = {}, {}
        for sev, m, key in issues:
            if key:
                kind, k = key
                d = anim_sev if kind == "anim" else header_sev
                if d.get(k) != ERR:
                    d[k] = sev
        self.anim_list.blockSignals(True)
        self.anim_list.clear()
        for a in doc.anims:
            it = QListWidgetItem(a.name)
            sev = anim_sev.get(a.name.lower())
            if sev == ERR:
                it.setBackground(ERR_BG)
                it.setForeground(ERR_FG)
            elif sev == WARN:
                it.setBackground(WARN_BG)
                it.setForeground(WARN_FG)
            frames = a.frames()
            marks = ""
            if any(fr["attack"] and self._has_atk_box(fr["attack"][1])
                   for fr in frames):
                marks += "A"
            if any(fr.get("script") or fr.get("atcmd") for fr in frames):
                marks += "f"
            if anim_is_slam(a):
                marks += "S"
            it.setData(Qt.UserRole, marks)
            self.anim_list.addItem(it)
        if self.anim_idx is not None and 0 <= self.anim_idx < len(doc.anims):
            self.anim_list.setCurrentRow(self.anim_idx)
        self.anim_list.blockSignals(False)
        self.header_tree.clear()
        for idx, cmd, args in doc.header_entries():
            it = QTreeWidgetItem(self.header_tree, [cmd, " ".join(args)])
            it.setData(0, Qt.UserRole, idx)     # 文本里的行号，供跳转 / 判定用
            sev = header_sev.get(cmd.lower())
            if sev == ERR:
                it.setBackground(0, ERR_BG)
                it.setForeground(0, ERR_FG)
            elif sev == WARN:
                it.setBackground(0, WARN_BG)
                it.setForeground(0, WARN_FG)
        self._show_issues(issues)
        self._refresh_frame_ui()

    def current_anim(self):
        if self.doc is None or self.anim_idx is None:
            return None
        if 0 <= self.anim_idx < len(self.doc.anims):
            return self.doc.anims[self.anim_idx]
        return None

    def current_frame_info(self):
        a = self.current_anim()
        if a is None:
            return None
        frames = a.frames()
        if 0 <= self.frame_idx < len(frames):
            return frames[self.frame_idx]
        return None

    def anim_markers(self):
        out = {"jumpframe": [], "dropframe": [], "landframe": [],
               "sound": set(), "spawn": set()}
        a = self.current_anim()
        if a is None:
            return out
        # #165：全局配对结果由 EntityDoc 填在 a.script_flags；手工构造的
        # Anim 退回按本动画片段算一次。脚本内容一律不参与标记解析。
        # 编辑器增删过行（CmdField 会 insert / del a.lines）时长度会对不上，
        # 必须按当前片段重算，否则 flags[i] 直接抛 IndexError。
        flags = getattr(a, "script_flags", None)
        if flags is None or len(flags) != len(a.lines):
            flags = script_line_flags([ln.raw for ln in a.lines])
        for i, ln in enumerate(a.lines):
            if i < len(flags) and flags[i]:
                continue
            c, args = ln.cmd(), ln.args()
            if c in ("jumpframe", "dropframe", "landframe") and args:
                try:
                    out[c].append(int(float(args[0])))
                except ValueError:
                    pass
        for i, fr in enumerate(a.frames()):
            if any(c == "sound" for _, c, _ in fr["extras"]):
                out["sound"].add(i)
        out["spawn"] = spawn_index(a)
        return out

    # ---------------- 动画显示增强：位移 / 跳帧 / 生成物 ----------------
    def _sim_image(self, rel):
        """按帧路径取图（带缓存）；失败返回 None。"""
        if not rel or rel.lower() == "none":
            return None
        path = resolve_frame_path(self.root_dirs, rel)
        if not path:
            return None
        img = self._sim_imgs.get(path)
        if img is None:
            try:
                raw = iu.load(path)
                # OpenBOR：8 位图透明色 = 调色板第 1 个色（index 0）。
                # 判据是“第 1 个色有没有被设成透明”，见 image_utils.openbor_rgba
                img = iu.pil_to_qimage(iu.openbor_rgba(raw))
            except Exception:
                img = None
            self._sim_imgs[path] = img
            if len(self._sim_imgs) > 400:
                self._sim_imgs.clear()
        return img

    def entity_type(self, name):
        """按名字查实体 type（player / enemy / obstacle …）；查不到返回 ""。"""
        key = (name or "").lower()
        for i, ent in enumerate(self.entities):
            if (ent[0] or "").lower() == key:
                return (self._ent_type.get(i) or "").lower()
        return ""

    def _entity_doc(self, name):
        """按名字在已导入的实体里找 txt 并解析（带缓存）。"""
        if not name:
            return None
        key = (name or "").lower()
        if key in self._ext_docs:
            return self._ext_docs[key]
        doc = None
        for n, p, _ in self.entities:
            if (n or "").lower() == key and p:
                try:
                    doc = EntityDoc(p)
                except Exception:
                    doc = None
                break
        self._ext_docs[key] = doc
        return doc

    @staticmethod
    def _find_anim(doc, name):
        if doc is None or not name:
            return None
        key = (name or "").lower()
        for a in doc.anims:
            if a.name.lower() == key:
                return a
        for a in doc.anims:                     # 退而求其次：前缀匹配
            if a.name.lower().startswith(key):
                return a
        return None

    def _actor_pose(self, doc, anim_name, idx):
        """取“某个实体的某个动画第 idx 帧”的 (图, ox, oy)；没有就 None。"""
        if doc is None:
            return None
        a = self._find_anim(doc, anim_name)
        if a is None and anim_name:
            return None
        if a is None:
            a = doc.anims[0] if doc.anims else None
        if a is None:
            return None
        frames = a.frames()
        if not frames:
            return None
        fr = frames[idx % len(frames)]
        img = self._sim_image(fr["path"])
        if img is None:
            return None
        off = fr["offset"] or []
        try:
            ox = int(float(off[0])) if off else 0
            oy = int(float(off[1])) if len(off) > 1 else 0
        except (ValueError, IndexError):
            ox, oy = 0, 0
        return img, ox, oy

    def _spawn_pos(self, tk, fr, sp, fidx):
        """生成物在场景里的落点 (x, z)：主实体生成那一帧的 Offset 点 +
        当时的位移 + spawn 命令给的 x / z 偏移（y 是离地高度，往上减）。"""
        off = fr["offset"] or []
        try:
            ox = int(float(off[0])) if off else 0
            oy = int(float(off[1])) if len(off) > 1 else 0
        except (ValueError, IndexError):
            ox, oy = 0, 0
        mdx = mdz = 0.0
        if tk is not None and self._play_mode is not None:
            s = tk.at(fidx)
            mdx, mdz = s[0], s[1]
        return (ox + mdx + sp.get("x", 0.0),
                oy + mdz + sp.get("z", 0.0) - sp.get("y", 0.0))

    def _update_sim(self):
        """按当前帧刷新画布：位移 / 跳跃高度 / 生成物。

        拖动时间轴（没在播放）时只看当前帧：命中生成帧就标个位置 +
        半透明画生成物的 idle 首帧。播放时则完整模拟：该生成就生成、
        循环回到起点或停止播放就全部消失。
        """
        a = self.current_anim()
        fr = self.current_frame_info()
        if a is None or fr is None:
            self.canvas.set_motion(None)
            self.canvas.set_overlay([], [])
            return
        frames = a.frames()
        i = max(0, min(self.frame_idx, len(frames) - 1))
        playing = self._play_mode is not None
        if playing and getattr(self, "_play_track", None) is not None:
            # 播放中：用逐刻轨迹，位移 / 高度连续推进（不是一帧一帧跳）
            tk = self._play_track
            gtk = tk.frame_tick_start(i) + getattr(self, "_play_frame_elapsed", 0)
            dx, dz, dy = tk.at_tick(gtk)[:3]
        else:
            tk = MotionTrack(a, self._sim_gravity)
            dx, dz, dy = tk.at(i)[:3]
        # 播放**和**拖时间轴都显示位移：拖帧时也要能看到当前帧因为前面
        # 的 move / movea / movez / jumpframe 偏移到了哪里（含那条粗箭头）。
        self.canvas.set_motion((dx, dz, dy))
        spawns = spawn_frames(a)
        if not spawns:
            self.canvas.set_overlay([], [])
            return
        loop0 = self._loop_start() if self._play_mode == "loop" else 0
        ghosts, marks = [], []
        for f in sorted(spawns):
            if playing:
                if f > i or f < loop0:
                    continue
            elif f != i:
                continue
            sp_fr = frames[f] if f < len(frames) else fr
            for sp in spawns[f]:
                gx, gz = self._spawn_pos(tk, sp_fr, sp, f)
                marks.append((gx, gz, sp["name"]))
                doc = self._entity_doc(sp["name"])
                if doc is None:
                    continue
                # 播放中按帧推进它的 idle；只是拖到这一帧就只画第一帧
                step = max(0, i - f) if playing else 0
                pose = self._actor_pose(doc, "idle", step)
                if pose is None:
                    continue
                img, ox, oy = pose
                ghosts.append({"img": img, "ox": ox, "oy": oy,
                               "x": gx, "z": gz,
                               "alpha": 0.9 if playing else 0.5,
                               "label": sp["name"]})
        self.canvas.set_overlay(ghosts, marks)

    def _set_spins(self, spins, values, yellow=False):
        for s, v in zip(spins, values):
            s.setValue(v)
            s.setStyleSheet(YELLOW_BG if yellow else "")

    def _set_ctrl_enabled(self, on):
        """未选中动画 / 播放中：编辑区每个控件（含勾选框）逐个禁用/恢复。"""
        on = bool(on) and not self._editing_locked
        self.ctrl_scroll.setEnabled(on)
        root = self.ctrl_scroll.widget()
        if root is not None:
            for w in root.findChildren(QWidget):
                if w.isEnabled() != on:      # 只在状态变化时才改，减少抖动
                    w.setEnabled(on)
        for i in range(self.tbar.count()):
            w = self.tbar.itemAt(i).widget()
            if w is not None:
                w.setEnabled(on)

    # ---- 框线颜色 ----
    def _pick_bbox_color(self, c):
        self.bbox_color = QColor(c)
        self._save_pref("bbox_color", self.bbox_color.name())
        self.canvas.update()

    def _pick_attack_color(self, c):
        self.attack_color = QColor(c)
        self._save_pref("attack_color", self.attack_color.name())
        self.canvas.update()

    def _refresh_frame_ui(self):
        self._loading = True
        # 整段回写都放进临界区：期间所有“值变了”都不是用户改的，
        # 延时提交控件不许登记、不许提交（否则定时器一响就把同样的值
        # 写回文档，文本被规范化后就算一次修改）。
        refresh_begin()
        try:
            fr = self.current_frame_info()
            a = self.current_anim()
            has = fr is not None
            anim_ok = a is not None
            self._set_ctrl_enabled(anim_ok)
            n_frames = len(a.frames()) if a else 0
            # delay 同样有继承性：本帧没写、沿用前面帧的值 → 淡黄底
            delay_inherit = has and fr["delay"] is not None \
                and not fr["own"]["delay"]
            with blocked(self.sp_delay):
                self.sp_delay.setValue(
                    _to_int(fr["delay"][0]) if has and fr["delay"] else 0)
                self.sp_delay.setStyleSheet(YELLOW_BG if delay_inherit else "")
            off_inherit = has and fr["offset"] is not None \
                and not fr["own"]["offset"]
            self._set_spins([self.sp_ox, self.sp_oy],
                            [_to_int(fr["offset"][0]) if has and fr["offset"] else 0,
                             _to_int(fr["offset"][1]) if has and fr["offset"] else 0],
                            off_inherit)
            bb = [_to_int(v) for v in (fr["bbox"] or [])[:5]] if has else []
            bb += [0] * (5 - len(bb))
            bb_inherit = has and fr["bbox"] is not None and not fr["own"]["bbox"]
            self._set_spins(self.sp_bbox, bb, bb_inherit)
            _, ln = a.find_cmd("loop") if a else (None, None)
            # ln.args() 返回列表：这里必须强制得到 bool，否则 loop 行没有参数时
            # looping 会是一个空列表 []，setChecked([]) 直接抛 TypeError。
            looping = ln is not None and len(ln.args()) > 0 \
                and ln.args()[0] == "1"
            self.btn_loop.setChecked(looping)
            self.btn_loop.setText("loop ✔" if looping else "loop ❌")
            # loop 的参数是 `loop 1 {start} {end}`，但常有人只写 `loop` 或
            # `loop 1`：按索引取值前先补默认，别再用切片（空参数时切片
            # 只得到一个元素，largs[1] 直接 IndexError）。
            if ln:
                la = ln.args()
                loop_s = la[1] if len(la) > 1 else "0"
                loop_e = la[2] if len(la) > 2 else "0"
            else:
                loop_s = loop_e = "0"
            self.sp_loop_s.setValue(_to_int(loop_s))
            self.sp_loop_e.setValue(_to_int(loop_e))
            self.sp_loop_s.setEnabled(looping)
            self.sp_loop_e.setEnabled(looping)
            for f in self.anim_fields:
                _, ln = a.find_cmd(f.cmd) if a else (None, None)
                f.refresh(ln.args() if ln else None)
            ac, aa = (fr["attack"] if has and fr["attack"] else (None, None))
            special = ac if ac in SPECIAL_ATTACK_TYPES else None
            cleared = ac == "attack" and aa == ["0"]
            # 回写期间屏蔽信号：避免在滚轮事件里把下拉框索引改回去
            self.cmb_atk_special.blockSignals(True)
            self.cmb_atk_special.setCurrentText(special or "无")
            self.cmb_atk_special.blockSignals(False)
            with blocked(self.ck_atk_special):
                self.ck_atk_special.setChecked(special is not None)
            self.cmb_atk_special.setEnabled(special is not None)
            num = "".join(ch for ch in (ac or "") if ch.isdigit())
            self.sp_atk_no.setValue(int(num) if num else 1)
            self.sp_atk_no.setEnabled(special is None)
            self.ck_atk_kd.setEnabled(special != "blast")
            vals = (["0"] * 10 if cleared or aa is None
                    else (list(aa) + ["0"] * 10)[:10])
            atk_vals = [_to_int(v) for v in vals[:4]]
            atk_inherit = has and fr["attack"] is not None and not cleared \
                and not fr["own"]["attack"]
            self._set_spins(self.sp_atk, atk_vals, atk_inherit)
            self.sp_atk_dmg.setStyleSheet(YELLOW_BG if atk_inherit else "")
            self.sp_atk_z.setStyleSheet(YELLOW_BG if atk_inherit else "")
            try:
                self.sp_atk_dmg.setValue(float(vals[4]))
            except ValueError:
                self.sp_atk_dmg.setValue(0)
            self.ck_atk_kd.setChecked(_to_int(vals[5]) > 0)
            self.ck_atk_block.setChecked(_to_int(vals[6]) > 0)
            self.ck_atk_noflash.setChecked(_to_int(vals[7]) > 0)
            self.sp_atk_pause.setValue(_to_int(vals[8]))
            self.sp_atk_z.setValue(_to_int(vals[9]))
            dm_map = (fr.get("dm") or {}) if has else {}
            legacy = "" in dm_map              # "" 键 = 一整行 10 个整数
            self._dm_new = not legacy          # 检测到老写法才切成老写法
            self._dm_mode_look()
            self.ck_nodm.setChecked(bool(has and fr["nodm"]))
            _dmwarns = []
            # 回写期间屏蔽信号：不然延时提交控件会把回写的值记成
            # “用户改值”，定时器一响就写回文档（“没动过却提示未保存”）
            with blocked(*self._dm_widgets, *self._dm_leg_widgets):
                if legacy:
                    self._dm_fill_legacy(
                        (fr["drawmethod"] or []) if has else [], _dmwarns)
                else:
                    self._dm_fill_new(dm_map, _dmwarns)
            self.lbl_dm_warn.setText(
                "⚠ " + "；".join(_dmwarns[:3]) if _dmwarns else "")
            self._dm_sync_enable()
            for cmd, (ck, spins) in self._jf_rows.items():
                _, ln = a.find_cmd(cmd) if a else (None, None)
                args = (ln.args() + ["0"] * len(spins))[:len(spins)] if ln \
                    else ["0"] * len(spins)
                # 回写期间屏蔽信号：否则 setValue / setChecked 会被延时提交
                # 控件记成“待提交”，定时器一响就把同样的值写回文档并置脏，
                # 表现为“什么都没改却提示未保存”。
                with blocked(ck, *spins):
                    ck.setChecked(ln is not None)
                    spins[0].setRange(0, max(0, n_frames))
                    for s, v in zip(spins, args):
                        s.setValue(_to_int(v))
                        s.setEnabled(ln is not None)
            extras = {}
            if fr:
                for _, c, args in fr["extras"]:
                    extras[c] = args
            for f in self.frame_fields + self.atk_fields:
                if f.frame_level:
                    # 帧级附加命令（move / movea / movez …）和 delay 一样
                    # 会往后继承：本帧没写但前面帧写了 → 刷淡黄底
                    allv = fr["extras_all"] if fr else {}
                    own = fr["extras_own"] if fr else set()
                    f.refresh(allv.get(f.cmd),
                              inherit=f.cmd in allv and f.cmd not in own)
                else:
                    f.refresh(extras.get(f.cmd))
        finally:
            refresh_end()
            self._loading = False
        if fr:
            rel = fr["path"]
            resolved = resolve_frame_path(self.root_dirs, rel) \
                if rel.lower() != "none" else None
            self.canvas.show_frame(rel, resolved)
        else:
            self.canvas.show_frame(None, None)
        self.timeline.ensure_visible(self.frame_idx)
        self.timeline.set_attack_enabled(anim_has_attack(a))
        self.timeline.update()
        slam = bool(a is not None and anim_is_slam(a))
        self.btn_slam.setEnabled(slam)

    def _on_anim_selected(self, row):
        if self.doc is None or row < 0:
            return
        if self._text_mode:
            # 文本模式：只把光标跳到对应 anim 行并闪烁提示
            it = self.anim_list.item(row)
            if it is None:
                return
            self.anim_idx = row
            line = it.data(Qt.UserRole + 1)
            if line is not None:
                self.txt_edit.flash_line(int(line))
            return
        self._undo_seal()          # 切换动画本身不进撤销栈，只给上一段封口
        self.stop_play()
        self.anim_idx = row
        self.frame_idx = 0
        self.canvas.clear_pending()
        self._refresh_frame_ui()
        a = self.current_anim()
        if a is not None:
            self._flash_anim_line(a.name)

    # ---- 文本模式：点击 Header 字段跳到对应行 ----
    def _on_header_item_activated(self):
        if self._mode == self.MODE_ANIM:
            return
        it = self.header_tree.currentItem()
        if it is None:
            return
        line = it.data(0, Qt.UserRole)
        if line is not None:
            self.txt_edit.flash_line(int(line), focus=not self._cmp_mode)

    def _on_txt_changed(self):
        if self._mode == self.MODE_ANIM:
            return
        self.lbl_txt_dirty.setText("● 未保存" if self._txt_modified() else "")
        # 列表重建 O(N)：防抖，停止输入 250ms 后才重扫一次
        self._txt_scan_timer.start()
        # 文本 / 对照模式：改动防抖后同步回文档（进同一个撤销栈）
        self._txt_sync_timer.start()

    def set_frame_idx(self, i):
        self.frame_idx = i
        self._refresh_frame_ui()
        self._update_sim()

    # ---------------- 脏标记：一律真的比对文本 ----------------
    @property
    def dirty(self):
        """当前实体是否真有未保存修改：把文档重新序列化，与上次装载 / 存盘
        时留下的快照逐字符比对。

        绝不能只用一个布尔开关 —— 刷新界面回写控件时也会把它点成 True，
        于是鼠标在实体列表上划一下都弹“未保存”确认。凡是要弹窗的地方都
        读这个属性，读到的一定是“确实改了”。
        """
        if self.doc is None:
            return False
        try:
            return self.doc.to_text() != self._saved_text
        except Exception:
            return False

    @dirty.setter
    def dirty(self, on):
        """False = 把当前文档文本立为新基准（装载 / 存盘 / 撤销栈作废时）。
        True 只是写法上的兼容：真实结果仍由 getter 逐字符比对决定。"""
        if not on:
            self._saved_text = self.doc.to_text() if self.doc is not None else ""

    def _mark_dirty(self):
        """所有文档改动的统一出口：先真的比对一次，确实变了才标脏、
        记撤销点、同步对照模式。界面回写控件同样会走到这里，靠这一步
        把“什么都没改”挡回去。"""
        if not self.dirty:              # 属性：真的比对，不是布尔开关
            return
        self.lbl_dirty.setText("● 未保存")
        if self._text_mode:
            self.lbl_txt_dirty.setText("")
        self._undo_touch()
        self._sync_compare()

    # ---------------- 低层编辑 ----------------
    _NUMERIC_PROPS = {"delay", "offset", "bbox"}

    @staticmethod
    def _same_eff(eff, args):
        """生效值（含继承）与新参数数值上是否一致（忽略尾随 0 补齐）。"""
        try:
            a = [float(x) for x in (eff or ["0"])]
            b = [float(x) for x in (args or ["0"])]
        except (ValueError, TypeError):
            return False
        n = max(len(a), len(b))
        a += [0.0] * (n - len(a))
        b += [0.0] * (n - len(b))
        return all(abs(x - y) < 1e-9 for x, y in zip(a, b))

    def _set_frame_prop(self, cmdname, args):
        a = self.current_anim()
        fr = self.current_frame_info()
        if a is None or fr is None or not self._guard_edit(silent=True):
            return False
        # 数值型字段：和当前“生效值”比（含继承），没变就不落文本
        if cmdname in self._NUMERIC_PROPS:
            eff = fr.get(cmdname)
            if (eff is None or isinstance(eff, list)) \
                    and self._same_eff(eff, args):
                return True
        fi = fr["line_idx"]
        prev = -1
        for i in range(fi - 1, -1, -1):
            if a.lines[i].cmd() == "frame":
                prev = i
                break
        for i in range(fi - 1, prev, -1):
            if a.lines[i].cmd() == cmdname:
                if a.lines[i].args() == list(args):
                    return True          # 值和之前完全一样，不动
                # in_anim=True：按“一键优化”的规范重排制表符与空格
                a.lines[i].set_args(cmdname, args, in_anim=True)
                self._mark_dirty()
                return True
        a.lines.insert(fi, Line(canon_line(cmdname, args, in_anim=True)))
        self._mark_dirty()
        return True

    def _del_frame_cmd(self, cmdname):
        a = self.current_anim()
        fr = self.current_frame_info()
        if a is None or fr is None or not self._guard_edit(silent=True):
            return
        fi = fr["line_idx"]
        prev = -1
        for i in range(fi - 1, -1, -1):
            if a.lines[i].cmd() == "frame":
                prev = i
                break
        for i in range(fi - 1, prev, -1):
            if a.lines[i].cmd() == cmdname:
                del a.lines[i]
                self._mark_dirty()
                return

    def _set_anim_cmd(self, cmd, args):
        a = self.current_anim()
        if a is None or not self._guard_edit(silent=True):
            return
        idx, ln = a.find_cmd(cmd)
        if ln is not None:
            if args is None:
                del a.lines[idx]
            elif ln.args() == list(args):
                return                    # 值和之前完全一样，不动
            else:
                ln.set_args(cmd, args, in_anim=True)
        elif args is not None:
            a.lines.insert(0, Line(canon_line(cmd, args, in_anim=True)))
        self._mark_dirty()

    # ---------------- 字段应用 ----------------
    def apply_offset(self, x, y):
        if self._set_frame_prop("offset", [str(x), str(y)]):
            self._refresh_frame_ui()

    def apply_pending_offset(self):
        if self.canvas._point is None or not self._guard_edit():
            return
        x, y = self.canvas._point
        if self._set_frame_prop("offset", [str(x), str(y)]):
            self.canvas.clear_pending()
            self._refresh_frame_ui()

    def apply_pending_bbox(self):
        if self.canvas._rect is None or not self._guard_edit():
            return
        x, y, w, h = self.canvas._rect
        z = self.sp_bbox[4].value()
        if self._set_frame_prop("bbox", [str(x), str(y), str(w), str(h), str(z)]):
            self.canvas.clear_pending()
            self._refresh_frame_ui()

    def apply_pending_attack(self):
        if self.canvas._rect is None or not self._guard_edit():
            return
        x, y, w, h = self.canvas._rect
        for s, v in zip(self.sp_atk, (x, y, w, h)):
            s.setValue(v)
        self._write_attack()
        self.canvas.clear_pending()

    def _offset_changed(self):
        if self._loading or not self.current_frame_info():
            return
        self.apply_offset(self.sp_ox.value(), self.sp_oy.value())

    def _delay_changed(self):
        if self._loading or not self.current_frame_info():
            return
        if self._set_frame_prop("delay", [str(self.sp_delay.value())]):
            self._refresh_frame_ui()

    def _bbox_changed(self):
        if self._loading or not self.current_frame_info():
            return
        vals = [str(s.value()) for s in self.sp_bbox]
        if self._set_frame_prop("bbox", vals):
            self._refresh_frame_ui()

    def _attack_changed(self):
        if self._loading:
            return
        self._write_attack()

    def _atk_special_toggled(self, _state=None):
        """勾选框一变就立刻生效：勾上用下拉框里的类型，取消则回普通 attack{#}。"""
        if self._loading:
            return
        on = self.ck_atk_special.isChecked()
        self.cmb_atk_special.setEnabled(on)
        self.sp_atk_no.setEnabled(not on)
        # 刚勾上却还没挑类型：直接给第一项，免得勾了半天没变化
        if on and self.cmb_atk_special.currentText() in ("无", "", None) \
                and self.cmb_atk_special.count() > 1:
            self.cmb_atk_special.setCurrentIndex(1)
        self._write_attack()

    @staticmethod
    def _all_zero(args):
        try:
            return all(abs(float(x)) < 1e-9 for x in (args or []))
        except (ValueError, TypeError):
            return False

    def _set_frame_attack(self, cmd, args):
        """写本帧的攻击框：整个 attack 家族**只保留一行**。

        改类型（attack# → blast，或 blast → freeze）时是把原来那一行
        **换掉**，而不是在下面再加一行——同一个帧只能有一种攻击框。
        """
        a = self.current_anim()
        fr = self.current_frame_info()
        if a is None or fr is None or not self._guard_edit(silent=True):
            return False
        # 和控件当前显示（=生效值，含继承）比：没变就不落文本
        eff = fr.get("attack")
        new_zero = self._all_zero(args)
        if eff is None:
            if new_zero:
                return True          # 本来就没有攻击框，全 0 等于没改
        elif new_zero and self._all_zero(eff[1]):
            return True              # 攻击框本来就等于“没有攻击”（全 0/attack 0）
        elif eff[0] == cmd.lower() and self._same_eff(eff[1], args):
            return True
        fi = fr["line_idx"]
        prev = -1
        for i in range(fi - 1, -1, -1):
            if a.lines[i].cmd() == "frame":
                prev = i
                break
        hits = [i for i in range(fi - 1, prev, -1)
                if a.lines[i].cmd().startswith("attack")
                or a.lines[i].cmd() in SPECIAL_ATTACK_TYPES]
        if hits:
            if len(hits) == 1 and a.lines[hits[0]].cmd() == cmd.lower() \
                    and a.lines[hits[0]].args() == list(args):
                return True            # 值和之前完全一样，不动
            # 第一行改写成新命令，其余同族的删掉
            a.lines[hits[0]].set_args(cmd, args, in_anim=True)
            for i in hits[1:]:
                del a.lines[i]
        else:
            a.lines.insert(fi, Line(canon_line(cmd, args, in_anim=True)))
        self._mark_dirty()
        return True

    def _write_attack(self):
        if not self.current_frame_info():
            return
        sp = self.cmb_atk_special.currentText() \
            if self.ck_atk_special.isChecked() else "无"
        cmd = sp if sp != "无" else f"attack{self.sp_atk_no.value()}"
        x, y, w, h = [str(s.value()) for s in self.sp_atk]
        dmg = f"{self.sp_atk_dmg.value():g}"
        kd = "1" if self.ck_atk_kd.isChecked() else "0"
        blk = "1" if self.ck_atk_block.isChecked() else "0"
        nfl = "1" if self.ck_atk_noflash.isChecked() else "0"
        pause = str(self.sp_atk_pause.value())
        z = str(self.sp_atk_z.value())
        if cmd == "blast":
            args = [x, y, w, h, dmg, blk, nfl, pause, z]
        else:
            args = [x, y, w, h, dmg, kd, blk, nfl, pause, z]
        if self._set_frame_attack(cmd, args):
            self._refresh_frame_ui()

    def clear_attack(self):
        if self._set_frame_prop("attack", ["0"]):
            self._refresh_frame_ui()

    def inherit_attack(self):
        """删除本帧的 attack 类命令行，使其继承前一帧的攻击框。"""
        a = self.current_anim()
        fr = self.current_frame_info()
        if a is None or fr is None:
            return
        s, e = self._frame_block(a, fr)
        for i in range(e - 1, s - 1, -1):
            c = a.lines[i].cmd()
            if c.startswith("attack") or c in SPECIAL_ATTACK_TYPES:
                del a.lines[i]
                self._mark_dirty()
                self._refresh_frame_ui()
                return

    def clear_bbox(self):
        if self._set_frame_prop("bbox", ["0", "0", "0", "0", "0"]):
            self._refresh_frame_ui()

    def inherit_bbox(self):
        self._del_frame_cmd("bbox")
        self._mark_dirty()
        self._refresh_frame_ui()

    # ---- BBox / Attack 复制 · 粘贴（无内容时静默不操作）----
    def copy_bbox(self):
        if not self.current_frame_info():
            return
        self._bbox_clip = [str(s.value()) for s in self.sp_bbox]

    def paste_bbox(self):
        if not self.current_frame_info() or not self._bbox_clip:
            return
        for s, v in zip(self.sp_bbox, self._bbox_clip):
            s.setValue(_to_int(v))
        self._bbox_changed()

    def copy_attack(self):
        if not self.current_frame_info():
            return
        self._atk_clip = {
            "special": self.cmb_atk_special.currentText(),
            "no": self.sp_atk_no.value(),
            "xywh": [s.value() for s in self.sp_atk],
            "dmg": self.sp_atk_dmg.value(),
            "kd": self.ck_atk_kd.isChecked(),
            "blk": self.ck_atk_block.isChecked(),
            "nfl": self.ck_atk_noflash.isChecked(),
            "pause": self.sp_atk_pause.value(),
            "z": self.sp_atk_z.value(),
        }

    def paste_attack(self):
        if not self.current_frame_info() or not self._atk_clip:
            return
        c = self._atk_clip
        self.cmb_atk_special.blockSignals(True)
        self.cmb_atk_special.setCurrentText(c.get("special", "无"))
        self.cmb_atk_special.blockSignals(False)
        sp = c.get("special", "无")
        with blocked(self.ck_atk_special):
            self.ck_atk_special.setChecked(sp not in ("无", "", None))
        self.cmb_atk_special.setEnabled(sp not in ("无", "", None))
        self.sp_atk_no.setEnabled(sp in ("无", "", None))
        self.sp_atk_no.setValue(c.get("no", 1))
        for s, v in zip(self.sp_atk, c.get("xywh", [0, 0, 0, 0])):
            s.setValue(v)
        self.sp_atk_dmg.setValue(c.get("dmg", 0))
        self.ck_atk_kd.setChecked(c.get("kd", False))
        self.ck_atk_block.setChecked(c.get("blk", False))
        self.ck_atk_noflash.setChecked(c.get("nfl", False))
        self.sp_atk_pause.setValue(c.get("pause", 0))
        self.sp_atk_z.setValue(c.get("z", 0))
        self._write_attack()

    def _nodm_changed(self):
        if self._loading:
            return
        if self.ck_nodm.isChecked():
            if self._set_frame_prop("nodrawmethod", []):
                self._refresh_frame_ui()
        else:
            self._del_frame_cmd("nodrawmethod")
            self._mark_dirty()
            self._refresh_frame_ui()

    def _dm_changed(self, from_toggle=False):
        """控件值变了。from_toggle=True 表示是**启用框被勾上**触发的：
        这时即使值还是默认也照写一行（否则一勾就被刷新取消掉，
        勾选框永远勾不上）；值编辑触发时默认值不写，免得文件里
        出一堆“等于没设”的行。"""
        if self._loading or not self.current_frame_info():
            return
        if self.ck_nodm.isChecked():
            return
        if not self._dm_new:
            # 老写法：一整行 10 个整数（scale / shiftx 以 256 为 100%）
            if self._replace_frame_dm([("", self._dm_legacy_args())]):
                self._refresh_frame_ui()
            return
        # 新写法：一行一个子命令；只重写 GUI 管得着的那些，
        # GUI 之外的子命令行原样保留在原处
        if self._replace_frame_dm(
                self._dm_new_lines(skip_defaults=not from_toggle),
                only_subs=self._DM_GUI_SUBS):
            self._refresh_frame_ui()

    # ---------------- DrawMethod 子命令面板：读 / 写 ----------------
    @staticmethod
    def _to_f(v, d=0.0):
        try:
            return float(v)
        except (ValueError, TypeError):
            return d

    def _dm_fill_new(self, dm_map, warns):
        """新写法 → 控件：按子命令逐行回填，超范围值夹取并记警告。"""
        for sub in self._dm_rows:
            vals = dm_map.get(sub)
            from_clip = False
            if vals is None and sub in ("clipx", "clipy", "clipw", "cliph"):
                # clip 和 clipx/y/w/h 是同一件事的两种写法：
                # 文件里只有 clip 时也把分量框填上（写回时仍各归各），
                # 但不勾选这四个分量（它们不是独立启用的子命令）。
                c = dm_map.get("clip")
                if c and len(c) == 4:
                    vals = [c[{"clipx": 0, "clipy": 1,
                               "clipw": 2, "cliph": 3}[sub]]]
                    from_clip = True
            self._dm_set_row(sub, vals, warns, check=not from_clip)

    def _dm_fill_legacy(self, dm, warns):
        """老写法（10 个整数）→ 老写法控件页；scale / shiftx 按 256=100% 换算。

        超出控件合法范围的值被夹取并记进 warns（保存时会被改写成夹取值）。
        """
        a = [str(x) for x in (dm or [])] + ["0"] * 10

        def set_num(key, raw, lo, hi, div=1.0):
            want = self._to_f(raw) / div
            v = max(lo, min(hi, want))
            if abs(v - want) > 1e-9:
                warns.append("%s %g 超出 %g~%g（按 %g 显示）"
                             % (key, want, lo, hi, v))
            self._dm_leg[key].setValue(v)

        set_num("scale_x", a[0], -8.0, 8.0, div=256.0)
        set_num("scale_y", a[1], -8.0, 8.0, div=256.0)
        self._dm_leg["flipx"].setChecked(bool(_to_int(a[2])))
        self._dm_leg["flipy"].setChecked(bool(_to_int(a[3])))
        set_num("shiftx", a[4], -8.0, 8.0, div=256.0)
        al = _to_int(a[5])
        if not 0 <= al <= 6:
            warns.append("alpha %d 超出 0~6（按 0 显示）" % al)
            al = 0
        self._dm_leg["alpha"].setCurrentIndex(al)
        set_num("remap", a[6], 0, 255)
        set_num("fillcolor", a[7], 0, 255)
        set_num("rotate", a[8], 0, 359)
        self._dm_leg["fliprotate"].setChecked(bool(_to_int(a[9])))

    @staticmethod
    def _dm_map_from_legacy(dm):
        """老写法 10 个整数 → 新写法的 dm_map（用于切换写法时搬值）。"""
        a = [str(x) for x in (dm or [])] + ["0"] * 10
        m = {}
        sx, sy = _to_int(a[0]) / 256.0, _to_int(a[1]) / 256.0
        if abs(sx - 1.0) > 1e-9 or abs(sy - 1.0) > 1e-9:
            m["scale"] = ["%g" % sx, "%g" % sy]
        if _to_int(a[2]):
            m["flipx"] = ["1"]
        if _to_int(a[3]):
            m["flipy"] = ["1"]
        sh = _to_int(a[4]) / 256.0
        if abs(sh) > 1e-9:
            m["shiftx"] = ["%g" % sh]
        if _to_int(a[5]):
            m["alpha"] = [str(_to_int(a[5]))]
        if _to_int(a[6]):
            m["remap"] = [str(_to_int(a[6]))]
        if _to_int(a[7]):
            m["fillcolor"] = [str(_to_int(a[7]))]
        rot = _to_int(a[8]) % 360
        if rot:
            m["rotate"] = [str(rot)]
        if _to_int(a[9]):
            m["fliprotate"] = ["1"]
        return m

    def _dm_set_row(self, sub, vals, warns, div=1.0, check=True):
        """把控件设成文件里的值（div=256 时整数换算成倍数显示）。

        vals=None → 取消启用并显示默认值；超出控件合法范围的值被
        夹取并记进 warns（保存时这行会被改写成夹取后的值）。
        check=False → 只回填数值、不勾选启用框（用于 clip 整体写法回填分量）。
        """
        ck, ctrls = self._dm_rows[sub]
        kind = self._DM_SPEC[sub][0]
        if kind == "chk":
            ck.setChecked(bool(vals) and _to_int(vals[0]) == 1)
            return
        ck.setChecked(vals is not None and check)
        if vals is None:
            if kind == "combo":
                ctrls[0].setCurrentIndex(0)
                return
            if kind == "color":
                ctrls[0].setText("")
                return
            dvs = self._DM_DEFVALS.get(sub, ("0",) * len(ctrls))
            for k, e in enumerate(ctrls):
                e.setValue(self._to_f(dvs[k]) if k < len(dvs) else 0.0)
            return
        if kind == "combo":
            v = _to_int(vals[0]) if vals else 0
            lo, hi = (0, 6) if sub == "alpha" else (1, 6)
            if not (lo <= v <= hi):
                warns.append("%s %d 超出 %d~%d（按 %d 显示）"
                             % (sub, v, lo, hi, lo))
                v = lo
            ctrls[0].setCurrentIndex(max(0, v - lo))
            return
        if kind == "color":
            ctrls[0].setText(str(vals[0]).strip() if vals else "")
            self._dm_color_check(ctrls[0])
            return
        lo, hi = self._DM_SPEC[sub][1], self._DM_SPEC[sub][2]
        dvs = self._DM_DEFVALS.get(sub, ("0",) * len(ctrls))
        for k, e in enumerate(ctrls):
            if k < len(vals) and str(vals[k]).strip():
                want = self._to_f(vals[k]) / div
            else:
                want = self._to_f(dvs[k]) if k < len(dvs) else 0.0
            v = max(lo, min(hi, want))
            if abs(v - want) > 1e-9:
                warns.append("%s %g 超出 %g~%g（按 %g 显示）"
                             % (sub, want, lo, hi, v))
            e.setValue(v)

    def _dm_row_values(self, sub):
        """控件当前值（字符串参数表）；没启用 / 非法值 → None。"""
        ck, ctrls = self._dm_rows[sub]
        kind = self._DM_SPEC[sub][0]
        if kind == "chk":
            return ["1"] if ck.isChecked() else None
        if not ck.isChecked():
            return None
        if kind == "combo":
            lo = 0 if sub == "alpha" else 1
            return [str(lo + ctrls[0].currentIndex())]
        if kind == "color":
            t = ctrls[0].text().strip()
            if not t or not self._dm_color_ok(t):
                return None
            return [t]
        return ["%g" % e.value() for e in ctrls]

    # 写出的行序（和面板上的排列一致）
    _DM_ROWS_ORDER = tuple(d[0] for d in _DM_DEFS)

    def _dm_new_lines(self, skip_defaults=True):
        """按当前控件生成新写法 drawmethod 行 [(子命令, 参数)]。

        skip_defaults=True（值编辑触发）时，值等于默认（scale 1 /
        rotate 0 …）的行不写；False（启用框勾上触发）时照写，
        保住刚勾上的启用状态。
        """
        lines = []
        for sub in self._DM_ROWS_ORDER:
            vals = self._dm_row_values(sub)
            if vals is None:
                continue
            if skip_defaults and tuple(vals) == self._DM_SKIP_WHEN.get(sub):
                continue
            lines.append((sub, vals))
        return lines

    def _dm_val(self, sub, k=0):
        """数值控件的当前值；没启用返回 None。"""
        ck, ctrls = self._dm_rows[sub]
        if not ck.isChecked() or k >= len(ctrls):
            return None
        return ctrls[k].value()

    def _dm_legacy_args(self):
        """按老写法控件页生成 10 个整数（scale / shiftx 以 256=100%）。"""
        sx = self._dm_leg["scale_x"].value()
        sy = self._dm_leg["scale_y"].value()
        sh = self._dm_leg["shiftx"].value()
        alpha = self._dm_leg["alpha"].currentIndex()
        remap = int(self._dm_leg["remap"].value())
        fill = int(self._dm_leg["fillcolor"].value())
        rot = int(self._dm_leg["rotate"].value()) % 360
        return [str(int(round(sx * 256))), str(int(round(sy * 256))),
                "1" if self._dm_leg["flipx"].isChecked() else "0",
                "1" if self._dm_leg["flipy"].isChecked() else "0",
                str(int(round(sh * 256))),
                str(alpha), str(remap), str(fill), str(rot),
                "1" if self._dm_leg["fliprotate"].isChecked() else "0"]

    def _dm_args_from_new_widgets(self):
        """按子命令控件页折算出老写法的 10 个整数（切换写法时搬值用）。"""
        sx = self._dm_val("scale", 0)
        sy = self._dm_val("scale", 1)
        if sx is None:
            sx = 1.0
        if sy is None:
            sy = 1.0
        sxv = self._dm_val("scalex")
        syv = self._dm_val("scaley")
        if sxv is not None:
            sx = sxv
        if syv is not None:
            sy = syv
        sh = self._dm_val("shiftx") or 0.0
        ck_al, al_ctrl = self._dm_rows["alpha"]
        alpha = al_ctrl[0].currentIndex() if ck_al.isChecked() else 0
        remap = int(self._dm_val("remap") or 0)
        ck_fc, fc_ctrl = self._dm_rows["fillcolor"]
        fill = 0
        if ck_fc.isChecked() and self._dm_color_ok(fc_ctrl[0].text()):
            fill = _to_int(fc_ctrl[0].text())
        rot = int(self._dm_val("rotate") or 0) % 360
        return [str(int(round(sx * 256))), str(int(round(sy * 256))),
                "1" if self._dm_rows["flipx"][0].isChecked() else "0",
                "1" if self._dm_rows["flipy"][0].isChecked() else "0",
                str(int(round(sh * 256))),
                str(alpha), str(remap), str(fill), str(rot),
                "1" if self._dm_rows["fliprotate"][0].isChecked() else "0"]

    def _dm_block_lines(self):
        """当前帧块内的 drawmethod 行下标（按文件顺序）。"""
        a = self.current_anim()
        fr = self.current_frame_info()
        if a is None or fr is None:
            return []
        fi = fr["line_idx"]
        prev = -1
        for i in range(fi - 1, -1, -1):
            if a.lines[i].cmd() == "frame":
                prev = i
                break
        return [i for i in range(prev + 1, fi)
                if a.lines[i].cmd() == "drawmethod"]

    def _replace_frame_dm(self, pairs, only_subs=None):
        """重写当前帧块内的 drawmethod 行为 pairs [(""=老写法/子命令, 参数)]。

        only_subs=None：块里**所有** drawmethod 行都删掉重写（切换写法用，
        已在 _dm_mode_clicked 里弹过覆盖确认）；给了就只删这些子命令的行，
        fillcolor / tint 等 GUI 之外的行原样留在原处。
        """
        a = self.current_anim()
        fr = self.current_frame_info()
        if a is None or fr is None or not self._guard_edit(silent=True):
            return False
        fi = fr["line_idx"]
        prev = -1
        for i in range(fi - 1, -1, -1):
            if a.lines[i].cmd() == "frame":
                prev = i
                break
        for i in range(fi - 1, prev, -1):          # 倒序删，行号不乱
            ln = a.lines[i]
            if ln.cmd() != "drawmethod":
                continue
            sub = dm_sub_cmd(ln.args())
            if only_subs is not None and sub and sub not in only_subs:
                continue                            # GUI 不管的子命令：保留
            del a.lines[i]
            fi -= 1
        for sub, args in pairs:                    # 插在 frame 行之前
            full = list(args) if not sub else [sub] + list(args)
            a.lines.insert(fi, Line(canon_line("drawmethod", full,
                                               in_anim=True)))
            fi += 1
        self._mark_dirty()
        return True

    def _dm_mode_look(self):
        self.btn_dm_mode.setText("写法：子命令" if self._dm_new
                                 else "写法：传统模式")
        # 两套控件只显示当前写法的那一套
        self._dm_stack.setCurrentIndex(0 if self._dm_new else 1)
        # QStackedWidget 的 sizeHint 恒取各页最大值（StackOne 管不到它），
        # 直接把最大高度压成当前页的高度：传统模式只有一行，组随之变矮
        h = self._dm_stack.currentWidget().sizeHint().height()
        if h > 0:
            self._dm_stack.setMaximumHeight(h + 2)
        self._dm_stack.updateGeometry()

    def _dm_mode_clicked(self):
        """切换 drawmethod 写法；本帧已有另一种写法时先确认覆盖。"""
        if self._loading:
            return
        want_new = not self._dm_new
        a = self.current_anim()
        own = self._dm_block_lines()
        if a is not None and own:
            has_new = any(dm_sub_cmd(a.lines[i].args()) for i in own)
            has_leg = any(not dm_sub_cmd(a.lines[i].args()) for i in own)
            # 已有**另一种**写法的行才提示（无论多少行）
            if (want_new and has_leg) or (not want_new and has_new):
                r = QMessageBox.question(
                    self, "切换 drawmethod 写法",
                    f"本帧已有{'传统模式（一整行数）' if has_leg else '子命令'}"
                    f"写法的 drawmethod，共 {len(own)} 行。\n\n"
                    f"切换后这些行会被**删除**，并按"
                    f"{'子命令' if want_new else '传统模式'}写法重写当前设置。\n"
                    f"是否继续？")
                if r != QMessageBox.Yes:
                    return
        # 把当前那套控件的值搬到目标控件页：两套控件互不相同，
        # 切换后屏幕上的设置要保持不变（涉及覆盖时上面已确认过）
        if want_new:
            m = self._dm_map_from_legacy(self._dm_legacy_args())
            with blocked(*self._dm_widgets):
                self._dm_fill_new(m, [])
        else:
            args = self._dm_args_from_new_widgets()
            with blocked(*self._dm_leg_widgets):
                self._dm_fill_legacy(args, [])
        self._dm_new = want_new
        self._dm_mode_look()
        if own:
            # 确认过覆盖了：把当前设置按新写法重写（旧行全删）
            if want_new:
                self._replace_frame_dm(self._dm_new_lines())
            else:
                self._replace_frame_dm([("", self._dm_legacy_args())])
            self._refresh_frame_ui()

    def _frame_cmd_changed(self):
        if self._loading:
            return
        for cmd, (ck, spins) in self._jf_rows.items():
            args = [str(s.value()) for s in spins] if ck.isChecked() else None
            self._set_anim_cmd(cmd, args)
        self.timeline.update()

    def _loop_toggled(self, checked):
        if self._loading:
            return
        self.btn_loop.setText("loop ✔" if checked else "loop ❌")
        self.sp_loop_s.setEnabled(checked)
        self.sp_loop_e.setEnabled(checked)
        a = self.current_anim()
        if a is None:
            return
        if checked:
            self._set_anim_cmd("loop", ["1", str(self.sp_loop_s.value()),
                                        str(self.sp_loop_e.value())])
        else:
            _, ln = a.find_cmd("loop")
            if ln is not None:
                largs = (ln.args() + ["0", "0"])[1:3]
                self._set_anim_cmd("loop", ["0", largs[0], largs[1]])
        self._refresh_frame_ui()

    def _loop_param_changed(self):
        if self._loading or not self.btn_loop.isChecked():
            return
        n = self.anim_frame_count()
        if n is not None:
            for w in (self.sp_loop_s, self.sp_loop_e):
                if w.value() > n:
                    QMessageBox.warning(
                        self, "帧号超出范围",
                        f"帧号 {w.value()} 超出总帧数 {n}，已拒绝。")
                    w.revert()
                    return
        self._set_anim_cmd("loop", ["1", str(self.sp_loop_s.value()),
                                    str(self.sp_loop_e.value())])
        self._refresh_frame_ui()

    def anim_frame_count(self):
        a = self.current_anim()
        return len(a.frames()) if a else None

    def _rel_path(self, path, keep_ext=False):
        rel = None
        for root in self.root_dirs:
            try:
                r = os.path.relpath(path, root)
                if not r.startswith(".."):
                    rel = r
                    break
            except ValueError:
                continue
        if rel is None:
            rel = path
        if not keep_ext:
            rel = os.path.splitext(rel)[0]
        return rel.replace(os.sep, "/")

    # ---------------- 帧操作 ----------------
    def _img_dir(self):
        """图片选择框的起始目录：记住上次（最近的一次）在哪选的，
        没有记忆才退回 data 目录。"""
        d = self._last_img_dir
        if d and os.path.isdir(d):
            return d
        return self.data_dir or ""

    def _remember_img_dir(self, path):
        self._last_img_dir = os.path.dirname(os.path.abspath(path))
        self._save_pref("last_img_dir", self._last_img_dir)

    def _frame_block(self, a, frame_entry):
        fi = frame_entry["line_idx"]
        prev = -1
        for i in range(fi - 1, -1, -1):
            if a.lines[i].cmd() == "frame":
                prev = i
                break
        return prev + 1, fi

    def add_frame(self):
        """添加帧：可以多选图片，每张图按选择顺序插在当前帧后面。"""
        a = self.current_anim()
        if a is None or not self._guard_edit():
            return
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择帧图片（可多选）", self._img_dir(),
            "图片 (*.gif *.bmp *.pcx *.png)")
        if not paths:
            return
        self._remember_img_dir(paths[-1])
        frames = a.frames()
        ins = (self._frame_block(a, frames[self.frame_idx])[1] + 1
               if frames else len(a.lines))
        for k, p in enumerate(paths):
            a.lines.insert(ins + k, Line(canon_line("frame",
                                                    [self._rel_path(p)],
                                                    True)))
        self._mark_dirty()
        n = len(a.frames())
        self.frame_idx = min(
            (self.frame_idx + len(paths) if frames else len(paths) - 1),
            max(0, n - 1))
        self._refresh_frame_ui()

    def del_frame(self):
        a = self.current_anim()
        fr = self.current_frame_info()
        if a is None or fr is None or not self._guard_edit():
            return
        del a.lines[fr["line_idx"]]
        self._mark_dirty()
        n = len(a.frames())
        self.frame_idx = max(0, min(self.frame_idx, n - 1))
        self._refresh_frame_ui()

    def move_frame(self, src, dst):
        """时间轴上把第 src 帧拖到第 dst 位（pop + insert 语义）。

        帧上方（上一帧 frame 行之后）定义了帧级设置时弹确认框：
        - 让后帧继承设置：只移动 frame 行本身（设置留在原位，
          归后一帧）；
        - 设置跟随帧移动（⚠ 慎重）：整块（设置 + frame 行）一起搬。
        """
        a = self.current_anim()
        if a is None or not self._guard_edit():
            return
        frames = a.frames()
        n = len(frames)
        if not (0 <= src < n):
            return
        dst = max(0, min(dst, n - 1))
        if dst == src:
            return
        fr = frames[src]
        fi = fr["line_idx"]
        b0, _fe = self._frame_block(a, fr)
        has_set = bool(fr.get("atcmd") or fr.get("script")
                       or any(a.lines[k].cmd() for k in range(b0, fi)))
        move_all = True
        if has_set:
            box = QMessageBox(self)
            box.setWindowTitle("移动帧")
            box.setIcon(QMessageBox.Question)
            box.setText(
                f"第 {src} 帧上方定义了帧级设置"
                "（delay / offset / bbox / attack / drawmethod / sound …），\n"
                "动画 Header 里的东西不受影响。\n\n"
                "把这帧拖到新位置时，这些设置怎么处理？")
            b_inherit = box.addButton("让后帧继承设置",
                                      QMessageBox.AcceptRole)
            b_follow = box.addButton("⚠ 设置跟随帧移动",
                                     QMessageBox.DestructiveRole)
            box.addButton("取消", QMessageBox.RejectRole)
            box.setDefaultButton(b_inherit)
            box.exec_()
            clicked = box.clickedButton()
            if clicked not in (b_inherit, b_follow):
                return
            move_all = clicked is b_follow
        if move_all:
            seg = a.lines[b0:fi + 1]
            del a.lines[b0:fi + 1]
        else:
            seg = [a.lines[fi]]
            del a.lines[fi]
        # 目标位：pop 掉之后再算第 dst 帧的块首（插到它前面）；
        # dst 落在末尾时就插到最后一帧的 frame 行之后
        frames2 = a.frames()
        if not frames2:
            ins = len(a.lines)
        elif dst >= len(frames2):
            ins = frames2[-1]["line_idx"] + 1
        else:
            ins = self._frame_block(a, frames2[dst])[0]
        for k, ln in enumerate(seg):
            a.lines.insert(ins + k, ln)
        self._mark_dirty()
        self.frame_idx = dst
        self._refresh_frame_ui()
        self._status_tip(f"帧已移到第 {dst} 位（Ctrl+Z 可撤销）")

    def replace_frame(self):
        """替换帧图片：只换一张（双击时间轴上的帧也是这个操作）。"""
        a = self.current_anim()
        fr = self.current_frame_info()
        if a is None or fr is None or not self._guard_edit():
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "替换帧图片（单选）", self._img_dir(),
            "图片 (*.gif *.bmp *.pcx *.png)")
        if not path:
            return
        self._remember_img_dir(path)
        a.lines[fr["line_idx"]].set_args("frame", [self._rel_path(path)],
                                         in_anim=True)
        self._mark_dirty()
        self._refresh_frame_ui()

    def dup_frame(self):
        """只复制帧图片，不复制该帧附带设置 / Attack 框等。"""
        a = self.current_anim()
        fr = self.current_frame_info()
        if a is None or fr is None or not self._guard_edit():
            return
        a.lines.insert(fr["line_idx"] + 1,
                       Line(canon_line("frame", [fr["path"]], True)))
        self._mark_dirty()
        self.frame_idx += 1
        self._refresh_frame_ui()

    def edit_frame_script(self, frame_idx):
        """编辑该帧之前的 @cmd 行 / @script 块内容。"""
        a = self.current_anim()
        if a is None or not self._guard_edit():
            return
        frames = a.frames()
        if not (0 <= frame_idx < len(frames)):
            return
        fr = frames[frame_idx]
        if fr.get("script"):
            s, e = fr["script"]
            title = "@script 脚本"
        elif fr.get("atcmd"):
            s = e = fr["atcmd"][-1]
            title = "@cmd 命令"
        else:
            return
        old = "\n".join(a.lines[i].raw for i in range(s, e + 1))
        dlg = QDialog(self)
        dlg.setWindowTitle(f"编辑帧 {frame_idx} 的 {title}")
        dlg.resize(620, 420)
        v = QVBoxLayout(dlg)
        ed = QPlainTextEdit()
        f = QFont("Consolas")
        f.setStyleHint(QFont.Monospace)
        f.setPointSize(10)
        ed.setFont(f)
        ed.setPlainText(old)
        v.addWidget(ed, 1)
        row = QHBoxLayout()
        b_ok = QPushButton("确定")
        b_ok.setObjectName("primaryBtn")
        b_no = QPushButton("取消")
        b_ok.clicked.connect(dlg.accept)
        b_no.clicked.connect(dlg.reject)
        row.addStretch(1)
        row.addWidget(b_ok)
        row.addWidget(b_no)
        v.addLayout(row)
        if dlg.exec_() != QDialog.Accepted:
            return
        new = ed.toPlainText()
        if new == old:
            return
        a.lines[s:e + 1] = [Line(t) for t in new.splitlines()]
        self._mark_dirty()
        self._refresh_all()

    # ---------------- 文本模式同步用的小工具 ----------------
    def _txt_lines(self):
        return self.txt_edit.toPlainText().split("\n")

    def _txt_set_lines(self, lines):
        self.txt_edit.setPlainText("\n".join(lines))

    def _value_dialog(self, title, label, default=""):
        """宽输入对话框（≥100 字符宽度），替代窄小的 QInputDialog。"""
        dlg = QDialog(self)
        dlg.setWindowTitle(title)
        v = QVBoxLayout(dlg)
        v.addWidget(QLabel(label))
        ed = QLineEdit(default)
        f = QFont("Consolas")
        f.setStyleHint(QFont.Monospace)
        f.setPointSize(10)
        ed.setFont(f)
        ed.setMinimumWidth(760)
        ed.selectAll()
        v.addWidget(ed)
        row = QHBoxLayout()
        row.addStretch(1)
        b_ok = QPushButton("确定")
        b_ok.setObjectName("primaryBtn")
        b_no = QPushButton("取消")
        b_ok.clicked.connect(dlg.accept)
        b_no.clicked.connect(dlg.reject)
        row.addWidget(b_ok)
        row.addWidget(b_no)
        v.addLayout(row)
        ed.setFocus()
        if dlg.exec_() != QDialog.Accepted:
            return None
        return ed.text()

    # ---------------- 动画操作 ----------------
    def _inherit_offset_args(self):
        """新 anim 的 offset：顺着新 anim 定义行往上看，取离它最近的
        那个 frame 的 offset；一个都没有才退回 0 0。"""
        if self._text_mode:
            for raw in reversed(self._txt_lines()):
                t = raw.split()
                if len(t) >= 3 and t[0].lower() == "offset":
                    return t[1], t[2]
        elif self.doc is not None:
            for an in reversed(self.doc.anims):
                for ln in reversed(an.lines):
                    if ln.cmd() == "offset":
                        ar = ln.args()
                        if len(ar) >= 2:
                            return ar[0], ar[1]
        return "0", "0"

    def add_anim(self):
        if self.doc is None:
            return
        name, ok = QInputDialog.getText(self, "添加动画", "动画名（如 attack5）:")
        if not ok or not name.strip():
            return
        name = name.strip()
        ox, oy = self._inherit_offset_args()
        if self._text_mode:
            anims, _ = self._text_scan()
            if any(a[0].lower() == name.lower() for a in anims):
                QMessageBox.warning(self, "添加动画", "同名动画已存在。")
                return
            lines = self._txt_lines()
            while lines and not lines[-1].strip():
                lines.pop()
            lines += ["", "", "anim " + name, "\tdelay 10",
                      f"\toffset {ox} {oy}"]
            self._txt_set_lines(lines)
            self.anim_idx = len(anims)
            self.txt_edit.flash_line(len(lines) - 3)
            self._refresh_all()
            return
        if any(a.name.lower() == name.lower() for a in self.doc.anims):
            QMessageBox.warning(self, "添加动画", "同名动画已存在。")
            return
        a = Anim(name)
        a.lines = [Line("\tdelay 10"), Line(f"\toffset {ox} {oy}")]
        self.doc.anims.append(a)
        self._mark_dirty()
        self.anim_idx = len(self.doc.anims) - 1
        self.frame_idx = 0
        self._refresh_all()

    def del_anim(self):
        if self.doc is None:
            return
        if self._text_mode:
            anims, _ = self._text_scan()
            if not (isinstance(self.anim_idx, int)
                    and 0 <= self.anim_idx < len(anims)):
                return
            nm = anims[self.anim_idx][0]
            r = QMessageBox.question(self, "删除动画",
                                     f"确定删除动画 “{nm}”？")
            if r != QMessageBox.Yes:
                return
            lines = self._txt_lines()
            s = anims[self.anim_idx][1]
            e = anims[self.anim_idx + 1][1] \
                if self.anim_idx + 1 < len(anims) else len(lines)
            del lines[s:e]
            self._txt_set_lines(lines)
            self.anim_idx = min(self.anim_idx, max(0, len(anims) - 2))
            doc = self.txt_edit.document()
            self.txt_edit.flash_line(max(0, min(s, doc.blockCount() - 1)))
            self._refresh_all()
            return
        a = self.current_anim()
        if a is None:
            return
        r = QMessageBox.question(self, "删除动画",
                                 f"确定删除动画 “{a.name}”？")
        if r != QMessageBox.Yes:
            return
        del self.doc.anims[self.anim_idx]
        self._mark_dirty()
        self.anim_idx = min(self.anim_idx, len(self.doc.anims) - 1) \
            if self.doc.anims else None
        self.frame_idx = 0
        self._refresh_all()

    # ---------------- header 操作 ----------------
    def _is_script_block_item(self, it):
        """该 header 项是不是全局 @script … @end_script 块（只能文本模式改）。"""
        if self.doc is None or it is None:
            return False
        if self._text_mode:
            return False
        idx = it.data(0, Qt.UserRole)
        return idx is not None and self.doc.is_script_block(int(idx))

    def add_header_field(self):
        if self.doc is None:
            return
        # load / alternatepal / remap / com 允许出现多次，所以永远可选
        choices = [c for c in HEADER_CMDS
                   if self.doc.header_get(c) is None
                   or c in HEADER_MULTI_CMDS]
        if not choices:
            QMessageBox.information(self, "新建字段", "字段已全部设置。")
            return
        cmd, ok = QInputDialog.getItem(self, "新建字段",
                                       "选择字段（★=可重复添加）:",
                                       [c + (" ★" if c in HEADER_MULTI_CMDS
                                             else "")
                                        for c in choices], 0, False)
        if not ok or not cmd:
            return
        cmd = cmd.replace(" ★", "").strip()
        cmd_is_multi = cmd in HEADER_MULTI_CMDS
        val = self._value_dialog("新建字段", f"{cmd} 的值:", "")
        if val is None:
            return
        if self._text_mode:
            _, headers = self._text_scan()
            lines = self._txt_lines()
            pos = (headers[-1][2] + 1) if headers else 0
            lines.insert(pos, canon_line(cmd, val.split(), in_anim=False))
            self._txt_set_lines(lines)
            self.txt_edit.flash_line(pos)
            self._refresh_all()
            return
        # 多值字段无条件追加一行；其余字段走 header_set（已有则改值）
        self.doc.header_add(cmd, val.split()) if cmd_is_multi \
            else self.doc.header_set(cmd, val.split())
        self._mark_dirty()
        self._refresh_all()

    def edit_header_field(self):
        if self.doc is None:
            return
        it = self.header_tree.currentItem()
        if it is None:
            return
        cmd = it.text(0)
        if self._is_script_block_item(it):
            QMessageBox.information(
                self, "修改字段",
                "这是脚本块，请到“文本编辑”模式改。")
            return
        val = self._value_dialog("修改字段", f"{cmd} 的新值：", it.text(1))
        if val is None:
            return
        if self._text_mode:
            line = it.data(0, Qt.UserRole)
            if line is not None:
                lines = self._txt_lines()
                lines[line] = canon_line(cmd, val.split(), in_anim=False)
                self._txt_set_lines(lines)
                self.txt_edit.flash_line(line)
            self._refresh_all()
            return
        self.doc.header_set(cmd, val.split())
        self._mark_dirty()
        self._refresh_all()

    def del_header_field(self):
        if self.doc is None:
            return
        it = self.header_tree.currentItem()
        if it is None:
            return
        cmd = it.text(0)
        if self._is_script_block_item(it):
            QMessageBox.information(
                self, "删除字段",
                "这是 @script … @end_script 脚本块，请切到“文本编辑”模式删除。")
            return
        r = QMessageBox.question(self, "删除字段", f"确定删除 header 字段 {cmd}？")
        if r != QMessageBox.Yes:
            return
        if self._text_mode:
            line = it.data(0, Qt.UserRole)
            if line is not None:
                lines = self._txt_lines()
                del lines[line]
                self._txt_set_lines(lines)
                doc = self.txt_edit.document()
                self.txt_edit.flash_line(max(0, min(line, doc.blockCount() - 1)))
            self._refresh_all()
            return
        self.doc.header_del(cmd)
        self._mark_dirty()
        self._refresh_all()

    # ---------------- 保存 / 重载 ----------------
    def _ent_index_of_path(self, path):
        """path → entities 下标（带缓存）。实体表稳定时 O(1)，避免每次编辑
        都对几百个实体做 O(N) 线性扫描。"""
        cache = getattr(self, "_ent_path_index", None)
        key = (id(self.entities), len(self.entities))
        if cache is None or cache.get("_key") != key:
            cache = {"_key": key}
            for i, (_n, p, _iss) in enumerate(self.entities):
                if p:
                    cache[p] = i
            self._ent_path_index = cache
        return cache.get(path)

    def _ent_row_of(self, i):
        """entities 下标 → 当前列表行号（带缓存，_ent_order 一变就重建）。"""
        cache = getattr(self, "_ent_row_cache", None)
        key = (id(self._ent_order), len(self._ent_order))
        if cache is None or cache.get("_key") != key:
            cache = {"_key": key}
            for r, ei in enumerate(self._ent_order):
                cache[ei] = r
            self._ent_row_cache = cache
        return cache.get(i)

    def _apply_validation_colors(self, issues):
        """把当前实体的校验结果同步回“实体列表”那一行的底色 / 提示。

        以前只有“保存”时才刷一次，于是改对了问题、下方问题栏已经显示
        “无问题”，左边实体列表却还红着/黄着。现在只要重新校验过就同步。
        """
        if self.doc is None:
            return
        path = self.doc.path
        i = self._ent_index_of_path(path)
        if i is None:
            return
        n = self.entities[i][0]
        self.entities[i] = (n, path, issues)
        row = self._ent_row_of(i)
        if row is None:
            return
        it = self.ent_list.item(row)
        if it is None:
            return
        errs = [m for s, m, _ in issues if s == ERR]
        warns = [m for s, m, _ in issues if s == WARN]
        if errs:
            it.setBackground(ERR_BG)
            it.setForeground(ERR_FG)
        elif warns:
            it.setBackground(WARN_BG)
            it.setForeground(WARN_FG)
        else:
            # 真没问题了：底色和字色都要还原，不能只清底色留着红字
            it.setBackground(QBrush())
            it.setForeground(QBrush())
        #it.setToolTip("\n".join(m for _, m, _ in issues) or "无问题")

    def _sync_entity_issues(self):
        """用当前 _cur_issues 刷新实体列表行颜色（每次重新校验后调用）。"""
        self._apply_validation_colors(self._cur_issues)

    def save_entity(self):
        if self.doc is None:
            return
        # 对照模式下可能刚敲完字还没换行：先把文本并回文档再存，
        # 保证写出去的就是屏幕上看到的。
        if self._cmp_mode:
            self._sync_text_to_doc()
        try:
            self.doc.save()
        except Exception as ex:
            QMessageBox.warning(self, "保存失败", str(ex))
            return
        self.dirty = False
        self.timeline.clear_cache()
        self._undo_seal()          # 把未封口的改动收成一条撤销记录
        self._update_scan_cache_current()   # 先同步 sub / 动画标记等元数据
        # 文件变化后的统一入口：完整浅 + 深检错，不能用浅检错覆盖旧结果。
        self.recheck_current_entity()
        # 写完不再弹「保存完成」：状态栏轻提示即可
        self._status_tip("已写回 TXT。")

    def reload_entity(self):
        """重载 TXT：直接复用“装载实体”的流程，再作废撤销栈。"""
        if self.doc is None:
            return
        if self._cmp_mode:
            self._sync_text_to_doc()
        if self.dirty:
            r = QMessageBox.question(
                self, "重载确认",
                "重载将丢弃未保存的修改，是否继续？")
            if r != QMessageBox.Yes:
                return
        row = self._row_of_path(self.doc.path)
        try:
            self.doc.load(self.doc.path)
        except Exception as ex:
            QMessageBox.warning(self, "重载失败", str(ex))
            return
        if row is None:
            self.anim_idx = self._default_anim_index(self.doc)
            self.frame_idx = 0
            self.dirty = False
            self.canvas.clear_pending()
            self.timeline.clear_cache()
            self._refresh_all()
        else:
            if not self._load_entity_row(self._ent_order[row]):
                self._refresh_all()
        # 无论是从当前 doc 还是列表记录重载，磁盘指纹都已可能变化；
        # 统一重跑浅 + 深，旧快照中已修复 / 未修复的问题按新结果替换。
        self.recheck_current_entity()
        self._undo_reset()         # 重载 = 换了一份文本，撤销栈作废
