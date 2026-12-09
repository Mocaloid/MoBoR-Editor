# -*- coding: utf-8 -*-
"""OpenBOR 手册查看器（内容内嵌 + QTextBrowser 原生渲染）。

不再依赖外部 OpenBORManual.html / _view.html，也不再需要 QtWebEngine：
手册正文由 manual_content.py 内嵌（gzip+base64），运行时解压后交给
QTextBrowser 原生渲染，目录 + 搜索 + 缩放都走 Qt 原生控件。
"""
import os
import re
import sys

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QColor, QFont, QTextCursor, QTextDocument
from PyQt5.QtWidgets import (QHBoxLayout, QLabel, QLineEdit, QListWidget,
                             QListWidgetItem, QPushButton, QSplitter,
                             QTextBrowser, QTextEdit, QVBoxLayout, QWidget)

from manual_content import body as _manual_body

# 打包成 exe 后：images 先找 exe 旁边（用户可自行替换 / 删除），
# 找不到再用打包进 _internal 里的那份。这里只用来解析 <img> 相对路径。
if getattr(sys, "frozen", False):
    _BASES = [os.path.dirname(os.path.abspath(sys.executable)),
              os.path.dirname(os.path.abspath(__file__))]
else:
    _BASES = [os.path.dirname(os.path.abspath(__file__))]
MANUAL_DIR = next((os.path.join(b, "manual") for b in _BASES
                   if os.path.exists(os.path.join(b, "manual"))),
                  os.path.join(_BASES[-1], "manual"))

# ---- 自制排版样式：比原始 wiki 页面清爽，层次更清楚 ----
# 注意：QTextBrowser 只支持 CSS 子集；line-height 必须用 * 选择器
# （body 上的 line-height 不会继承到子块），单位用百分比。
PAGE_CSS = """
* { line-height:175%; }
body { margin:0; padding:0 0 60px 0; background:#f7f8fa; color:#24282e;
       font-family:"Segoe UI","Microsoft YaHei",sans-serif; font-size:15px; }
#page { max-width:1080px; margin:0 auto; background:#ffffff; padding:26px 44px 60px;
        box-shadow:0 1px 4px rgba(0,0,0,.10); }
#top { border-bottom:3px solid #2f6db3; padding-bottom:10px; margin-bottom:18px; }
#top h1 { margin:0; font-size:27px; color:#1c4e8a; letter-spacing:.5px; }
#top p { margin:4px 0 0; color:#7a828e; font-size:13px; }
h1 { font-size:23px; margin:34px 0 12px; padding:6px 0 6px 12px;
     color:#1c4e8a; border-left:5px solid #2f6db3; background:#f2f6fc;
     border-radius:0 4px 4px 0; }
h2 { font-size:19px; margin:26px 0 10px; padding:4px 0 4px 10px;
     color:#25603f; border-left:4px solid #3fae5f; background:#f1faf4;
     border-radius:0 4px 4px 0; }
h3, h4 { font-size:16px; margin:20px 0 8px; color:#8a5a12; }
p { margin:8px 0; }
a { color:#2f6db3; text-decoration:none; }
a:hover { text-decoration:underline; }
ul, ol { margin:8px 0 8px 26px; padding:0; }
li { margin:3px 0; }
b, strong { color:#1c4e8a; }
hr { border:none; border-top:1px solid #e3e6ea; margin:22px 0; }
table { border-collapse:collapse; margin:12px 0; font-size:14px; width:100%; }
th { background:#eef2f8; color:#1c4e8a; font-weight:bold; }
th, td { border:1px solid #d3d8df; padding:5px 9px; vertical-align:top; }
tr:nth-child(even) td { background:#fafbfd; }
img { max-width:100%; height:auto; border:1px solid #e3e6ea;
      border-radius:4px; background:#ffffff; padding:2px; }
pre, code, tt { font-family:"Consolas","Courier New",monospace;
      font-size:13.5px; background:#f4f6f8; border:1px solid #e1e5ea;
      border-radius:4px; padding:6px 9px; color:#31506e; }
pre { white-space:pre-wrap; word-break:break-word; }
dl { margin:8px 0; }
dt { font-weight:bold; color:#1c4e8a; margin-top:8px; }
dd { margin:2px 0 2px 22px; }
.mw-editsection, #toc, .toc, .mw-jump, .printfooter, #catlinks,
.catlinks, .mw-empty-elt { display:none; }
"""

HEAD_RE = re.compile(r"<h([123])([^>]*)>(.*?)</h\1>", re.S)
ID_RE = re.compile(r'id="([^"]+)"')
# ---- 「软件介绍」章节（插在手册章节之前，同层级）----
INTRO_HTML = """
<h1><span id="intro">软件介绍</span></h1>
<p>本软件为 AI 辅助的 Vibe Coding 产物，主体代码由大模型完成，现开源发布。</p>
<h3>主力模型</h3>
<ul>
<li>DeepSeek -v4.1-Flash</li>
<li>DeepSeek -v4.1-Pro</li>
<li>Kimi K3</li>
<li>Kimi-K3.1</li>
</ul>
<h3>软件</h3>
<ul>
<li>WorkBuddy</li>
<li>DeepSeek Harness</li>
</ul>
<h3>发布者</h3>
<p>Mocaloid（@全部变成MOC）</p>
<h3>链接</h3>
<ul>
<li>Github：<a href="https://github.com/Mocaloid/MoBoR-Editor">https://github.com/Mocaloid/MoBoR-Editor</a></li>
<li>Bilibili 个人主页：<a href="https://space.bilibili.com/412584320">https://space.bilibili.com/412584320</a>（疑问与 BUG 反馈请私信）</li>
</ul>
<h1><span id="manual">OpenBOR 手册</span></h1>
"""


def _strip_tags(s):
    return re.sub(r"<[^>]+>", "", s).strip()


def _headings(body):
    """[(层级, 标题文本, 锚点id)]。"""
    out = []
    for lvl, _attrs, inner in HEAD_RE.findall(body):
        if lvl == "3":
            continue
        txt = re.sub(r"\[edit\]$", "", _strip_tags(inner)).strip()
        if not txt or txt.lower() in ("contents", "openbormanual"):
            continue
        ids = ID_RE.findall(inner)
        out.append((int(lvl), txt, ids[0] if ids else ""))
    return out


def _inject_anchors(body):
    """给每个带 id 的标题前补一个 <a name=…></a> 锚点。

    QTextBrowser 的 scrollToAnchor 只认 <a name>，不认元素上的 id
    （MediaWiki 标题的 id 都写在 <span> 上），所以这里给标题注入空锚点，
    目录点击跳转才能在原生渲染下生效。
    """
    def repl(m):
        lvl, attrs, inner = m.group(1), m.group(2), m.group(3)
        ids = ID_RE.findall(inner)
        a = '<a name="%s"></a>' % ids[0] if ids else ""
        return "<h%s%s>%s%s</h%s>" % (lvl, attrs, a, inner, lvl)
    return HEAD_RE.sub(repl, body)


def build_page():
    """组合软件介绍 + 内嵌手册正文，返回 (html文本, 目录列表)。"""
    body = INTRO_HTML + _manual_body()
    toc = _headings(body)
    body = _inject_anchors(body)
    page = (
        '<!DOCTYPE html><html><head><meta charset="utf-8">'
        "<style>%s</style></head><body><div id=\"page\">"
        '<div id="top"></div>%s</div></body></html>'
        % (PAGE_CSS, body))
    return page, toc


class ManualWindow(QWidget):
    """手册窗口（独立窗口，非模态，同时只开一个）。"""

    _opened = None

    def __init__(self, parent=None):
        super().__init__(parent, Qt.Window)
        self.setWindowTitle("帮助")
        self.resize(1150, 800)
        self._zoom = 1.0
        self._matches = []          # [(start, end)] 所有匹配位置
        self._match_idx = -1        # 当前高亮到第几个
        self._last_find = ""        # 上次搜索的关键字
        page, toc = build_page()
        self.toc = toc
        self._build_ui()
        self.view.setSearchPaths([MANUAL_DIR])
        self.view.setHtml(page)

    # ---- 界面 ----
    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        for text, tip, fn in (("←", "后退", self._back),
                              ("→", "前进", self._forward)):
            b = QPushButton(text)
            b.setFixedWidth(34)
            b.setToolTip(tip)
            b.clicked.connect(fn)
            bar.addWidget(b)
        for text, tip, z in (("A-", "缩小文字", -0.1), ("A+", "放大文字", 0.1)):
            b = QPushButton(text)
            b.setFixedWidth(38)
            b.setToolTip(tip)
            b.clicked.connect(lambda _=False, d=z: self._zoom_by(d))
            bar.addWidget(b)
        self.ed_find = QLineEdit()
        self.ed_find.setPlaceholderText("搜索关键字，回车查找下一个…")
        self.ed_find.setClearButtonEnabled(True)
        self.ed_find.returnPressed.connect(self._find_next)
        self.ed_find.textChanged.connect(self._on_find_text_changed)
        bar.addWidget(self.ed_find, 1)
        b_find = QPushButton("查找")
        b_find.setToolTip("从头查找关键字")
        b_find.clicked.connect(self._find_first)
        bar.addWidget(b_find)
        b_prev = QPushButton("匹配上一条")
        b_prev.setToolTip("跳到上一个匹配")
        b_prev.clicked.connect(self._find_prev)
        bar.addWidget(b_prev)
        b_next = QPushButton("匹配下一条")
        b_next.setToolTip("跳到下一个匹配")
        b_next.clicked.connect(self._find_next)
        bar.addWidget(b_next)
        root.addLayout(bar)

        sp = QSplitter(Qt.Horizontal)
        self.toc_list = QListWidget()
        self.toc_list.setMinimumWidth(150)
        for lvl, txt, anchor in self.toc:
            it = QListWidgetItem(("　　" if lvl == 2 else "") + txt)
            it.setData(Qt.UserRole, anchor)
            f = it.font()
            f.setBold(lvl == 1)
            if lvl == 1:
                f.setPointSize(max(9, f.pointSize() + 1))
            it.setFont(f)
            self.toc_list.addItem(it)
        self.toc_list.itemClicked.connect(self._goto)
        sp.addWidget(self.toc_list)

        self.view = QTextBrowser()
        self.view.setOpenExternalLinks(True)
        sp.addWidget(self.view)
        sp.setSizes([250, 900])
        sp.setStretchFactor(0, 0)
        sp.setStretchFactor(1, 1)
        root.addWidget(sp, 1)

        self.lbl = QLabel("共 %d 个章节" % len(self.toc))
        self.lbl.setStyleSheet("color:#7a828e;font-size:12px;")
        root.addWidget(self.lbl)

    # ---- 交互 ----
    def _goto(self, it):
        anchor = it.data(Qt.UserRole)
        if not anchor:
            return
        self.view.scrollToAnchor(anchor)
        self.view.setFocus()

    def _collect_matches(self, t):
        """收集文档里所有不区分大小写的匹配位置 [(start, end), ...]。"""
        doc = self.view.document()
        matches = []
        if not t:
            return matches
        cur = QTextCursor(doc)
        cur.movePosition(QTextCursor.Start)
        tlow = t.lower()
        while True:
            # 用 QTextDocument.find 逐个找；不区分大小写
            cur = doc.find(t, cur, QTextDocument.FindFlags())
            if cur.isNull():
                break
            start, end = cur.selectionStart(), cur.selectionEnd()
            if start == end:
                break
            matches.append((start, end))
            cur.setPosition(end)
        return matches

    def _apply_marks(self, current=None):
        """把匹配项全部标成黄底 + 红字加粗；current 是当前项下标。"""
        doc = self.view.document()
        sels = []
        cur_start = None
        for i, (start, end) in enumerate(self._matches):
            c = QTextCursor(doc)
            c.setPosition(start)
            c.setPosition(end, QTextCursor.KeepAnchor)
            sel = QTextEdit.ExtraSelection()
            sel.cursor = c
            is_cur = (i == current)
            # 当前项用稍深的黄，其余统一亮黄；红字加粗
            sel.format.setBackground(QColor(255, 200, 0) if is_cur
                                     else QColor(255, 235, 59))
            sel.format.setForeground(QColor(196, 24, 24))
            sel.format.setFontWeight(QFont.Bold)
            sels.append(sel)
            if is_cur:
                cur_start = start
        self.view.setExtraSelections(sels)
        if cur_start is not None:
            c = QTextCursor(doc)
            c.setPosition(cur_start)      # 只定位不选，选中由 ExtraSelection 呈现
            self.view.setTextCursor(c)
            self.view.ensureCursorVisible()

    def _do_search(self, step):
        """step: 1 = 下一个，-1 = 上一个，0 = 从头。"""
        t = self.ed_find.text().strip()
        if not t:
            self._matches = []
            self._match_idx = -1
            self.view.setExtraSelections([])
            return
        if t.lower() != self._last_find.lower():
            self._last_find = t
            self._matches = self._collect_matches(t)
            self._match_idx = -1
        if not self._matches:
            self.view.setExtraSelections([])
            self.lbl.setText("未找到 “%s”" % t)
            return
        if step == 0:
            self._match_idx = 0
        else:
            self._match_idx = (self._match_idx + step) % len(self._matches)
        self._apply_marks(self._match_idx)
        self.lbl.setText("匹配 %d / %d" % (self._match_idx + 1,
                                           len(self._matches)))

    def _find_first(self):
        self._do_search(0)

    def _find_next(self):
        self._do_search(1)

    def _find_prev(self):
        self._do_search(-1)

    def _on_find_text_changed(self, txt):
        """清空搜索框时同步清掉高亮与计数。"""
        if not txt.strip():
            self._matches = []
            self._match_idx = -1
            self._last_find = ""
            self.view.setExtraSelections([])
            self.lbl.setText("共 %d 个章节" % len(self.toc))

    def _zoom_by(self, d):
        self._zoom = min(2.4, max(0.5, round(self._zoom + d, 2)))
        f = self.view.font()
        f.setPointSizeF(max(8.0, 10.5 * self._zoom))
        self.view.setFont(f)

    def _back(self):
        self.view.backward()

    def _forward(self):
        self.view.forward()

    def closeEvent(self, e):
        ManualWindow._opened = None
        super().closeEvent(e)


def show_manual(parent=None):
    """打开（或唤醒）手册窗口。"""
    w = ManualWindow._opened
    if w is not None:
        try:
            w.raise_()
            w.activateWindow()
            return w
        except RuntimeError:
            ManualWindow._opened = None
    w = ManualWindow(parent)
    ManualWindow._opened = w
    w.show()
    return w
