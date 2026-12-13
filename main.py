"""Mo改OpenBOR编辑器（OpenBoR MoDefine） —— 主窗口。

运行: python main.py  (依赖: PyQt5, Pillow)
标签页顺序：OpenBOR 动画编辑（主）→ 关卡编辑 → HUD 设置 → 索引图（Sprite）编辑。
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zlib

from PyQt5.QtCore import (QEvent, QPointF, QProcess, Qt, QThread,
                          pyqtSignal)
from PyQt5.QtGui import (QColor, QCursor, QFont, QFontInfo, QIcon,
                         QKeySequence)
from PyQt5.QtWidgets import (QAbstractButton, QAbstractSlider, QAbstractSpinBox,
                             QApplication, QColorDialog, QDialog, QFileDialog,
                             QHBoxLayout, QInputDialog, QLabel, QLineEdit,
                             QMainWindow, QMenu, QMessageBox, QProgressDialog,
                             QPushButton, QShortcut, QSlider, QSplitter,
                             QTabWidget, QTreeView, QVBoxLayout, QWidget)

try:                                  # QtWebEngine 必须在 QApplication 之前导入
    import manual_viewer
except Exception:                     # pragma: no cover
    manual_viewer = None

from core import ImageCache, iu
from sprite_ui import FrameData, Palette, Project, TempStore, Track, UndoManager
import bor_view as bv
from sprite_ui import (CanvasPanel, CanvasWidget, PaletteGrid, ProjectPanel,
                       ToolPanel, TimelinePanel, TimelineWidget)

MAGIC = b"FGP1"
EXT = ".fgp"
APP_TITLE = "Mo改OpenBOR编辑器（MoBoR Editor）v1.2.3"

# 界面西文字体：Windows 中文环境的缺省字体是宋体系，英文和数字也拿它画，
# 笔画糊成一团。这里把**缺省字体**换成 Times New Roman —— 中文字符它里
# 面没有，Qt 会逐个字回退到系统的中文字体（还是宋体），两边都不受影响。
LATIN_FONT = "Arial"
# 只有缺省落在这些宋体系 / 系统缺省字体上才换；用户自己挑过的字体不代劳
_SIMSUN_FAMILIES = ("simsun", "宋体", "nsimsun", "新宋体", "simsun-extb",
                    "宋体-extb", "mingliu", "pmingliu", "ms shell dlg",
                    "ms shell dlg 2", "ms sans serif", "system")


def latin_ui_font(base):
    """把界面缺省字体的**西文**换成 Times New Roman（中文不动）。

    base 不是宋体系就原样返回。字号沿用原来的，但 Times New Roman 在同号
    下比宋体显小，所以下限抬到 9pt。
    """
    info = QFontInfo(base)
    fam = (info.family() or base.family() or "").strip().lower()
    key = fam.replace(" ", "").replace("-", "").replace("_", "")
    if key not in {f.replace(" ", "").replace("-", "").replace("_", "")
                   for f in _SIMSUN_FAMILIES}:
        return base
    f = QFont(base)
    f.setFamily(LATIN_FONT)
    ps = info.pointSizeF()
    if ps <= 0:                       # 拿不到实际字号就用请求的字号
        ps = base.pointSizeF()
    f.setPointSizeF(max(9.0, ps or 9.0))
    return f


def build_pak(out_path, data_dir, progress=None, cancel=None):
    """用 Python 复刻 borpak.exe 的 -b（打包），格式逐字节对齐原版。

    照 paxplode/borpak.c 重写（那个格式**不压缩**，就是拼数据 + 索引）：
        "PACK" + u32 版本号(0) + 各文件原文顺序拼接
        + 索引表：每条 u32 pns / u32 off / u32 size / 名字+'\\0'
        + 末尾 u32 = 索引表起始偏移
    几个容易踩的细节也照抄了：
      · 名字规则（put_file）：'/' 一律写成 '\\'，以 data 目录名开头
        —— 等价于 packer.bat 里 `borpak -b -d data xxx.pak` 得到的 data\\…
        （引擎里路径全是 "data/…"，所以前缀必须是 data，不能是绝对路径）
      · 顺序（recursive_dir）：同目录按名字字节序排（scandir 的 alphasort），
        遇到子目录**原地**递归进去，不是先文件后目录
    progress(已写字节, 第几个, 共几个) 用来报进度；cancel() 为真就停。
    返回 (成功与否, 说明文字)。
    """
    import struct

    data_dir = os.path.abspath(data_dir)
    if not os.path.isdir(data_dir):
        return False, f"不是目录：{data_dir}"
    base = os.path.basename(data_dir.rstrip("\\/")) or "data"

    def enc(s):
        # 原版是 C 的 fopen/strlen，Windows 下拿到的是系统 ANSI（GBK）字节。
        # 编码不了就退回 UTF-8 —— 反正 99% 的素材名都是 ASCII。
        for enc_name in (("mbcs",) if sys.platform == "win32" else ()) \
                + ("utf-8",):
            try:
                return s.encode(enc_name)
            except (UnicodeEncodeError, LookupError):
                continue
        return s.encode("utf-8", "replace")

    # ---- 1) 按 exe 的顺序列文件（同目录按名字排，遇到子目录**原地**递归） ----
    files = []                       # [(磁盘路径, pak 内名字 bytes)]

    def rec(d, prefix):
        try:
            names = os.listdir(d)
        except OSError:
            return
        # scandir 的 alphasort = 按字节序比名字
        for n in sorted(names,
                        key=lambda s: s.encode("utf-8", "surrogateescape")):
            p = os.path.join(d, n)
            rel = prefix + "\\" + n
            if os.path.isdir(p) and not os.path.islink(p):
                rec(p, rel)                    # 原地递归（深度优先）
            elif os.path.isfile(p):
                files.append((p, enc(rel)))

    sys.setrecursionlimit(max(1000, sys.getrecursionlimit()))
    rec(data_dir, base)
    total = len(files)

    # ---- 2) 写 pak（先写临时文件，成功才改名，免得留下半个坏包） ----
    tmp = out_path + ".part"
    wrote = 0
    try:
        with open(tmp, "wb") as out:
            out.write(b"PACK")
            out.write(struct.pack("<I", 0))          # packver = 0
            idx = []
            for k, (p, nm) in enumerate(files):
                if cancel and cancel():
                    raise InterruptedError("已取消")
                off = out.tell()
                try:
                    with open(p, "rb") as fp:
                        shutil.copyfileobj(fp, out, 1 << 20)
                except OSError as ex:
                    raise OSError(f"读不了 {p}：{ex}")
                size = out.tell() - off
                idx.append((nm, off, size))
                wrote += size
                if progress:
                    progress(wrote, k + 1, total)
                if cancel and cancel():
                    raise InterruptedError("已取消")
            table = out.tell()
            for nm, off, size in idx:
                # pns = 12 + strlen(name) + 1 —— 结尾那个 '\0' 也占一格
                # （borpak.c：ps->pn.pns = 12 + len，len = strlen(fname)+1，
                #  FWRITE 写的是 pns-12 个字节，也就是连 \0 一起写进去）
                out.write(struct.pack("<III", 12 + len(nm) + 1, off, size))
                out.write(nm + b"\0")
            out.write(struct.pack("<I", table))
        os.replace(tmp, out_path)
    except InterruptedError as ex:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False, str(ex)
    except Exception as ex:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False, f"{ex}"
    return True, f"共 {total} 个文件、{wrote:,} 字节"


class PakWorker(QThread):
    """后台打包：默认用**内置**实现（build_pak，和 borpak.exe 同格式），
    失败且 paxplode/borpak.exe 在时才退回跑 exe。

    exe 那条路要绕开它的两个坑：覆盖同名 pak 前会在 stdin 上问 y/n、
    退出时还会 system("pause")。内置那条路没有这些，而且能按文件数报
    真实进度。
    """

    sig_msg = pyqtSignal(str, int)          # (进度文字, 百分比)
    sig_done = pyqtSignal(int, str)         # (返回码, 输出尾巴)

    def __init__(self, exe, data_dir, out_path, parent=None):
        super().__init__(parent)
        self.exe = exe
        self.data_dir = data_dir
        self.out_path = out_path
        self._stop = False
        self.nfiles = 0
        self.bytes = 0

    def cancel(self):
        self._stop = True

    def _scan(self):
        n = sz = 0
        for root, _dirs, files in os.walk(self.data_dir):
            for f in files:
                n += 1
                try:
                    sz += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
        self.nfiles, self.bytes = n, sz
        return n, sz

    def run(self):
        n, sz = self._scan()
        mb = sz / 1048576.0
        self.sig_msg.emit(f"共 {n} 个文件、{mb:.1f} MB，正在打包…", 2)
        # ---- 先走内置实现（不压缩，和 exe 同格式；能报真实进度） ----
        rc, tail = self._run_builtin()
        if rc == 0:
            self.sig_done.emit(rc, tail)
            return
        if not os.path.exists(self.exe):
            self.sig_done.emit(rc, tail)
            return
        # ---- 内置没成，退回 paxplode 的 borpak.exe ----
        keep = tail
        rc2, tail2 = self._run_exe(n)
        self.sig_done.emit(rc2, f"{keep}\n\n（已改用 borpak.exe 重试）\n{tail2}"
                           if rc2 != 0 else tail2)

    def _run_builtin(self):
        def prog(wrote, k, total):
            pct = max(2, min(99, int(k * 100.0 / max(1, total))))
            self.sig_msg.emit(
                f"打包中…　{k}/{total} 个文件，"
                f"已写入 {wrote / 1048576.0:.1f} MB", pct)

        okk, msg = build_pak(self.out_path, self.data_dir, progress=prog,
                             cancel=lambda: self._stop)
        return (0 if okk else 1), msg

    def _run_exe(self, n):
        """兜底：跑 paxplode 的 borpak.exe（见 run 里为什么不优先用它）。"""
        # 工具的输出写进临时文件：管道缓冲区满了会把进程卡死
        log = tempfile.NamedTemporaryFile(prefix="borpak_", suffix=".log",
                                          delete=False)
        log.close()
        # borpak 覆盖同名 pak 之前会在 stdin 上问一句「y/n」（原版 bat 里就是
        # 手输那一下）。这里上两道保险，保证它不会卡在那儿等人：
        #   1. 先把同名 pak 删掉 —— 没有同名文件它就不问了
        #   2. 再把一个写好了 "y" 的临时文件挂到 stdin —— 万一它还问也能过
        try:
            if os.path.exists(self.out_path):
                os.remove(self.out_path)
        except OSError:
            pass
        ans = tempfile.NamedTemporaryFile(prefix="borpak_ans_", suffix=".txt",
                                          mode="w", delete=False)
        try:
            ans.write("y\n")
        finally:
            ans.close()
        rc, tail = -1, ""
        try:
            # -d 要传**相对**目录名：exe 是拿它当文件名前缀拼进 pak 的，
            # 传绝对路径的话 pak 里的名字就成了 D:\…\data\…，引擎（只读
            # "data/…"）根本找不到。所以把 cwd 切到 data 的上级，只传 "data"。
            root = os.path.dirname(os.path.abspath(self.data_dir))
            rel = os.path.basename(
                os.path.abspath(self.data_dir).rstrip("\\/")) or "data"
            with open(ans.name, "rb") as fin, open(log.name, "wb") as fp:
                pr = subprocess.Popen(
                    [self.exe, "-b", "-d", rel, self.out_path],
                    cwd=root, stdin=fin, stdout=fp,
                    stderr=subprocess.STDOUT)
            # 压缩后大概是原大小的六成，用来给进度条一个上限
            est = max(1.0, self.bytes * 0.6)
            mb = self.bytes / 1048576.0
            while pr.poll() is None:
                if self._stop:
                    pr.terminate()
                    try:
                        pr.wait(5)
                    except Exception:
                        pass
                    break
                self.msleep(200)
                try:
                    got = os.path.getsize(self.out_path) \
                        if os.path.exists(self.out_path) else 0
                except OSError:
                    got = 0
                try:
                    lines = sum(1 for _ in open(log.name, "rb"))
                except OSError:
                    lines = 0
                pct = max(got / est * 100.0,
                          (lines / n * 100.0) if n else 0.0)
                pct = max(2, min(95, pct))
                self.sig_msg.emit(
                    f"打包中…　已写入 {got / 1048576.0:.1f} MB"
                    f"（共 {n} 个文件，约 {mb:.1f} MB）", int(pct))
            try:
                pr.wait(10)
            except Exception:
                pass
            rc = pr.returncode if pr.returncode is not None else -1
            try:
                with open(log.name, "rb") as fp:
                    tail = fp.read().decode("utf-8", "replace")[-800:]
            except OSError:
                tail = ""
        except Exception as ex:
            tail = f"执行失败：{ex}"
        finally:
            for p in (log.name, ans.name):
                try:
                    os.remove(p)
                except OSError:
                    pass
        return rc, tail or "（工具没有输出）"


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.project = Project()
        self.cache = ImageCache()
        self.temp_store = TempStore()
        self.undo_mgr = UndoManager(30)
        self.selection = set()
        self.primary = None
        self.anchor = None
        self._trash = []
        self.dirty = False
        self.browse_idx = None
        self.palette_highlight = None
        self.pencil_mode = False
        # 铅笔笔刷大小（方形边长，1 = 单像素）；记住上次用的
        try:
            self.pencil_size = max(1, int(bv._load_settings()
                                         .get("pencil_size", 1) or 1))
        except Exception:
            self.pencil_size = 1
        self._brush_cache = None        # (size, [(dx, dy)…])
        self.picker_mode = False
        self.color_isolation = False    # 画布颜色隔离（选中色块高亮显示）
        self._swatch_clip = None        # 色块颜色剪贴板（跨色表 Ctrl+C/V）
        self.stroke = None
        self._click_pos = None          # 全局点击判定（区分点击与拖拽）
        self._alt_picker = False        # ALT 键临时吸色模式

        central = QWidget()
        self.setCentralWidget(central)
        lay = QHBoxLayout(central)
        lay.setContentsMargins(4, 4, 4, 4)
        self.tabs = QTabWidget()
        lay.addWidget(self.tabs)

        # ---- 标签页 1：OpenBOR 人物动画编辑（主打功能，放最前） ----
        from openbor_ui import OpenBorPanel
        self.openbor_panel = OpenBorPanel(self)
        self.tabs.addTab(self.openbor_panel, "动画编辑")

        # ---- 标签页 2：关卡编辑（levels.txt + 关卡场景） ----
        from bor_level_ui import LevelPanel
        self.level_panel = LevelPanel(self)
        # 借动画页的 data 根目录 / 实体列表，这样生成点能画出实体图
        self.level_panel.bor = self.openbor_panel
        self.tabs.addTab(self.level_panel, "关卡编辑")

        # ---- 标签页 3：音乐/场景编辑 ----
        from music_scene_ui import MusicScenePanel
        self.music_scene_panel = MusicScenePanel(self)
        self.tabs.addTab(self.music_scene_panel, "音乐/场景编辑")

        # ---- 标签页 4：索引图编辑 ----
        tab1 = QWidget()
        t1 = QHBoxLayout(tab1)
        t1.setContentsMargins(0, 0, 0, 0)
        splitter = QSplitter(Qt.Horizontal)
        self.project_panel = ProjectPanel(self)
        self.canvas_panel = CanvasPanel(self)
        self.timeline_panel = TimelinePanel(self)
        center = QWidget()
        cl = QVBoxLayout(center)
        cl.setContentsMargins(0, 0, 0, 0)
        vs = QSplitter(Qt.Vertical)
        vs.addWidget(self.canvas_panel)
        vs.addWidget(self.timeline_panel)
        vs.setStretchFactor(0, 3)
        vs.setStretchFactor(1, 2)
        cl.addWidget(vs)
        self.tool_panel = ToolPanel(self)
        splitter.addWidget(self.project_panel)
        splitter.addWidget(center)
        splitter.addWidget(self.tool_panel)
        splitter.setSizes([240, 950, 240])
        t1.addWidget(splitter)
        self.tabs.addTab(tab1, "索引图编辑(待测试)")

        self.tabs.currentChanged.connect(self._on_tab_changed)

        QShortcut(QKeySequence.Save, self, activated=self.on_save_hotkey)
        QShortcut(QKeySequence.Undo, self, activated=self.undo)
        QShortcut(QKeySequence.Redo, self, activated=self.redo)
        QShortcut(QKeySequence("Ctrl+Y"), self, activated=self.redo)
        QShortcut(QKeySequence("Alt+C"), self, activated=self.toggle_tool)

        self.resize(1400, 900)
        self.statusBar().showMessage("提示：点击画布或轨道区获得键盘焦点后，快捷键才对该区域生效")
        self._add_manual_button()
        self.apply_ui_state()

    # ---- 状态栏右下角：启动游戏 + OpenBOR 手册 ----
    def _add_manual_button(self):
        # 启动游戏：全局功能，无论在哪个标签页改了什么都能一键进游戏验证
        g = QPushButton("▶ 启动游戏")
        g.setObjectName("gameBtn")
        g.setToolTip("运行 data 目录同级的 OpenBOR.exe，验证刚改的效果\n"
                     "（没找到会提示）")
        g.setCursor(Qt.PointingHandCursor)
        g.setStyleSheet(
            "QPushButton#gameBtn{background:#3f8f5f;color:#ffffff;"
            "border:1px solid #3f8f5f;border-radius:4px;font-size:12px;"
            "padding:3px 10px;font-weight:bold;}"
            "QPushButton#gameBtn:hover{background:#4aa06d;}"
            "QPushButton#gameBtn:pressed{background:#357a52;}")
        g.clicked.connect(self._launch_game)
        self.btn_game = g
        self.statusBar().addPermanentWidget(g)
        # 打包 pak：把 data 目录用 paxplode 的 borpak 压成一个 .pak
        pk = QPushButton("📦 打包 pak")
        pk.setObjectName("packBtn")
        pk.setToolTip("把当前 data 目录打包成 .pak（名字自己起）\n"
                      "内置实现，和 paxplode 的 borpak.exe 同格式"
                      "（覆盖同名文件不问 y/n）")
        pk.setCursor(Qt.PointingHandCursor)
        pk.setStyleSheet(
            "QPushButton#packBtn{background:#7a5cc4;color:#ffffff;"
            "border:1px solid #7a5cc4;border-radius:4px;font-size:12px;"
            "padding:3px 10px;font-weight:bold;}"
            "QPushButton#packBtn:hover{background:#8a6bd6;}"
            "QPushButton#packBtn:pressed{background:#6a4eb0;}")
        pk.clicked.connect(self._pack_pak)
        self.btn_pack = pk
        self.statusBar().addPermanentWidget(pk)
        # 打开 data 文件夹：改完素材想直接拖文件 / 看目录时不用再翻路径
        od = QPushButton("🗂 data 文件夹")
        od.setObjectName("openDataBtn")
        od.setToolTip("在文件管理器里打开当前 data 目录")
        od.setCursor(Qt.PointingHandCursor)
        od.setStyleSheet(
            "QPushButton#openDataBtn{background:#5a6472;color:#ffffff;"
            "border:1px solid #5a6472;border-radius:4px;font-size:12px;"
            "padding:3px 10px;font-weight:bold;}"
            "QPushButton#openDataBtn:hover{background:#68727f;}"
            "QPushButton#openDataBtn:pressed{background:#4c5561;}")
        od.clicked.connect(self._open_data_dir)
        self.btn_open_data = od
        self.statusBar().addPermanentWidget(od)
        if manual_viewer is None:
            return
        b = QPushButton("❓")
        b.setObjectName("manualBtn")
        b.setToolTip("查看 OpenBOR 手册（本地副本：目录跳转 + 关键字搜索）")
        b.setFixedSize(26, 26)
        b.setCursor(Qt.PointingHandCursor)
        b.setStyleSheet(
            "QPushButton#manualBtn{background:#2f6db3;color:#ffffff;"
            "border:1px solid #2f6db3;border-radius:13px;font-size:14px;"
            "font-weight:bold;padding:0px;}"
            "QPushButton#manualBtn:hover{background:#3a7cc4;}"
            "QPushButton#manualBtn:pressed{background:#265d99;}")
        b.clicked.connect(lambda: manual_viewer.show_manual(self))
        self.btn_manual = b
        self.statusBar().addPermanentWidget(b)
        # 设置按钮（齿轮图标）
        g = QPushButton()
        g.setObjectName("gearBtn")
        g.setToolTip("设置（音量）")
        g.setFixedSize(26, 26)
        g.setCursor(Qt.PointingHandCursor)
        g.setIcon(QIcon(os.path.join("ico", "icons8-gear.png")))
        g.setIconSize(g.size())
        g.setStyleSheet(
            "QPushButton#gearBtn{background:#5a6472;border:1px solid #5a6472;"
            "border-radius:13px;padding:0px;}"
            "QPushButton#gearBtn:hover{background:#68727f;}"
            "QPushButton#gearBtn:pressed{background:#4c5561;}")
        g.clicked.connect(self._open_settings)
        self.btn_settings = g
        self.statusBar().addPermanentWidget(g)
        self.update_title()

    def _open_settings(self):
        """设置框：目前只有全局音量一项。"""
        from openbor_ui import get_volume, set_volume
        dlg = QDialog(self)
        dlg.setWindowTitle("设置")
        dlg.resize(340, 120)
        lay = QVBoxLayout(dlg)
        row = QHBoxLayout()
        row.addWidget(QLabel("音量"))
        sld = QSlider(Qt.Horizontal)
        sld.setRange(0, 100)
        sld.setValue(int(round(get_volume() * 100)))
        row.addWidget(sld, 1)
        lbl = QLabel(f"{sld.value()}%")
        lbl.setFixedWidth(44)
        row.addWidget(lbl)
        lay.addLayout(row)
        lay.addWidget(QLabel("影响本软件所有音频播放（帧音效、试听等）。"))
        dlg.setStyleSheet(
            "QDialog{background:#2b2f36;color:#e6eaf2;}"
            "QLabel{color:#c8cdd6;}"
            "QSlider::groove:horizontal{height:6px;background:#3a4049;"
            "border-radius:3px;}"
            "QSlider::handle:horizontal{width:14px;margin:-4px 0;"
            "background:#7a9ec9;border-radius:7px;}")
        sld.valueChanged.connect(
            lambda v: (lbl.setText(f"{v}%"), set_volume(v / 100.0)))
        dlg.exec_()

    # ---- 启动游戏（全局：任何标签页都能用） ----
    def _game_data_dir(self):
        """找 data 目录：优先动画页导入的，其次关卡页 levels.txt 所在处。"""
        p = getattr(self, "openbor_panel", None)
        if p is not None and getattr(p, "data_dir", ""):
            return p.data_dir
        lp = getattr(self, "level_panel", None)
        if lp is not None and getattr(lp, "levels_path", ""):
            return os.path.dirname(lp.levels_path)
        return ""

    def _launch_game(self):
        """运行 data 目录同级的 OpenBOR.exe（后台启动，不卡住编辑器）。"""
        dd = self._game_data_dir()
        if not dd:
            QMessageBox.information(self, "启动游戏",
                                    "先在动画编辑页导入 data 目录"
                                    "（或在关卡编辑页载入 levels.txt）。")
            return
        exe = os.path.join(os.path.dirname(dd), "OpenBOR.exe")
        if not os.path.exists(exe):
            QMessageBox.warning(self, "启动游戏",
                                f"没找到 OpenBOR.exe：\n{exe}\n\n"
                                f"它应该和 data 目录在同一个文件夹里。")
            return
        ok = QProcess.startDetached(exe, [], os.path.dirname(exe))
        if not ok:
            QMessageBox.warning(self, "启动游戏", f"启动失败：\n{exe}")

    def _open_data_dir(self):
        """在系统文件管理器里打开 data 目录（改素材、拖文件用）。"""
        dd = self._game_data_dir()
        if not dd or not os.path.isdir(dd):
            QMessageBox.information(self, "打开 data 文件夹",
                                    "先在动画编辑页导入 data 目录"
                                    "（或在关卡编辑页载入 levels.txt）。")
            return
        p = os.path.abspath(dd)
        try:
            if sys.platform == "win32":
                os.startfile(p)                     # 资源管理器
            elif sys.platform == "darwin":
                subprocess.Popen(["open", p])
            else:
                subprocess.Popen(["xdg-open", p])
        except Exception as ex:
            QMessageBox.warning(self, "打开 data 文件夹", f"打开失败：{ex}")

    # ---- 打包 pak（paxplode 的 borpak.exe，不走它的 bat） ----
    def _borpak_exe(self):
        """paxplode 自带的 borpak.exe（封装后从 exe 旁的 paxplode 取）。"""
        return bv.res_path("paxplode", "borpak.exe")

    def _pack_pak(self, wait=False):
        """把 data 目录打包成用户自己命名的 .pak。

        等价于 packer.bat 里那条命令：borpak -b -d <目录> <pak>，
        这里由软件直接起进程执行，不依赖 bat。
        打包走后台线程 + 非模态进度条，界面不会卡住；
        wait=True 时同步等它跑完（测试用）。
        """
        dd = self._game_data_dir()
        if not dd:
            QMessageBox.information(self, "打包 pak",
                                    "先在动画编辑页导入 data 目录"
                                    "（或在关卡编辑页载入 levels.txt）。")
            return
        # 打包走**内置**实现（和 borpak.exe 同格式，见 build_pak）；
        # paxplode 的 exe 只是兜底，没有也能打。
        exe = self._borpak_exe()
        root = os.path.dirname(dd)
        default = os.path.join(root,
                               os.path.basename(root) + ".pak")
        path, _ = QFileDialog.getSaveFileName(
            self, "打包成 pak（名字自己起）", default,
            "OpenBOR 打包文件 (*.pak);;所有文件 (*)")
        if not path:
            return
        if not path.lower().endswith(".pak"):
            path += ".pak"
        if os.path.abspath(path) == os.path.abspath(dd):
            QMessageBox.warning(self, "打包 pak", "不能直接把 data 目录本身当 pak。")
            return
        if os.path.exists(path):
            r = QMessageBox.question(self, "打包 pak",
                                     f"{os.path.basename(path)} 已存在。\n"
                                     "覆盖它？")
            if r != QMessageBox.Yes:
                return
        # 后台线程跑，前台开一条进度条（非模态 —— 打包时界面照样能操作）
        dlg = QProgressDialog("准备打包…", "取消", 0, 100, self)
        dlg.setWindowTitle("打包 pak")
        dlg.setWindowModality(Qt.NonModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.setValue(0)
        worker = PakWorker(exe, dd, path, self)
        self._pak_worker = worker
        cancelled = [False]

        def on_msg(txt, pct):
            if cancelled[0] or dlg.wasCanceled():
                return
            dlg.setLabelText(txt)
            dlg.setValue(pct)

        def on_done(rc, tail):
            dlg.close()
            self.btn_pack.setEnabled(True)
            self.statusBar().showMessage("", 0)
            if cancelled[0]:
                QMessageBox.information(
                    self, "打包 pak",
                    "已取消打包。\n（可能留下一个没打完的包，删掉即可）\n"
                    + path)
                return
            if rc == 0 and os.path.exists(path):
                sz = os.path.getsize(path)
                self.statusBar().showMessage(
                    f"打包完成：{os.path.basename(path)}"
                    f"（{sz / 1048576.0:,.2f} MB）", 6000)
                QMessageBox.information(
                    self, "打包 pak",
                    f"已生成：\n{path}\n\n"
                    f"大小 {sz:,} 字节（{sz / 1048576.0:,.2f} MB）")
                return
            QMessageBox.warning(
                self, "打包 pak",
                "打包没成功。\n\n" + tail.strip()[-600:])

        worker.sig_msg.connect(on_msg)
        worker.sig_done.connect(on_done)

        def on_cancel():
            cancelled[0] = True
            worker.cancel()
            dlg.setLabelText("正在取消…")

        dlg.canceled.connect(on_cancel)
        self.btn_pack.setEnabled(False)
        self.statusBar().showMessage("正在打包（界面仍可操作）…", 0)
        worker.start()
        dlg.show()
        if wait:                    # 测试 / 命令行下要等结果
            while worker.isRunning():
                QApplication.processEvents()
                worker.wait(50)

    # ================= 标题 =================
    def update_title(self):
        t = APP_TITLE
        if self.project.file_path:
            t += f" - {os.path.basename(self.project.file_path)}"
        # #151：索引图编辑器不再给标题栏加脏标记 "*"。
        # self.dirty 仍然保留 —— 退出 / 新建 / 导入前的「是否保存」询问靠它判断，
        # 只是不在标题栏上体现。
        self.setWindowTitle(t)

    # ================= 全局“空白点击”判定（取消颜色选择用） =================
    def eventFilter(self, obj, ev):
        t = ev.type()
        # ALT 吸色：仅当鼠标悬停在画布上时，按住 ALT 进入临时吸色模式
        if t == QEvent.KeyPress and ev.key() == Qt.Key_Alt \
                and not ev.isAutoRepeat():
            if QApplication.widgetAt(QCursor.pos()) is self.canvas_panel.canvas \
                    and not self.picker_mode:
                self._alt_picker = True
                self.set_picker_mode(True)
        elif t == QEvent.KeyRelease and ev.key() == Qt.Key_Alt \
                and not ev.isAutoRepeat():
            if self._alt_picker:
                self._alt_picker = False
                self.set_picker_mode(False)
        if t == QEvent.MouseButtonPress and ev.button() == Qt.LeftButton:
            self._click_pos = ev.globalPos()
        elif t == QEvent.MouseButtonRelease and ev.button() == Qt.LeftButton:
            if (self._click_pos is not None
                    and (ev.globalPos() - self._click_pos).manhattanLength() < 6):
                self._maybe_cancel_color_sel(ev.globalPos())
            self._click_pos = None
        return super().eventFilter(obj, ev)

    @staticmethod
    def _is_interactive(w):
        while w is not None:
            if isinstance(w, (PaletteGrid, CanvasWidget, TimelineWidget,
                              QAbstractButton, QAbstractSlider, QAbstractSpinBox,
                              QLineEdit, QTreeView, QMenu, QDialog)):
                return True
            w = w.parentWidget()
        return False

    def _maybe_cancel_color_sel(self, gpos):
        grid = self.tool_panel.grid
        if not grid.sel and not self.color_isolation:
            return
        w = QApplication.widgetAt(gpos)
        if w is self.canvas_panel.canvas:
            # 画布上：只有点到图片范围之外才取消选择
            if not w.frame_hit(w.mapFromGlobal(gpos)):
                self.cancel_color_selection()
            return
        if self._is_interactive(w):
            return
        self.cancel_color_selection()

    def cancel_color_selection(self):
        self.tool_panel.grid.clear_selection()
        self.color_isolation = False
        self.canvas_panel.canvas.update()
        self.tool_panel._update_info()

    # ================= 选择 =================
    def primary_frame(self):
        if self.primary is None:
            return None
        ti, fi = self.primary
        if ti < len(self.project.tracks) and \
                self.project.tracks[ti].frame_at(fi) is not None:
            return self.primary
        return None

    def reference_frame(self):
        """画布信息/锚点显示所用的“当前帧”。"""
        prj = self.project
        pf = self.primary_frame()
        if pf and pf[1] == prj.playhead:
            return prj.tracks[pf[0]].frame_at(pf[1])
        if prj.tracks:
            ti = min(prj.current_track, len(prj.tracks) - 1)
            return prj.tracks[ti].frame_at(prj.playhead)
        return None

    def set_selection(self, sel, primary=None, track=None, keep_anchor=False):
        self.selection = set(sel)
        if primary is not None:
            self.primary = primary
            if not keep_anchor:
                self.anchor = primary
        elif self.selection:
            self.primary = sorted(self.selection)[-1]
        else:
            self.primary = None
        if track is not None:
            self.project.current_track = track
        for ti, fi in sorted(self.selection):
            f = self.project.tracks[ti].frame_at(fi)
            if f and f.palette_id:
                pal = self.project.find_palette(f.palette_id)
                if pal and pal in self.project.palettes:
                    self.browse_idx = self.project.palettes.index(pal)
                break
        self.refresh_all()

    def set_primary(self, key):
        self.primary = key
        self.refresh_all()

    def set_current_track(self, ti):
        if 0 <= ti < len(self.project.tracks):
            self.project.current_track = ti
            self.refresh_all()

    # ================= 刷新 =================
    def refresh_all(self):
        self.canvas_panel.canvas.update()
        self.canvas_panel.sync_anchor_boxes()
        self.canvas_panel.update_info()
        self.timeline_panel.widget.update()
        self.timeline_panel.sync_scroll()
        self.timeline_panel.update_stats()
        prj = self.project
        pal = self.displayed_palette()
        self.tool_panel.show_palette(pal, len(prj.palettes), self.browse_idx or 0)

    project_changed = refresh_all

    def refresh_canvases(self):
        self.canvas_panel.canvas.update()
        self.timeline_panel.widget.update()

    def sync_zoom_slider(self):
        self.canvas_panel.sync_slider()

    def sync_align_buttons(self):
        m = self.project.align_mode
        cp = self.canvas_panel
        for mode, btn in (("topleft", cp.btn_tl), ("center", cp.btn_c),
                          ("fixed", cp.btn_anchor)):
            btn.blockSignals(True)
            btn.setChecked(m == mode)
            btn.blockSignals(False)

    def set_align(self, mode):
        prj = self.project
        if prj.align_mode == mode:
            return
        self.push_undo()
        prj.align_mode = mode
        self.sync_align_buttons()
        self.refresh_all()

    def apply_anchor_from_boxes(self):
        cp = self.canvas_panel
        try:
            x = int(cp.le_x.text().strip())
            y = int(cp.le_y.text().strip())
        except ValueError:
            self.statusBar().showMessage("锚点坐标必须为整数", 3000)
            self.sync_align_buttons()
            return
        self.push_undo()
        self.project.fixed_point = [x, y]
        self.project.align_mode = "fixed"
        self.sync_align_buttons()
        self.refresh_all()

    # ================= 撤销 / 重做 =================
    def _on_tab_changed(self, i):
        """页签切换时的「懒同步」：同一 data 目录下的 levels.txt 和
        models.txt 本来就是一对，任何一边换了目录都不必立刻重载，
        等切到另一页发现不一致时才动。
        """
        w = self.tabs.widget(i)
        lp = getattr(self, "level_panel", None)
        op = getattr(self, "openbor_panel", None)
        if lp is not None and w is lp:
            try:
                lp.auto_sync()          # 还没载入过：直接跟动画页的目录
            except Exception:
                pass
            try:
                lp.lazy_follow_bor()    # 动画页换了 data 目录：静默重载
            except Exception:
                pass
        elif op is not None and w is op:
            try:
                self._lazy_follow_levels()
            except Exception:
                pass
        msp = getattr(self, "music_scene_panel", None)
        if msp is not None and w is msp:
            try:
                msp.refresh_music()     # 切到音乐/场景页：按当前 data 刷新
                msp.refresh_scenes()
            except Exception:
                pass

    def _lazy_follow_levels(self):
        """切到动画页：关卡页载入的 levels.txt 在别的 data 目录下，
        且那边有 models.txt → 重新导入（含检错）；一致就什么都不做。"""
        lp = getattr(self, "level_panel", None)
        op = getattr(self, "openbor_panel", None)
        if lp is None or op is None or not getattr(lp, "levels_path", ""):
            return
        dd = os.path.dirname(os.path.abspath(lp.levels_path))
        cur = getattr(op, "data_dir", "") or ""
        if not cur or os.path.abspath(cur) == dd:
            return
        if not os.path.exists(os.path.join(dd, "models.txt")):
            return
        op.import_folder(dd)

    def push_undo(self):
        self.dirty = True
        self.update_title()
        self.undo_mgr.push(self.project.to_dict())

    def _bor_active(self):
        """当前标签页是不是 OpenBOR 动画编辑。"""
        return self.tabs.currentWidget() is self.openbor_panel

    def undo(self):
        """Ctrl+Z：按当前标签页分发。"""
        lp = getattr(self, "level_panel", None)
        if lp is not None and self.tabs.currentWidget() is lp:
            lp.undo()
            return
        if self._bor_active():
            p = self.openbor_panel
            fw = QApplication.focusWidget()
            in_txt = p._mode == p.MODE_TEXT or (
                fw is not None
                and (fw is p.txt_edit or p.txt_edit.isAncestorOf(fw)))
            if in_txt:
                p.undo_text()
            else:
                p.undo_edit()
            return
        st = self.undo_mgr.undo(self.project.to_dict())
        if st is None:
            self.statusBar().showMessage("没有可撤销的操作", 2000)
            return
        self._restore(st)

    def redo(self):
        """Ctrl+Shift+Z / Ctrl+Y：同样按当前标签页分发。"""
        lp = getattr(self, "level_panel", None)
        if lp is not None and self.tabs.currentWidget() is lp:
            lp.redo()
            return
        if self._bor_active():
            p = self.openbor_panel
            fw = QApplication.focusWidget()
            in_txt = p._mode == p.MODE_TEXT or (
                fw is not None
                and (fw is p.txt_edit or p.txt_edit.isAncestorOf(fw)))
            if in_txt:
                p.redo_text()
            else:
                p.redo_edit()
            return
        st = self.undo_mgr.redo(self.project.to_dict())
        if st is None:
            self.statusBar().showMessage("没有可重做的操作", 2000)
            return
        self._restore(st)

    def _restore(self, state, keep_view=True):
        c = self.canvas_panel.canvas
        w = self.timeline_panel.widget
        view = (c.scale, QPointF(c.pan), w.cell_w, w.track_h)
        mutes = [t.muted for t in self.project.tracks]  # 静音不可回溯：保留现状
        self.project = Project.from_dict(state)
        for i, t in enumerate(self.project.tracks):
            if i < len(mutes):
                t.muted = mutes[i]
        self.cache.clear()
        self.selection.clear()
        self.primary = self.anchor = None
        self.browse_idx = None
        self.palette_highlight = None
        self.color_isolation = False
        self.stroke = None
        self.timeline_panel.widget.stop()
        self.apply_ui_state()
        if keep_view:
            c.scale, c.pan, w.cell_w, w.track_h = view
            self.canvas_panel.sync_slider()
        self.project_panel.set_roots(self.project.folder_roots)
        self.refresh_all()

    # ================= 新建 / 保存 / 导入工程 =================
    def new_project(self):
        if self.dirty:
            box = QMessageBox(self)
            box.setWindowTitle("新建工程")
            box.setText("当前工程有未保存的修改。")
            box.setInformativeText("是否保存这些修改？")
            b_save = box.addButton("保存修改", QMessageBox.AcceptRole)
            b_dis = box.addButton("放弃修改", QMessageBox.DestructiveRole)
            b_can = box.addButton("取消", QMessageBox.RejectRole)
            box.setDefaultButton(b_save)
            box.exec_()
            c = box.clickedButton()
            if c == b_can:
                return
            if c == b_save:
                self.save_project()
                if self.dirty:
                    return
        self._reset_project()

    def _reset_project(self):
        self.project = Project()
        self.cache.clear()
        self.undo_mgr.clear()
        self.selection.clear()
        self.primary = self.anchor = None
        self.browse_idx = None
        self.palette_highlight = None
        self.color_isolation = False
        self.stroke = None
        self.dirty = False
        w = self.timeline_panel.widget
        w.stop()
        w.scroll_x = 0
        w.scroll_y = 0
        self.project_panel.set_roots([])
        self.apply_ui_state()
        self.refresh_all()
        self.update_title()
        self.statusBar().showMessage("已新建工程", 2000)

    def collect_ui_state(self):
        c = self.canvas_panel.canvas
        w = self.timeline_panel.widget
        self.project.ui = {"scale": c.scale, "pan": [c.pan.x(), c.pan.y()],
                           "cell_w": w.cell_w, "track_h": w.track_h}

    def apply_ui_state(self):
        ui = self.project.ui or {}
        c = self.canvas_panel.canvas
        c.scale = ui.get("scale", 1.0)
        c.pan = QPointF(*ui.get("pan", [0.0, 0.0]))
        w = self.timeline_panel.widget
        w.cell_w = ui.get("cell_w", 46)
        w.track_h = ui.get("track_h", 52)
        self.canvas_panel.sync_slider()
        self.sync_align_buttons()

    def on_save_hotkey(self):
        """Ctrl+S：按当前标签页决定存什么。

        OpenBOR 动画页 → 存角色 TXT；关卡页 → 存**当前这一关的 TXT**
        （不是工程文件；关卡顺序表 levels.txt 走面板上的「保存列表」）；
        索引图页 → 存工程。
        """
        cur = self.tabs.currentWidget()
        if cur is self.openbor_panel:
            self.openbor_panel.save_hotkey()
        elif cur is self.level_panel:
            self.level_panel.save_hotkey()
        else:
            self.save_project()

    def save_project(self):
        path = self.project.file_path
        if not path:
            path, _ = QFileDialog.getSaveFileName(
                self, "保存工程", "", f"格斗工程文件 (*{EXT})")
        if not path:
            return
        if not path.endswith(EXT):
            path += EXT
        base = os.path.dirname(os.path.abspath(path))
        mig = os.path.join(base, os.path.splitext(os.path.basename(path))[0] + "_temp")
        mapping = {}
        for t in self.project.tracks:
            for f in t.frames:
                if f and f.source_path and self.is_temp(f.source_path):
                    if f.source_path not in mapping:
                        os.makedirs(mig, exist_ok=True)
                        np = os.path.join(mig, os.path.basename(f.source_path))
                        if not os.path.exists(np):
                            shutil.copy2(f.source_path, np)
                        mapping[f.source_path] = np
                    f.source_path = mapping[f.source_path]
        for rec in self.project.registry.values():
            if rec.get("conv") in mapping:
                rec["conv"] = mapping[rec["conv"]]
        self.collect_ui_state()
        self.project.file_path = path
        raw = json.dumps(self.project.to_dict(base=base)).encode("utf-8")
        with open(path, "wb") as fp:
            fp.write(MAGIC + zlib.compress(raw, 9))
        self.dirty = False
        self.update_title()
        self.flush_trash()
        self.statusBar().showMessage(f"工程已保存: {path}", 4000)

    def load_project_dialog(self):
        if self.dirty:
            box = QMessageBox(self)
            box.setWindowTitle("导入工程")
            box.setText("当前工程有未保存的修改。")
            box.setInformativeText("是否先保存这些修改？")
            b_save = box.addButton("保存修改", QMessageBox.AcceptRole)
            b_dis = box.addButton("放弃修改", QMessageBox.DestructiveRole)
            b_can = box.addButton("取消", QMessageBox.RejectRole)
            box.exec_()
            c = box.clickedButton()
            if c == b_can:
                return
            if c == b_save:
                self.save_project()
                if self.dirty:
                    return
        path, _ = QFileDialog.getOpenFileName(self, "导入工程", "",
                                              f"格斗工程文件 (*{EXT})")
        if path:
            self.load_project(path)

    def load_project(self, path):
        try:
            with open(path, "rb") as fp:
                data = fp.read()
            if not data.startswith(MAGIC):
                raise ValueError("不是有效的工程文件")
            d = json.loads(zlib.decompress(data[len(MAGIC):]).decode("utf-8"))
        except Exception as ex:
            QMessageBox.warning(self, "导入工程", f"读取失败: {ex}")
            return
        self.project = Project.from_dict(d, base=os.path.dirname(os.path.abspath(path)))
        self.project.file_path = path
        self.cache.clear()
        self.undo_mgr.clear()
        self.selection.clear()
        self.primary = self.anchor = None
        self.browse_idx = None
        self.palette_highlight = None
        self.color_isolation = False
        self.stroke = None
        self.dirty = False
        self.timeline_panel.widget.stop()
        self.apply_ui_state()
        self.project_panel.set_roots(self.project.folder_roots)
        self.refresh_all()
        self.update_title()
        self.statusBar().showMessage(f"工程已导入: {path}", 4000)

    # ================= 导入图片 / 文件夹 =================
    def import_dialog(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "导入图片", "",
            "图片文件 (*.png *.gif *.bmp *.tga *.webp *.jpg *.jpeg *.tif *.tiff *.ico);;所有文件 (*)")
        if paths:
            self.import_images(paths)

    def open_folder(self):
        d = QFileDialog.getExistingDirectory(self, "打开文件夹")
        if not d:
            return
        ap = os.path.abspath(d)
        if ap in self.project.folder_roots:
            self.statusBar().showMessage("该文件夹已在列表中", 2000)
            return
        self.push_undo()
        self.project.folder_roots.append(ap)
        self.project_panel.add_root(ap)

    def remove_folder_root(self, path):
        if path in self.project.folder_roots:
            self.push_undo()
            self.project.folder_roots.remove(path)

    def import_images(self, paths, track_idx=None, start_idx=None,
                      auto=False, track_name=None):
        """导入一组图片。

        auto=True / track_name 给了 → 「在索引图编辑器打开」那条路：
        新开一条以 track_name 命名的轨道、从 0 铺起，非索引图直接自动
        量化（不弹“检测到非索引图”那个对话框），读不了的帧静默跳过。
        """
        paths = [p for p in paths if iu.is_image(p)]
        if not paths:
            return
        self.push_undo()
        prj = self.project
        if track_name is not None:
            track_idx = len(prj.tracks)
            prj.tracks.append(Track(track_name))
            if start_idx is None:
                start_idx = 0
        ti = track_idx if track_idx is not None else prj.current_track
        while ti >= len(prj.tracks):
            prj.tracks.append(Track(f"轨道{len(prj.tracks) + 1}"))
        frames, bad = [], []
        for path in paths:
            ap = os.path.abspath(path)
            rec = prj.registry.get(ap)
            if rec:
                src = rec.get("conv")
                if src and os.path.exists(src):
                    frames.append(FrameData(src, rec["pal"], iu.image_size(src)))
                    continue
                try:
                    im = iu.load(ap)
                except Exception:
                    continue
                if iu.palette_colors(im) is not None:
                    frames.append(FrameData(ap, rec["pal"], im.size))
                else:
                    pal = prj.find_palette(rec["pal"])
                    q = iu.map_to_palette(im, pal.colors, pal.transparent_index)
                    tp = self.temp_store.path("conv")
                    q.save(tp)
                    rec["conv"] = tp
                    frames.append(FrameData(tp, rec["pal"], im.size))
                continue
            try:
                im = iu.load(ap)
            except Exception as ex:
                self.statusBar().showMessage(f"无法读取 {os.path.basename(ap)}: {ex}", 4000)
                continue
            info = iu.palette_colors(im)
            if info is None:
                bad.append((ap, im.size))
            else:
                colors, tidx = info
                pal, _ = prj.add_palette(colors, tidx)
                prj.registry[ap] = {"pal": pal.id, "conv": None}
                frames.append(FrameData(ap, pal.id, im.size))
        if bad:
            if auto:
                # 静默处理：读不了 / 量化不了的帧直接跳过，不打断
                for ap, size in bad:
                    try:
                        q = iu.quantize_to_indexed(iu.load(ap))
                        colors, tidx = iu.palette_colors(q)
                        pal, _ = prj.add_palette(colors, tidx)
                        tp = self.temp_store.path("conv")
                        q.save(tp)
                        prj.registry[ap] = {"pal": pal.id, "conv": tp}
                        frames.append(FrameData(tp, pal.id, size))
                    except Exception:
                        continue
            else:
                from sprite_ui import NonIndexedDialog, PaletteAssignDialog
                dlg = NonIndexedDialog(self, len(paths), len(bad))
                dlg.exec_()
                if dlg.choice == NonIndexedDialog.INDEPENDENT:
                    for ap, size in bad:
                        q = iu.quantize_to_indexed(iu.load(ap))
                        colors, tidx = iu.palette_colors(q)
                        pal, _ = prj.add_palette(colors, tidx)
                        tp = self.temp_store.path("conv")
                        q.save(tp)
                        prj.registry[ap] = {"pal": pal.id, "conv": tp}
                        frames.append(FrameData(tp, pal.id, size))
                elif dlg.choice == NonIndexedDialog.ASSIGN:
                    dlg2 = PaletteAssignDialog(self, self,
                                               [p for p, _ in bad])
                    dlg2.exec_()
                    sizes = dict(bad)
                    for ap, (tp, pid) in dlg2.results.items():
                        prj.registry[ap] = {"pal": pid, "conv": tp}
                        frames.append(FrameData(tp, pid, sizes[ap]))
        if frames:
            track = prj.tracks[ti]
            idx = start_idx if start_idx is not None else len(track.frames)
            self.place_frames(track, frames, idx)
            prj.current_track = ti
            self.timeline_panel.widget.set_playhead(idx)
        self.refresh_all()

    def open_frames_in_sprite(self, paths, title=""):
        """把一批图片按**出现顺序**平铺到索引图编辑器的时间轴（新开一条轨道）。

        给 OpenBOR 页「在索引图编辑器打开」用：实体 = 它所有动画的所有帧，
        动画 = 这一条的帧。找不到 / 读不了的帧直接跳过，不弹错不报错。
        """
        paths = [p for p in (paths or []) if p and os.path.isfile(p)]
        if not paths:
            self.statusBar().showMessage("没有能打开的帧图片", 3000)
            return False
        self.import_images(paths, auto=True, track_name=title or "帧序列")
        for k in range(self.tabs.count()):
            if "索引图" in self.tabs.tabText(k):
                self.tabs.setCurrentIndex(k)
                break
        self.refresh_all()
        n = len(paths)
        self.statusBar().showMessage(
            f"已在索引图编辑器打开 {n} 张帧图片（{title}）", 4000)
        return True

    @staticmethod
    def place_frames(track, frames, idx):
        idx = max(0, idx)
        while len(track.frames) < idx:
            track.frames.append(None)
        single = len(frames) == 1
        for f in frames:
            if idx < len(track.frames) and track.frames[idx] is None and single:
                track.frames[idx] = f
            elif idx >= len(track.frames):
                track.frames.append(f)
            else:
                track.frames.insert(idx, f)
            idx += 1

    def move_frames(self, sel, target_ti, idx):
        """整体移动选区：以被拖帧（primary）为基准平移，保持相对间距。"""
        prj = self.project
        sel = {(t, f) for t, f in sel
               if t < len(prj.tracks) and prj.tracks[t].frame_at(f) is not None}
        if not sel:
            return
        if self.primary in sel:
            pti, pfi = self.primary
        else:
            pti, pfi = min(sel)
        hd = idx - pfi
        vd = target_ti - pti
        min_fi = min(fi for _, fi in sel)
        min_ti = min(ti for ti, _ in sel)
        hd = max(hd, -min_fi)
        vd = max(vd, -min_ti)
        max_ti = max(ti for ti, _ in sel)
        self.push_undo()
        while max_ti + vd >= len(prj.tracks):
            prj.tracks.append(Track(f"轨道{len(prj.tracks) + 1}"))
        moved = {}
        for ti, fi in sorted(sel):
            moved[(ti, fi)] = prj.tracks[ti].frames[fi]
            prj.tracks[ti].frames[fi] = None
        new_sel = set()
        for (ti, fi), f in sorted(moved.items(), key=lambda kv: (kv[0][0], kv[0][1])):
            nt, nf = ti + vd, fi + hd
            track = prj.tracks[nt]
            while len(track.frames) <= nf:
                track.frames.append(None)
            if track.frames[nf] is None:
                track.frames[nf] = f
            else:
                track.frames.insert(nf, f)
            new_sel.add((nt, nf))
        prj.current_track = min(target_ti, len(prj.tracks) - 1)
        self.set_selection(new_sel, primary=(pti + vd, pfi + hd))
        self.refresh_all()

    # ================= 轨道 / 帧操作 =================
    def add_track(self):
        self.push_undo()
        self.project.tracks.append(Track(f"轨道{len(self.project.tracks) + 1}"))
        self.refresh_all()

    def delete_track(self, ti):
        prj = self.project
        if len(prj.tracks) <= 1:
            QMessageBox.information(self, "删除轨道", "至少保留一条轨道。")
            return
        t = prj.tracks[ti]
        if any(f is not None for f in t.frames):
            r = QMessageBox.question(self, "删除轨道",
                                     f"轨道“{t.name}”中包含帧，确定删除？")
            if r != QMessageBox.Yes:
                return
        self.push_undo()
        prj.tracks.pop(ti)
        self.selection = {(t2 - 1 if t2 > ti else t2, f) for t2, f in self.selection
                          if t2 != ti}
        self.primary = self.anchor = None
        prj.current_track = min(prj.current_track, len(prj.tracks) - 1)
        self.refresh_all()

    def toggle_mute(self, ti):
        # 静音不是可回溯操作（不入撤销栈），但仍属于未保存修改
        t = self.project.tracks[ti]
        t.muted = not t.muted
        self.dirty = True
        self.update_title()
        self.refresh_all()

    def delete_selected(self):
        if not self.selection:
            return
        self.push_undo()
        for ti, fi in self.selection:
            t = self.project.tracks[ti]
            if 0 <= fi < len(t.frames):
                t.frames[fi] = None
        self.set_selection(set())
        self.refresh_all()

    def clear_selected(self):
        targets = [self.project.tracks[ti].frame_at(fi)
                   for ti, fi in self.selection]
        targets = [f for f in targets if f is not None]
        if not targets:
            return
        self.push_undo()
        for f in targets:
            f.cleared = True
        self.refresh_all()

    def insert_empty_after(self, ti, fi):
        t = self.project.tracks[ti]
        ref = t.frame_at(fi)
        size = ref.display_size() if ref else (64, 64)
        self.push_undo()
        while len(t.frames) <= fi:
            t.frames.append(None)
        t.frames.insert(fi + 1, FrameData(is_empty=True, orig_size=size))
        self.refresh_all()

    def insert_empty_after_primary(self):
        pf = self.primary_frame()
        if pf:
            self.insert_empty_after(*pf)

    def duplicate_after(self, ti, fi):
        t = self.project.tracks[ti]
        ref = t.frame_at(fi)
        if ref is None:
            return
        self.push_undo()
        t.frames.insert(fi + 1, ref.clone())
        self.refresh_all()

    def duplicate_primary(self):
        pf = self.primary_frame()
        if pf:
            self.duplicate_after(*pf)

    def insert_empty_at(self, ti, fi):
        self.push_undo()
        self.place_frames(self.project.tracks[ti],
                          [FrameData(is_empty=True, orig_size=(64, 64))], fi)
        self.refresh_all()

    def insert_empty_at_playhead(self):
        prj = self.project
        ref = prj.tracks[prj.current_track].frame_at(prj.playhead)
        size = ref.display_size() if ref else (64, 64)
        self.push_undo()
        self.place_frames(prj.tracks[prj.current_track],
                          [FrameData(is_empty=True, orig_size=size)], prj.playhead)
        self.refresh_all()

    def remove_gaps(self, ti):
        prj = self.project
        if not (0 <= ti < len(prj.tracks)):
            return
        t = prj.tracks[ti]
        if all(f is not None for f in t.frames):
            self.statusBar().showMessage("当前轨道没有空位", 2000)
            return
        self.push_undo()
        t.frames = [f for f in t.frames if f is not None]
        self.set_selection(set())
        self.refresh_all()

    # ================= 色表浏览 / 颜色选择 =================
    def displayed_palette(self):
        prj = self.project
        if not prj.palettes:
            self.browse_idx = None
            return None
        if self.browse_idx is None or not (0 <= self.browse_idx < len(prj.palettes)):
            self.browse_idx = min(self.browse_idx or 0, len(prj.palettes) - 1)
        return prj.palettes[self.browse_idx]

    def browse_palette(self, i):
        prj = self.project
        if 0 <= i < len(prj.palettes):
            self.browse_idx = i
            self.palette_highlight = prj.palettes[i].id
            self.refresh_all()

    def select_frames_by_palette(self):
        pal = self.displayed_palette()
        if pal is None:
            return
        sel = {(ti, fi) for ti, t in enumerate(self.project.tracks)
               for fi, f in enumerate(t.frames)
               if f is not None and f.palette_id == pal.id}
        if not sel:
            self.statusBar().showMessage("没有帧使用该颜色表", 2000)
            return
        self.set_selection(sel, primary=sorted(sel)[-1])
        self.timeline_panel.widget.setFocus()

    def on_grid_color_selected(self, idx):
        """色块选择变化：有主色块则开启画布颜色隔离，否则关闭。"""
        self.color_isolation = idx is not None
        self.canvas_panel.canvas.update()
        self.tool_panel._update_info()

    def edit_palette_color(self, idx):
        pal = self.displayed_palette()
        if pal is None:
            return
        old = pal.colors[idx]
        c = QColorDialog.getColor(QColor(*old), self, f"修改颜色 #{idx}")
        if c.isValid():
            self.push_undo()
            pal.colors[idx] = (c.red(), c.green(), c.blue())
            pal.version += 1
            self.refresh_all()

    def set_transparent_color(self):
        pal = self.displayed_palette()
        idx = self.tool_panel.grid.selected_index
        if pal is None or idx is None:
            QMessageBox.information(self, "设置为透明色",
                                    "请先在色表中单击选择一个色块。")
            return
        self.push_undo()
        pal.transparent_index = idx        # 自动取代之前的透明色
        pal.version += 1
        self.refresh_all()
        self.statusBar().showMessage(f"已将 {pal.name} 的 #{idx} 设为透明色", 3000)

    # ================= 配色表 新建 / .pal 导入导出 / 色块复制粘贴 =================
    def new_palette(self):
        prj = self.project
        name, ok = QInputDialog.getText(
            self, "新建配色表", "配色表名称:",
            text=f"颜色表{len(prj.palettes) + 1}")
        if not ok:
            return
        self.push_undo()
        # 直接创建（跳过内容去重，允许建立多张空白表再分别粘贴）
        pal = Palette([(0, 0, 0)] * 256, name.strip() or
                      f"颜色表{len(prj.palettes) + 1}", None)
        prj.palettes.append(pal)
        self.browse_idx = len(prj.palettes) - 1
        self.refresh_all()
        self.statusBar().showMessage(f"已新建 {pal.name}", 3000)

    def import_palette(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "导入色表", "",
            "配色文件 (*.pal *.act);;JASC-PAL (*.pal);;ACT 色表 (*.act);;所有文件 (*)")
        if not path:
            return
        try:
            colors = iu.load_pal_file(path)
        except Exception as ex:
            QMessageBox.warning(self, "导入配色", f"读取失败: {ex}")
            return
        self.push_undo()
        name = os.path.splitext(os.path.basename(path))[0]
        pal, created = self.project.add_palette(colors, None, name)
        self.browse_idx = self.project.palettes.index(pal)
        self.refresh_all()
        msg = f"已导入配色 {os.path.basename(path)}"
        if not created:
            msg += "（内容与现有色表相同，已复用）"
        self.statusBar().showMessage(msg, 4000)

    def export_palette(self):
        pal = self.displayed_palette()
        if pal is None:
            QMessageBox.information(self, "导出配色", "当前没有颜色表。")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出配色", pal.name + ".pal", "配色文件 (*.pal)")
        if not path:
            return
        if not path.lower().endswith(".pal"):
            path += ".pal"
        try:
            iu.save_pal_file(pal.colors, path)
        except Exception as ex:
            QMessageBox.warning(self, "导出配色", f"写入失败: {ex}")
            return
        self.statusBar().showMessage(f"已导出配色: {path}", 4000)

    def copy_swatches(self):
        pal = self.displayed_palette()
        sel = self.tool_panel.grid.sel
        if pal is None or not sel:
            self.statusBar().showMessage("没有选中的色块可复制", 2500)
            return
        # 只按选择顺序记录颜色值，不记录间隔
        self._swatch_clip = [pal.colors[i] for i in sel]
        self.statusBar().showMessage(f"已复制 {len(sel)} 个色块的颜色", 2500)

    def paste_swatches(self):
        pal = self.displayed_palette()
        if pal is None or not self._swatch_clip:
            self.statusBar().showMessage("剪贴板中没有色块颜色", 2500)
            return
        start = self.tool_panel.grid.selected_index
        if start is None:
            self.statusBar().showMessage("请先在目标色表上点击一个起始色块", 3000)
            return
        self.push_undo()
        n = 0
        for i, c in enumerate(self._swatch_clip):
            if start + i >= 256:
                break
            pal.colors[start + i] = tuple(c)
            n += 1
        pal.version += 1
        self.refresh_all()
        self.statusBar().showMessage(
            f"已把 {n} 个颜色粘贴到 {pal.name} 的 #{start} 起", 4000)

    # ================= 吸色 =================
    def set_picker_mode(self, on):
        self.picker_mode = bool(on)
        b = self.canvas_panel.canvas.btn_pick
        b.blockSignals(True)
        b.setChecked(self.picker_mode)
        b.blockSignals(False)
        self.canvas_panel.canvas.update_cursor()
        if self.picker_mode:
            self.statusBar().showMessage("吸色模式：在画布上点击一个像素", 3000)

    def apply_picked_color(self, rgb):
        pal = self.displayed_palette()
        if pal is None:
            self.statusBar().showMessage("工程中还没有颜色表", 2500)
            return
        colors = pal.colors
        if rgb in colors:
            idx = colors.index(rgb)
        else:   # 就近匹配
            idx = min(range(256),
                      key=lambda i: sum((colors[i][k] - rgb[k]) ** 2 for k in range(3)))
        self.tool_panel.grid.selected_index = idx
        self.color_isolation = True
        self.refresh_all()
        self.statusBar().showMessage(f"已吸取颜色 {rgb} → {pal.name} 色块 #{idx}", 4000)

    # ================= 合并色表 =================
    def merge_palettes(self, ask=True):
        """把选中帧用到的几个色表合并成一个。

        两件事特别小心（老版本就栽在这上头）：
          1. **透明色**：每个源色表自己的透明索引（没写就按惯例当第 0 格）
             先摊成 alpha，合并后统一落到新色表的**第 0 格** —— 所有图共用
             同一个透明索引，透明格不会再被“就近映射”成别的颜色。
          2. 不透明像素只在**非透明格**里找最近色，所以透明槽不会被某个
             真颜色占走（见 core.remap_to_palette）。

        ask=True 先弹「合并色表」对话框让用户挑颜色 / 定数量上限；
        ask=False 就是纯自动（按用到的颜色 + 按次数砍到 256）。
        """
        prj = self.project
        pals = []
        for ti, fi in sorted(self.selection):
            f = prj.tracks[ti].frame_at(fi)
            if f and f.palette_id:
                p = prj.find_palette(f.palette_id)
                if p and p not in pals:
                    pals.append(p)
        if not pals:
            QMessageBox.information(self, "合并色表", "先选中要合并的帧。")
            return
        if len(pals) < 2:
            QMessageBox.information(self, "合并色表",
                                    "选中的帧没有使用两个及以上不同的色表。")
            return
        old_ids = {p.id for p in pals}
        # ---- 1) 每个源色表：自己的透明索引 + 真正用到的索引及像素数 ----
        src_t = {p.id: (p.transparent_index
                        if p.transparent_index is not None else 0)
                 for p in pals}
        used = {p.id: {} for p in pals}          # 索引 -> 像素数
        for t in prj.tracks:
            for f in t.frames:
                if f is None or f.is_empty or f.cleared or not f.source_path:
                    continue
                if f.palette_id not in used:
                    continue
                try:
                    im = iu.load(f.source_path)
                except Exception:
                    continue
                if im.mode != "P":
                    continue
                d = used[f.palette_id]
                for v in im.getdata():
                    d[v] = d.get(v, 0) + 1
        # ---- 2) 共享透明色：按色表顺序取第一个声明了透明索引的 ----
        tcolor = None
        for p in pals:
            if p.transparent_index is not None:
                tcolor = tuple(p.colors[p.transparent_index])
                break
        if tcolor is None:                       # 都没声明 → 按惯例拿第一格
            tcolor = tuple(pals[0].colors[src_t[pals[0].id]])
        # ---- 3) 候选颜色（透明色固定排第 0，其余按出现顺序） ----
        cand, weight = [tcolor], [0]
        seen = {tcolor}
        for p in pals:
            st = src_t[p.id]
            for idx in sorted(used[p.id]):
                if idx == st:
                    weight[0] += used[p.id][idx]     # 透明格的用量记在第 0 格
                    continue
                c = tuple(p.colors[idx])
                if c in seen:
                    continue
                seen.add(c)
                cand.append(c)
                weight.append(used[p.id][idx])
        # ---- 4) 让用户挑颜色 / 定上限（#2） ----
        colors = list(cand)
        if ask:
            from sprite_ui import MergePaletteDialog
            dlg = MergePaletteDialog(self, cand, weight, tcolor,
                                     limit=min(256, len(cand)))
            if dlg.exec_() != QDialog.Accepted:
                return
            colors = dlg.result_colors()
        elif len(colors) > 256:
            order = sorted(range(len(colors)),
                           key=lambda i: (i != 0, -weight[i], i))
            keep = set(order[:256])
            colors = [colors[i] for i in range(len(colors)) if i in keep]
        if len(colors) < 2:
            QMessageBox.information(self, "合并色表",
                                    "至少要保留两种颜色（透明色 + 1）。")
            return
        # ---- 5) 建新色表：第 0 格 = 共享透明色 ----
        self.push_undo()
        new_pal, _created = prj.add_palette(colors, 0)
        tidx = new_pal.transparent_index
        for t in prj.tracks:
            for f in t.frames:
                if f is None or f.palette_id not in old_ids:
                    continue
                if f.is_empty or f.cleared or not f.source_path:
                    f.palette_id = new_pal.id
                    continue
                old = prj.find_palette(f.palette_id)
                old_src = f.source_path
                try:
                    im = iu.load(old_src)
                except Exception:
                    f.palette_id = new_pal.id
                    continue
                if im.mode == "P":
                    im = im.copy()
                    iu.apply_palette(im, old)    # 用编辑器里的颜色（可能改过）
                    st = src_t.get(old.id, 0) if old is not None else 0
                    # 索引 == 该色表的透明索引 → alpha 0；不看文件里有没有写
                    # transparency 元数据（这正是老版本把透明色换掉的原因）
                    rgba = iu.index_to_rgba(im, st)
                else:
                    rgba = im.convert("RGBA")
                q = iu.remap_to_palette(rgba, colors, tidx)
                tp = self.temp_store.path("merge")
                q.save(tp)
                f.source_path = tp
                f.palette_id = new_pal.id
                for key, rec in prj.registry.items():
                    if rec["pal"] in old_ids and (key == old_src
                                                  or rec.get("conv") == old_src):
                        rec["conv"] = tp
        for rec in prj.registry.values():
            if rec["pal"] in old_ids:
                rec["pal"] = new_pal.id
        prj.palettes = [p for p in prj.palettes
                        if p.id not in old_ids or p.id == new_pal.id]
        if new_pal in prj.palettes:
            self.browse_idx = prj.palettes.index(new_pal)
        self.refresh_all()
        self.statusBar().showMessage(
            f"已合并为 {new_pal.name}（{len(colors)} 色，透明索引 {tidx}）",
            4000)

    # ================= 铅笔工具 =================
    def set_pencil_mode(self, on):
        self.pencil_mode = bool(on)
        self.canvas_panel.canvas.update_cursor()
        self.refresh_all()
        if self.pencil_mode:
            self.statusBar().showMessage(
                f"铅笔模式（笔刷 {self.pencil_size}px）：先在色表中单击选色，"
                f"再在画布上拖动涂画；Alt+C 切回鼠标", 5000)

    def brush_offsets(self):
        """铅笔笔刷覆盖的像素偏移（size×size 的方块；size=1 就是单像素）。"""
        s = max(1, int(self.pencil_size or 1))
        c = self._brush_cache
        if c and c[0] == s:
            return c[1]
        lo = -(s // 2)
        offs = [(dx, dy) for dx in range(lo, lo + s)
                for dy in range(lo, lo + s)]
        self._brush_cache = (s, offs)
        return offs

    def set_pencil_size(self, n):
        """铅笔笔刷大小（1..64 px）；顺手记到本地设置里。"""
        n = max(1, min(64, int(n or 1)))
        # 反向同步：快捷键 / 会话恢复改了笔刷时，工具条那个数字框也要跟上
        sb = getattr(getattr(self, "tool_panel", None), "spin_brush", None)
        if sb is not None and sb.value() != n:
            sb.blockSignals(True)
            sb.setValue(n)
            sb.blockSignals(False)
        if n == self.pencil_size:
            return
        self.pencil_size = n
        self._brush_cache = None
        try:
            st = bv._load_settings()
            st["pencil_size"] = n
            bv._save_settings(st)
        except Exception:
            pass
        if self.pencil_mode:
            self.statusBar().showMessage(f"铅笔笔刷：{n} × {n} px", 2000)

    def toggle_tool(self):
        self.set_pencil_mode(not self.pencil_mode)

    def begin_stroke(self, frame):
        idx = self.tool_panel.grid.selected_index
        if idx is None:
            self.statusBar().showMessage("请先在右侧色表中单击选择一个色块", 3000)
            return False
        if frame.is_empty or frame.source_path is None:
            self.statusBar().showMessage("空帧无法涂画", 3000)
            return False
        if frame.cleared:
            self.statusBar().showMessage("该帧已被清空，无法涂画", 3000)
            return False
        try:
            im = iu.load(frame.source_path)
        except Exception:
            return False
        if im.mode != "P":
            pal = self.project.find_palette(frame.palette_id)
            im = (iu.map_to_palette(im, pal.colors, pal.transparent_index)
                  if pal else iu.quantize_to_indexed(im))
        self.push_undo()
        tp = self.temp_store.path("paint")
        im.save(tp)
        frame.source_path = tp
        self.stroke = {"im": im, "path": tp, "idx": idx, "last": None}
        self.cache.invalidate(tp)
        return True

    def paint_to(self, frame, x, y):
        st = self.stroke
        if st is None:
            return
        im = st["im"]
        w, h = im.size
        idx = st["idx"]
        offs = self.brush_offsets()
        x0, y0 = st["last"] if st["last"] else (x, y)
        for cx, cy in iu.bresenham(x0, y0, x, y):
            for dx, dy in offs:
                px, py = cx + dx, cy + dy
                if 0 <= px < w and 0 <= py < h:
                    im.putpixel((px, py), idx)
        st["last"] = (x, y)
        im.save(st["path"])
        self.cache.invalidate(st["path"])
        self.refresh_canvases()

    def end_stroke(self):
        if self.stroke:
            self.stroke = None
            self.refresh_all()

    # ================= 导出索引图 =================
    def is_temp(self, path):
        return bool(path) and os.path.abspath(path).startswith(
            os.path.abspath(self.temp_store.dir))

    def suggest_name(self, f):
        src = f.source_path
        if src:
            for key, rec in self.project.registry.items():
                if key == src or rec.get("conv") == src:
                    return os.path.splitext(os.path.basename(key))[0] + ".png"
            return os.path.splitext(os.path.basename(src))[0] + ".png"
        return "empty_frame.png"

    def export_selected(self):
        prj = self.project
        frames, seen = [], set()
        for ti, fi in sorted(self.selection):
            f = prj.tracks[ti].frame_at(fi)
            if f is not None and id(f) not in seen:
                seen.add(id(f))
                frames.append(f)
        if not frames:
            QMessageBox.information(self, "导出", "请先在轨道中选中要导出的帧。")
            return
        out_dir = QFileDialog.getExistingDirectory(self, "选择导出目录")
        if not out_dir:
            return
        self.push_undo()
        n = 0
        for f in frames:
            pal = prj.find_palette(f.palette_id) if f.palette_id else None
            out = os.path.join(out_dir, self.suggest_name(f))
            base, _ = os.path.splitext(out)
            k = 1
            while os.path.exists(out):
                out = f"{base}_{k}.png"
                k += 1
            iu.export_frame_image(f, pal, out)
            old_src = f.source_path
            if old_src and old_src != out and self.is_temp(old_src):
                self._trash.append(old_src)
            f.source_path = out
            f.crop = None
            f.cleared = False
            f.is_empty = False
            f.orig_size = iu.image_size(out)
            prj.registry[os.path.abspath(out)] = {"pal": f.palette_id, "conv": None}
            n += 1
        self.refresh_all()
        self.statusBar().showMessage(f"已导出 {n} 张索引图到 {out_dir}", 5000)

    def flush_trash(self):
        referenced = {f.source_path for t in self.project.tracks
                      for f in t.frames if f and f.source_path}
        for p in self._trash:
            if p not in referenced:
                try:
                    os.remove(p)
                except OSError:
                    pass
        self._trash.clear()

    def closeEvent(self, e):
        self.timeline_panel.widget.stop()
        self.flush_trash()
        super().closeEvent(e)


def main():
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    # Windows 任务栏按 AppUserModelID 归组：不设它会拿 python.exe 的图标
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "MoDefine.OpenBOR.Editor")
        except Exception:
            pass
    app = QApplication(sys.argv)
    # 缺省字体的英文/数字换 Times New Roman（宋体时才动，见 latin_ui_font）
    try:
        app.setFont(latin_ui_font(app.font()))
    except Exception:
        pass
    # 软件图标：ico/MoDefine.ico（封装后从 exe 旁的 ico 目录取）
    _ic = QIcon()
    try:
        _ic = QIcon(bv.res_path("ico", "MoDefine.ico"))
        if not _ic.isNull():
            app.setWindowIcon(_ic)
    except Exception:
        pass
    w = MainWindow()
    if not _ic.isNull():
        w.setWindowIcon(_ic)
    app.installEventFilter(w)   # 全局“空白点击”判定（取消颜色选择）
    w.show()
    sys.exit(app.exec_())


if __name__ == "__main__":
    main()
