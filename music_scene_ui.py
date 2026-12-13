# -*- coding: utf-8 -*-
"""音乐/场景编辑标签页。

左半：data/music 里 .bor 音乐 —— 列表 / 刷新 / 添加（.bor/.wav 转 bor）/
重命名 / 波形显示 / 试听（空格播放暂停，Ctrl+空格循环）/ 头部隐藏信息。
右半：data/scenes 里场景 txt —— 列表 / 逐行编辑（增删改）/ 引用 gif 预览
（画布 + 时间轴，空格播放，Ctrl+空格循环，显示每帧间隔）。
"""
import os
import struct
import tempfile
import time

from PyQt5.QtCore import (QPointF, QRect, QRectF, Qt, QThread, QTimer,
                          QUrl, pyqtSignal)
from PyQt5.QtGui import (QColor, QFont, QImageReader, QPainter, QPen)
from PyQt5.QtWidgets import (QApplication, QComboBox, QDialog, QFileDialog,
                             QHBoxLayout, QInputDialog, QLabel, QLineEdit,
                             QListWidget,
                             QListWidgetItem, QMessageBox, QProgressBar,
                             QPushButton,
                             QSplitter, QVBoxLayout, QWidget)

# ---------------- .bor 音乐解析（原 bor_music.py） -------------
# 头 160 字节：identifier[16] + artist[64] + title[64] +
# version/frequency/channels/datastart，之后是 IMA ADPCM。
BOR_HEADER = b"BOR music"

_index_table = [-1, -1, -1, -1, 2, 4, 6, 8,
                -1, -1, -1, -1, 2, 4, 6, 8]
_stepsize = [7, 8, 9, 10, 11, 12, 13, 14, 16, 17,
             19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
             50, 55, 60, 66, 73, 80, 88, 97, 107, 118,
             130, 143, 157, 173, 190, 209, 230, 253, 279, 307,
             337, 371, 408, 449, 494, 544, 598, 658, 724, 796,
             876, 963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066,
             2272, 2499, 2749, 3024, 3327, 3660, 4026, 4428, 4871, 5358,
             5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487, 12635, 13899,
             15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767]


def _cstr(b):
    """C 字符串：截到第一个 \\0，utf-8 解码（失败退回 latin-1）。"""
    b = b.split(b"\0", 1)[0].strip()
    try:
        return b.decode("utf-8")
    except UnicodeDecodeError:
        return b.decode("latin-1", errors="replace")


def parse_bor_header(data):
    """解析 .bor 头；不是 .bor 返回 None。"""
    if len(data) < 160 or not data.startswith(BOR_HEADER):
        return None
    artist = _cstr(data[16:80])
    title = _cstr(data[80:144])
    try:
        version, frequency, channels, datastart = \
            struct.unpack("<IIII", data[144:160])
    except struct.error:
        return None
    return {"artist": artist, "title": title, "version": version,
            "frequency": frequency, "channels": channels,
            "datastart": datastart}


def adpcm_decode(data, stride=1, progress=None):
    """IMA ADPCM 单声道解码，返回 16 位样本列表。

    stride>1：每 stride 个样本只保留一个（波形显示用，大幅省内存）。
    增量表和索引表预计算成 89x16 两张查找表，解码只剩查表+加减。
    progress：每处理 65536 字节回调一次 (已处理字节, 总字节)，
    用来报进度 / 周期性让出 GIL（长歌解码时不卡界面）。
    """
    out = []
    index = 0
    valpred = 0
    diff = _DIFF
    idxt = _IDX
    ap = out.append
    n = 0
    total = len(data)
    for i, byte in enumerate(data):
        if progress is not None and (i & 0xFFFF) == 0:
            progress(i, total)
        hi = byte >> 4
        valpred += diff[index][hi]
        if valpred > 32767:
            valpred = 32767
        elif valpred < -32768:
            valpred = -32768
        index = idxt[index][hi]
        n += 1
        if n % stride == 0:
            ap(valpred)
        lo = byte & 0xF
        valpred += diff[index][lo]
        if valpred > 32767:
            valpred = 32767
        elif valpred < -32768:
            valpred = -32768
        index = idxt[index][lo]
        n += 1
        if n % stride == 0:
            ap(valpred)
    return out


def adpcm_decode_stereo(data, stride=1, progress=None):
    """IMA ADPCM 双声道解码，返回交错 16 位样本 [L0, R0, L1, R1, ...]。

    照 adpcm.c 的 adpcm_decode_stereo：每字节 = 左(高 nibble) +
    右(低 nibble)，左右各一套预测状态（valpred/index 互不影响）。
    stride>1：每 stride **帧**保留一帧（左右两个样本一起留）。
    """
    out = []
    il = 0
    ir = 0
    vl = 0
    vr = 0
    diff = _DIFF
    idxt = _IDX
    ap = out.append
    n = 0
    total = len(data)
    for i, byte in enumerate(data):
        if progress is not None and (i & 0xFFFF) == 0:
            progress(i, total)
        hi = byte >> 4
        vl += diff[il][hi]
        if vl > 32767:
            vl = 32767
        elif vl < -32768:
            vl = -32768
        il = idxt[il][hi]
        lo = byte & 0xF
        vr += diff[ir][lo]
        if vr > 32767:
            vr = 32767
        elif vr < -32768:
            vr = -32768
        ir = idxt[ir][lo]
        n += 1
        if n % stride == 0:
            ap(vl)
            ap(vr)
    return out


# 预计算增量/索引查找表（88 个 index 状态 × 16 个 nibble 值）
_DIFF = [[0] * 16 for _ in range(89)]
_IDX = [[0] * 16 for _ in range(89)]
for _i in range(89):
    _step = _stepsize[_i]
    for _nb in range(16):
        _delta = _nb & 7
        _sign = _nb & 8
        _vpd = _step >> 3
        if _delta & 4:
            _vpd += _step
        if _delta & 2:
            _vpd += _step >> 1
        if _delta & 1:
            _vpd += _step >> 2
        _DIFF[_i][_nb] = -_vpd if _sign else _vpd
        _IDX[_i][_nb] = max(0, min(88, _i + _index_table[_nb]))


def bor_info(path):
    """读 .bor 头部信息；返回 dict（artist/title/frequency/channels/时长秒）。"""
    try:
        with open(path, "rb") as fp:
            head = fp.read(160)
        size = os.path.getsize(path)
    except OSError:
        return None
    info = parse_bor_header(head)
    if info is None:
        return None
    rate = info["frequency"] or 22050
    ch = info["channels"] or 1
    data_len = max(0, size - info["datastart"])
    samples = data_len * 2           # 4bit/样本
    if ch > 1:
        samples //= ch
    info["duration"] = samples / rate if rate else 0.0
    return info


def bor_to_pcm(path):
    """读 .bor → (样本列表, 采样率, 声道数)；不是 .bor 返回 (None, 0, 0)。"""
    try:
        with open(path, "rb") as fp:
            data = fp.read()
    except OSError:
        return None, 0, 0
    info = parse_bor_header(data)
    if info is None:
        return None, 0, 0
    rate = info["frequency"] or 22050
    ch = info["channels"] or 1
    body = data[info["datastart"]:]
    if ch >= 2:
        # 双声道：每字节 = 左(高 nibble) + 右(低 nibble)，输出交错样本
        samples = adpcm_decode_stereo(body)
    else:
        samples = adpcm_decode(body)
    return samples, rate, ch


def pcm_to_wav_bytes(samples, rate, channels=1):
    """样本列表 → 16 位 wav 字节（双声道传交错样本 + channels=2）。"""
    n = len(samples)
    data = struct.pack("<%dh" % n, *samples)
    header = struct.pack("<4sI4s4sIHHIIHH4sI",
                         b"RIFF", 36 + len(data), b"WAVE", b"fmt ",
                         16, 1, channels, rate, rate * 2 * channels,
                         2 * channels, 16,
                         b"data", len(data))
    return header + data


def bor_to_temp_wav(path):
    """.bor → 临时 wav 文件；返回路径或 None。"""
    samples, rate, ch = bor_to_pcm(path)
    if samples is None or not samples:
        return None
    tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    tmp.write(pcm_to_wav_bytes(samples, rate, max(1, ch)))
    tmp.close()
    return tmp.name


def waveform_envelope(samples, cols=600):
    """把样本抽成每列 (min, max) 包络，用于波形显示。"""
    n = len(samples)
    if n == 0:
        return []
    out = []
    per = max(1, n // cols)
    for c in range(0, n, per):
        chunk = samples[c:c + per]
        out.append((min(chunk), max(chunk)))
    return out


def adpcm_encode(samples):
    """IMA ADPCM 单声道编码（照 adpcm.c 的 adpcm_encode_mono）。"""
    out = bytearray()
    index = 0
    valprev = 0
    outputbuffer = 0
    bufferstep = 1
    for val in samples:
        diff = val - valprev
        sign = 8 if diff < 0 else 0
        if sign:
            diff = -diff
        step = _stepsize[index]
        delta = 0
        vpdiff = step >> 3
        if diff >= step:
            delta = 4
            diff -= step
            vpdiff += step
        step >>= 1
        if diff >= step:
            delta |= 2
            diff -= step
            vpdiff += step
        step >>= 1
        if diff >= step:
            delta |= 1
            vpdiff += step
        if sign:
            valprev -= vpdiff
        else:
            valprev += vpdiff
        valprev = max(-32768, min(32767, valprev))
        delta |= sign
        index += _index_table[delta]
        index = max(0, min(88, index))
        if bufferstep:
            outputbuffer = (delta << 4) & 0xF0
        else:
            out.append((delta & 0x0F) | outputbuffer)
        bufferstep = not bufferstep
    if not bufferstep:
        out.append(outputbuffer)
    return bytes(out)


def wav_to_bor(src, dst, title=""):
    """.wav → .bor（16 位 PCM 单声道 IMA ADPCM + 160 字节头）。

    失败返回错误字符串，成功返回 None。
    """
    try:
        import wave
        w = wave.open(src, "rb")
    except Exception:
        return "不是可读的 wav 文件"
    try:
        rate = w.getframerate()
        ch = w.getnchannels()
        width = w.getsampwidth()
        n = w.getnframes()
        frames = w.readframes(n)
    except Exception:
        return "wav 读取失败"
    finally:
        try:
            w.close()
        except Exception:
            pass
    if width == 2:
        samples = struct.unpack("<%dh" % (len(frames) // 2), frames)
    elif width == 1:
        samples = [(b - 128) << 8 for b in frames]
    else:
        return "只支持 8/16 位 PCM wav"
    if ch == 2:
        samples = [(samples[i] + samples[i + 1]) // 2
                   for i in range(0, len(samples) - 1, 2)]
    if not samples:
        return "wav 没有数据"
    rate = max(11025, min(44100, rate))     # 引擎只认 11025~44100
    data = adpcm_encode(samples)
    ident = BOR_HEADER + b"\0" * 7
    artist = "MoBoR-Editor".encode("ascii", "replace")[:64].ljust(64, b"\0")
    ttl = (title or os.path.splitext(os.path.basename(src))[0])
    ttl = ttl.encode("utf-8", "replace")[:64].ljust(64, b"\0")
    header = ident + artist + ttl + struct.pack("<IIII", 0x00010000, rate, 1,
                                                160)
    try:
        with open(dst, "wb") as fp:
            fp.write(header)
            fp.write(data)
    except OSError as ex:
        return str(ex)
    return None

try:
    from PyQt5.QtMultimedia import QMediaContent, QMediaPlayer, QSoundEffect
except Exception:                                    # pragma: no cover
    QMediaContent = None
    QMediaPlayer = None
    QSoundEffect = None

try:
    from openbor_ui import get_volume
except Exception:                                    # pragma: no cover
    def get_volume():
        return 0.4

# 场景 txt 允许的命令（取自 OpenBOR 手册的 LEVELS.txt 章节）
SCENE_CMDS = [
    ("background", "背景图（gif/png，路径相对 data/）"),
    ("bglayer", "背景层（带 z 坐标、速度比）"),
    ("layer", "图层（x z 路径 视差）"),
    ("fglayer", "前景层"),
    ("panel", "面板图（相对 data/bgs/）"),
    ("frontpanel", "前景面板"),
    ("order", "图层顺序（如 a b c）"),
    ("direction", "卷轴方向（rightleft/leftright/updown/downup）"),
    ("at", "关卡滚动位置（等待前生成）"),
    ("wait", "等待所有实体离屏后过关"),
    ("spawn1", "玩家 1 出场位置（name / none）"),
    ("spawn2", "玩家 2 出场位置"),
    ("spawn3", "玩家 3 出场位置"),
    ("spawn4", "玩家 4 出场位置"),
    ("spawn", "敌人/物品生成（name coords at）"),
    ("group", "组（数量 速度）"),
    ("light", "灯光（x z 范围 颜色）"),
    ("shadowcolor", "阴影颜色（rgb）"),
    ("rock", "石头（上下卷轴锁）"),
    ("water", "水面（路径 波动）"),
    ("scrolling", "卷轴速度"),
    ("scrollspeed", "卷轴速度倍率"),
    ("settime", "限时（秒）"),
    ("notime", "无时间限制"),
    ("noreset", "玩家死亡不重置位置"),
    ("noslow", "禁用慢动作"),
    ("nosave", "本关不可存档"),
    ("type", "关卡类型（normal/riding/boat/raft/…）"),
    ("cameraoffset", "摄像机偏移（x z）"),
    ("cameratype", "摄像机类型（0/1）"),
    ("wall", "墙（x z 上/下偏移 depth）"),
    ("hole", "洞（x z width depth 类型）"),
    ("endhole", "洞的出口"),
    ("update", "脚本触发（脚本名）"),
    ("updatescript", "关卡更新脚本"),
    ("keyscript", "按键脚本"),
    ("splash", "开场画面"),
]


class _DecodeThread(QThread):
    """后台解码 .bor → 波形包络，避免大文件卡界面。

    波形只保留每 WAVE_STRIDE 个样本（约 1/10），解码本身用预计算
    查找表，大文件也能秒出。
    """
    done = pyqtSignal(str, list, int, float)
    WAVE_STRIDE = 100

    def __init__(self, path):
        super().__init__()
        self.path = path

    def run(self):
        try:
            with open(self.path, "rb") as fp:
                data = fp.read()
        except OSError:
            self.done.emit(self.path, [], 0, 0.0)
            return
        info = parse_bor_header(data)
        if info is None:
            self.done.emit(self.path, [], 0, 0.0)
            return
        rate = info["frequency"] or 22050
        ch = info["channels"] or 1
        body = data[info["datastart"]:]

        def yield_gil(_i, _n):
            time.sleep(0)       # 周期性让出 GIL：长歌解码时主界面不卡

        if ch >= 2:
            samples = adpcm_decode_stereo(body, stride=self.WAVE_STRIDE,
                                          progress=yield_gil)
            dur = len(body) / rate if rate else 0.0    # 每字节 = 一帧
        else:
            samples = adpcm_decode(body, stride=self.WAVE_STRIDE,
                                   progress=yield_gil)
            dur = len(body) * 2 / rate if rate else 0.0
        env = waveform_envelope(samples, 800)
        self.done.emit(self.path, env, rate, dur)


class _PlayLoadThread(QThread):
    """后台全量解码 .bor → 临时 wav（播放用），带进度与 GIL 让出。

    长歌（比如 4 分钟双声道 44.1kHz ≈ 2 千万样本）在主线程解码会
    卡死界面好几秒；挪到线程里 + 每 64KB 让出一次 GIL + 进度条，
    界面始终能响应。
    """
    done = pyqtSignal(str, str)         # (bor 路径, 临时 wav)
    prog = pyqtSignal(int)              # 0~100

    def __init__(self, path):
        super().__init__()
        self.path = path

    def run(self):
        try:
            with open(self.path, "rb") as fp:
                data = fp.read()
        except OSError:
            self.done.emit("", "")
            return
        info = parse_bor_header(data)
        if info is None:
            self.done.emit("", "")
            return
        rate = info["frequency"] or 22050
        ch = info["channels"] or 1
        body = data[info["datastart"]:]
        last = [-1]

        def prog(i, n):
            time.sleep(0)
            pct = int(i * 100 / max(1, n))
            if pct != last[0]:
                last[0] = pct
                self.prog.emit(pct)

        if ch >= 2:
            samples = adpcm_decode_stereo(body, progress=prog)
            wav_bytes = pcm_to_wav_bytes(samples, rate, 2)
        else:
            samples = adpcm_decode(body, progress=prog)
            wav_bytes = pcm_to_wav_bytes(samples, rate, 1)
        tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
        tmp.write(wav_bytes)
        tmp.close()
        self.done.emit(self.path, tmp.name)


class WaveformView(QWidget):
    """波形 + 时间轴：包络、秒刻度、播放游标；点按跳转播放位置。"""

    def __init__(self):
        super().__init__()
        self.env = []
        self.dur = 0.0
        self.cursor = 0.0          # 0~1
        self.seek_to = None        # 点击/拖动跳转回调（秒）
        self._drag_seek = False
        # 播放轴要能拿到焦点：点一下波形，空格键就按“音乐侧”判断
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMinimumHeight(96)

    def set_env(self, env, dur=0.0):
        self.env = env
        self.dur = dur
        self.cursor = 0.0
        self.update()

    def set_cursor(self, f):
        self.cursor = max(0.0, min(1.0, f))
        self.update()

    def _seek_at(self, x):
        t = max(0.0, min(1.0, x / max(1, self.width()))) * self.dur
        self.set_cursor(t / self.dur if self.dur else 0.0)
        if self.seek_to is not None:
            self.seek_to(t)

    def mousePressEvent(self, e):
        self.setFocus()            # 焦点落到播放轴 → 空格按音乐侧处理
        if e.button() == Qt.LeftButton and self.dur > 0 and self.env:
            self._drag_seek = True
            self._seek_at(e.x())
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e):
        if getattr(self, "_drag_seek", False):
            self._seek_at(e.x())
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        self._drag_seek = False
        super().mouseReleaseEvent(e)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(24, 27, 33))
        w = self.width()
        h = self.height()
        ruler = 18                    # 底部时间刻度带
        mid = (h - ruler) / 2
        if not self.env:
            p.setPen(QColor(120, 125, 135))
            p.drawText(self.rect(), Qt.AlignCenter, "（选中音乐后显示波形）")
            return
        p.setPen(QPen(QColor(48, 54, 64), 1))
        p.drawLine(0, int(mid), w, int(mid))
        n = len(self.env)
        colw = max(1.0, w / n)
        p.setPen(QPen(QColor(96, 190, 255), 1))
        for i, (lo, hi) in enumerate(self.env):
            x = i * colw
            y0 = mid - (hi / 32768.0) * (mid - 4)
            y1 = mid - (lo / 32768.0) * (mid - 4)
            p.drawLine(int(x), int(y0), int(x), int(y1))
        # 播放游标（播放线：可点击/拖动定位）
        cx = int(self.cursor * w)
        p.setPen(QPen(QColor(255, 200, 90), 2))
        p.drawLine(cx, 0, cx, h - ruler)
        # 时间轴刻度（按 1/2/5/10/15/30/60 秒步长自动挑）
        if self.dur > 0:
            step = 1
            for s in (2, 5, 10, 15, 30, 60, 120, 300):
                if self.dur / s <= 8:
                    step = s
                    break
                step = s
            y0 = h - ruler + 6
            p.setPen(QPen(QColor(150, 158, 170), 1))
            p.drawLine(0, h - ruler, w, h - ruler)
            for t in range(0, int(self.dur) + 1, step):
                x = t / self.dur * w
                p.drawLine(int(x), h - ruler, int(x), h - ruler + 4)
                p.setPen(QColor(150, 158, 170))
                p.drawText(QRectF(x + 2, y0, 60, 12), Qt.AlignLeft,
                           f"{t // 60}:{t % 60:02d}")


class GifPreview(QWidget):
    """gif 预览：画布 + 时间轴（空格播放，Ctrl+空格循环）。"""

    def __init__(self):
        super().__init__()
        self.frames = []
        self.delays = []           # 每帧显示毫秒
        self.idx = 0
        self.playing = False
        self.loop = False
        self._t = QTimer(self)
        self._t.timeout.connect(self._tick)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.canvas = _GifCanvas(self)
        lay.addWidget(self.canvas, 1)
        self.lbl = QLabel("点击场景行里引用的 .gif 查看预览")
        lay.addWidget(self.lbl)
        self.tl = _GifTimeline(self)
        self.tl.setFixedHeight(56)
        self.tl.clicked.connect(self._jump)
        lay.addWidget(self.tl)

    def load(self, path):
        self._stop()
        reader = QImageReader(path)
        reader.setAutoTransform(True)
        frames, delays = [], []
        if reader.canRead() and reader.supportsAnimation():
            for i in range(reader.imageCount()):
                reader.jumpToImage(i)
                img = reader.read()
                if img.isNull():
                    break
                frames.append(img)
                delays.append(max(10, reader.nextImageDelay()))
        else:
            img = reader.read()
            if not img.isNull():
                frames.append(img)
                delays.append(100)
        self.frames = frames
        self.delays = delays
        self.idx = 0
        self.canvas.update()
        self.tl.set_frames(len(frames), delays)
        self.lbl.setText(
            f"{os.path.basename(path)}　{len(frames)} 帧" +
            ("" if not delays else
             "　间隔 " + "/".join(f"{d}ms" for d in delays[:8]) +
             ("…" if len(delays) > 8 else "")))

    def _tick(self):
        if not self.frames or not self.playing:
            return
        d = self.delays[self.idx] if self.idx < len(self.delays) else 100
        self.idx += 1
        if self.idx >= len(self.frames):
            if self.loop:
                self.idx = 0
            else:
                self.idx = 0        # 播完回开头，避免越界
                self._stop()
        self.canvas.update()
        self.tl.set_pos(self.idx)
        self._t.start(d)

    def _jump(self, i):
        if 0 <= i < len(self.frames):
            self.idx = i
            self.canvas.update()
            self.tl.set_pos(i)

    def toggle(self, loop):
        self.loop = loop
        if self.playing:
            self._stop()
            return
        if not self.frames:
            return
        self.playing = True
        self._tick()

    def _stop(self):
        self.playing = False
        self._t.stop()
        self.canvas.update()
        self.tl.set_pos(self.idx)


class _GifCanvas(QWidget):
    def __init__(self, host):
        super().__init__()
        self.host = host
        self.setMinimumHeight(150)

    def paintEvent(self, _e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(24, 27, 33))
        if not self.host.frames:
            return
        if self.host.idx >= len(self.host.frames):
            self.host.idx = 0
        img = self.host.frames[self.host.idx]
        scale = min(self.width() / max(1, img.width()),
                    self.height() / max(1, img.height()), 4.0)
        w, h = img.width() * scale, img.height() * scale
        x, y = (self.width() - w) / 2, (self.height() - h) / 2
        p.drawImage(QRectF(x, y, w, h), img)
        p.setPen(QColor(150, 160, 175))
        p.drawText(QRectF(4, 4, 200, 16), Qt.AlignLeft, "预览")


class _GifTimeline(QWidget):
    """gif 时间轴：帧格 + 延迟标注 + 可拖动/点击的播放线 + Ctrl 滚轮缩放。

    和动画编辑 / 索引图编辑的时间轴一样，播放线长期存在。
    """
    clicked = pyqtSignal(int)

    def __init__(self, host):
        super().__init__()
        self.host = host
        self.n = 0
        self.delays = []
        self.pos = 0
        self.cell = 46            # 单帧宽度（Ctrl+滚轮缩放 12~140）
        self.scroll = 0           # 横向滚动（内容超出时）
        self._drag = False
        # 点时间轴就拿焦点：空格按 gif 侧处理
        self.setFocusPolicy(Qt.StrongFocus)

    def set_frames(self, n, delays):
        self.n = n
        self.delays = delays
        self.pos = 0
        self.scroll = 0
        self.update()

    def set_pos(self, i):
        self.pos = i
        self._keep_visible()
        self.update()

    def _keep_visible(self):
        if not self.n:
            return
        x = self._x_of(self.pos)
        w = self.width()
        if x < 8:
            self.scroll = max(0, self.scroll + x - 8)
        elif x > w - 8:
            self.scroll = min(self._max_scroll(), self.scroll + x - (w - 8))

    def _max_scroll(self):
        return max(0, self.n * self.cell + 8 - self.width())

    def _x_of(self, i):
        return 4 + i * self.cell - self.scroll

    def _idx_at(self, x):
        if not self.n:
            return -1
        i = int((x - 4 + self.scroll) // self.cell)
        return i if 0 <= i < self.n else -1

    def paintEvent(self, _e):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(30, 33, 40))
        if not self.n:
            return
        x0 = 4 - self.scroll
        # 序号稀疏显示：窄到挤不下时每隔 step 帧标一个（1 恒显示）
        import math
        step = max(1, int(math.ceil(30.0 / max(4, self.cell))))
        for i in range(self.n):
            r = QRectF(x0 + i * self.cell, 6, self.cell - 2, 28)
            if r.right() < 0 or r.left() > self.width():
                continue
            if i == self.pos:
                p.fillRect(r, QColor(255, 200, 90))
            else:
                p.fillRect(r, QColor(58, 64, 76))
            # 间隔时间标在帧格里面（格子够宽才显示，避免挤爆）
            d = self.delays[i] if i < len(self.delays) else 0
            if self.cell >= 34:
                p.setPen(QColor(20, 22, 26))
                p.drawText(r, Qt.AlignCenter, f"{d}ms" if d else "?")
            # 帧序号标在下面：1 恒显示，其余按 step 稀疏
            if i == 0 or (i + 1) % step == 0 or i == self.n - 1:
                p.setPen(QColor(160, 170, 185))
                p.drawText(QRectF(r.left(), 36, self.cell, 14),
                           Qt.AlignCenter, str(i + 1))
        # 播放线：长期存在的标记线（当前帧左缘）
        px = self._x_of(self.pos)
        if 0 <= px <= self.width():
            p.setPen(QPen(QColor(255, 90, 90), 2))
            p.drawLine(int(px), 0, int(px), self.height())
        # 提示
        p.setPen(QColor(120, 128, 140))
        p.drawText(QRectF(4, self.height() - 14, 260, 12),
                   Qt.AlignLeft,
                   "拖动/点击播放线定位；Ctrl+滚轮缩放；Shift+滚轮左右滚动")

    def mousePressEvent(self, e):
        self.setFocus()
        if not self.n or e.button() != Qt.LeftButton:
            return
        i = self._idx_at(e.x())
        if i < 0:
            return
        self._drag = True
        self._emit(i)

    def mouseMoveEvent(self, e):
        if not self._drag:
            return
        i = self._idx_at(e.x())
        if i >= 0:
            self._emit(i)

    def mouseReleaseEvent(self, _e):
        self._drag = False

    def wheelEvent(self, e):
        if e.modifiers() & Qt.ControlModifier:
            # Ctrl+滚轮：缩放帧格，最小可以缩到 4px
            self.cell = max(4, min(140, self.cell
                                   + (8 if e.angleDelta().y() > 0 else -8)))
            self._keep_visible()
            self.update()
            e.accept()
        elif (e.modifiers() & Qt.ShiftModifier) or e.angleDelta().x() != 0:
            # Shift+滚轮，或带左右滚轮的鼠标：左右滚动时间轴
            dx = e.angleDelta().x() if e.angleDelta().x() else \
                e.angleDelta().y()
            self.scroll = max(0, min(self._max_scroll(),
                                     self.scroll - dx))
            self.update()
            e.accept()
        else:
            super().wheelEvent(e)

    def _emit(self, i):
        self.pos = i
        self.update()
        self.clicked.emit(i)


class MusicScenePanel(QWidget):
    """音乐/场景编辑标签页。"""

    def __init__(self, main):
        super().__init__()
        self.main = main
        self._player = None
        self._loop_play = False
        self._wav_tmp = None
        self._loaded_bor = ""      # 已解码进播放器的 .bor 路径（判断是否从头播）
        self._load_thread = None
        self._pending_seek = None  # 解码完成后的定位（秒）
        self._auto_play = False
        self._music_env = {}
        self._decode = None
        self._gif_widget = GifPreview()
        self._build_ui()
        self._install_keys()
        self.refresh_music()
        self.refresh_scenes()

    # ---------------- 数据目录 ----------------
    def _data_dir(self):
        p = getattr(self.main, "openbor_panel", None)
        d = getattr(p, "data_dir", "")
        return d if d and os.path.isdir(d) else ""

    def _music_dir(self):
        d = self._data_dir()
        if d:
            return os.path.join(d, "music")
        return ""

    def _scenes_dir(self):
        d = self._data_dir()
        if d:
            return os.path.join(d, "scenes")
        return ""

    # ---------------- 界面 ----------------
    def _build_ui(self):
        root = QHBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        split = QSplitter(Qt.Horizontal)

        # ===== 左半：音乐 =====
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 4, 0)
        lv.addWidget(QLabel("音乐（data/music 里的 .bor）"))
        self.lst_music = QListWidget()
        self.lst_music.itemSelectionChanged.connect(self._music_sel)
        lv.addWidget(self.lst_music, 1)
        row = QHBoxLayout()
        for t, f in (("刷新", self.refresh_music),
                     ("添加音乐…", self._add_music),
                     ("重命名", self._rename_music)):
            b = QPushButton(t)
            b.clicked.connect(f)
            row.addWidget(b)
        lv.addLayout(row)
        self.wave = WaveformView()
        self.wave.seek_to = self._seek_play
        lv.addWidget(self.wave)
        # 播放时间（像音乐播放器：当前 / 总时长）
        self.lbl_time = QLabel("0:00 / 0:00")
        self.lbl_time.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        lv.addWidget(self.lbl_time)
        # 全量解码进度条（长歌解码时可见，平时隐藏）
        self.pbar_load = QProgressBar()
        self.pbar_load.setRange(0, 100)
        self.pbar_load.setFixedHeight(10)
        self.pbar_load.setVisible(False)
        self.pbar_load.setFormat("解码中 %p%")
        lv.addWidget(self.pbar_load)
        self.lbl_info = QLabel("")
        self.lbl_info.setWordWrap(True)
        lv.addWidget(self.lbl_info)
        lv.addWidget(QLabel("空格：播放/暂停　Ctrl+空格：循环播放"))

        # ===== 右半：场景 =====
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(4, 0, 0, 0)
        rv.addWidget(QLabel("场景（data/scenes 里的 txt）"))
        top = QSplitter(Qt.Horizontal)
        # 左上：场景列表
        w1 = QWidget()
        v1 = QVBoxLayout(w1)
        v1.setContentsMargins(0, 0, 2, 0)
        self.lst_scenes = QListWidget()
        self.lst_scenes.itemSelectionChanged.connect(self._scene_sel)
        v1.addWidget(self.lst_scenes)
        b = QPushButton("刷新列表")
        b.clicked.connect(self.refresh_scenes)
        v1.addWidget(b)
        # 右上：行列表
        w2 = QWidget()
        v2 = QVBoxLayout(w2)
        v2.setContentsMargins(2, 0, 0, 0)
        self.lst_lines = QListWidget()
        self.lst_lines.itemSelectionChanged.connect(self._line_sel)
        v2.addWidget(self.lst_lines)
        row2 = QHBoxLayout()
        for t, f in (("添加行…", self._add_line),
                     ("修改…", self._edit_line),
                     ("删除行", self._del_line)):
            b = QPushButton(t)
            b.clicked.connect(f)
            row2.addWidget(b)
        v2.addLayout(row2)
        top.addWidget(w1)
        top.addWidget(w2)
        top.setSizes([220, 420])
        rv.addWidget(top, 3)
        # 下方：gif 预览（画布 + 时间轴）
        rv.addWidget(self._gif_widget, 2)
        rv.addWidget(QLabel("点击行列表里引用 .gif 的行预览；空格播放，"
                            "Ctrl+空格循环"))
        split.addWidget(left)
        split.addWidget(right)
        split.setSizes([440, 760])
        root.addWidget(split)
        self._side = {"left": left, "right": right}

    # ---------------- 音乐 ----------------
    def refresh_music(self):
        mdir = self._music_dir()
        self.lst_music.clear()
        if not mdir:
            self.lst_music.addItem("（还没导入 data 目录）")
            return
        try:
            names = sorted(f for f in os.listdir(mdir)
                           if f.lower().endswith(".bor"))
        except OSError:
            return
        for n in names:
            self.lst_music.addItem(n)

    def _music_sel(self):
        items = self.lst_music.selectedItems()
        if not items or not self._music_dir():
            return
        name = items[0].text()
        path = os.path.join(self._music_dir(), name)
        info = bor_info(path)
        if info:
            self.lbl_info.setText(
                f"采样率：{info.get('frequency')} Hz　"
                f"声道：{info.get('channels')}\n"
                f"时长：{info.get('duration'):.1f} 秒")
        else:
            self.lbl_info.setText("（不是标准 .bor 音乐）")
        self._start_decode(path)

    def _start_decode(self, path):
        if path in self._music_env:
            env, dur = self._music_env[path]
            self.wave.set_env(env, dur)
            return
        self.wave.set_env([])
        if self._decode is not None and self._decode.isRunning():
            self._decode.terminate()
        self._decode = _DecodeThread(path)
        self._decode.done.connect(self._decode_done)
        self._decode.start()

    def _decode_done(self, path, env, rate, dur):
        self._music_env[path] = (env, dur)
        items = self.lst_music.selectedItems()
        if items and os.path.join(self._music_dir(), items[0].text()) == path:
            self.wave.set_env(env, dur)

    def _cur_music_path(self):
        items = self.lst_music.selectedItems()
        mdir = self._music_dir()
        if items and mdir:
            return os.path.join(mdir, items[0].text())
        return ""

    @staticmethod
    def _fmt_time(ms):
        s = int(ms or 0) // 1000
        return "%d:%02d" % (s // 60, s % 60)

    def _toggle_play(self, loop=False):
        path = self._cur_music_path()
        if not path:
            return
        if QMediaPlayer is None:
            QMessageBox.information(self, "试听", "QtMultimedia 不可用。")
            return
        if self._player is None:
            self._player = QMediaPlayer(self)
            self._player.positionChanged.connect(self._on_play_pos)
            self._player.mediaStatusChanged.connect(self._on_play_status)
        self._loop_play = loop
        if self._player.state() == QMediaPlayer.PlayingState:
            self._player.pause()          # 再按空格 = 暂停
            return
        # 已加载同一首（暂停/停止/拖过播放线）：从当前位置接着放。
        # 注意：比较的是**已解码的 .bor 路径**，不是临时 wav——
        # 临时 wav 每次解码都会换新名字，之前拿它比较永远不相等，
        # 于是每次按空格都重新解码、从头播放。
        if self._loaded_bor == path and self._player.state() in (
                QMediaPlayer.PausedState, QMediaPlayer.StoppedState):
            self._player.play()
            return
        # 还没加载：后台全量解码（进度条 + 让 GIL），完成后自动播放
        self._auto_play = True
        self._pending_seek = None
        self._start_load(path)

    def _start_load(self, path):
        """后台解码 .bor → 临时 wav（进度条提示）。"""
        if self._load_thread is not None and self._load_thread.isRunning():
            return
        self.pbar_load.setVisible(True)
        self.pbar_load.setValue(0)
        self._load_thread = _PlayLoadThread(path)
        self._load_thread.prog.connect(self.pbar_load.setValue)
        self._load_thread.done.connect(self._on_load_done)
        self._load_thread.start()

    def _on_load_done(self, bor, tmp):
        self.pbar_load.setVisible(False)
        if not bor or not tmp:
            QMessageBox.warning(self, "试听", "解码失败。")
            return
        self._loaded_bor = bor
        self._wav_tmp = tmp
        self._player.setMedia(QMediaContent(QUrl.fromLocalFile(tmp)))
        self._player.setVolume(int(get_volume() * 100))
        if self._pending_seek is not None:
            self._player.setPosition(int(self._pending_seek * 1000))
            self._pending_seek = None
        if self._auto_play:
            self._auto_play = False
            self._player.play()

    def _on_play_pos(self, pos):
        dur = self._player.duration()
        if dur > 0:
            self.wave.set_cursor(pos / dur)
            self.lbl_time.setText("%s / %s"
                                  % (self._fmt_time(pos),
                                     self._fmt_time(dur)))

    def _on_play_status(self, st):
        if st == QMediaPlayer.EndOfMedia:
            if self._loop_play:
                self._player.setPosition(0)
                self._player.play()
            else:
                self._player.setPosition(0)
                self.wave.set_cursor(0.0)
                self.lbl_time.setText("0:00 / %s"
                                      % self._fmt_time(
                                          self._player.duration()))

    def _seek_play(self, sec):
        """拖动 / 点击播放线：从任意位置开始播（再按空格就从这里放）。"""
        p = self._player
        if p is None:
            return
        path = self._cur_music_path()
        if self._loaded_bor == path and p.duration() > 0:
            p.setPosition(int(max(0.0, sec) * 1000))
            return
        # 还没加载：后台解码，完成后定位到该秒（不自动播放）
        self._pending_seek = max(0.0, sec)
        self._auto_play = False
        self._start_load(path)

    def _add_music(self):
        mdir = self._music_dir()
        if not mdir:
            QMessageBox.information(self, "添加音乐", "请先导入 data 目录。")
            return
        paths, _ = QFileDialog.getOpenFileNames(
            self, "添加音乐（.bor / .wav）", "",
            "OpenBOR 音乐 (*.bor);;WAV 音频 (*.wav);;所有文件 (*)")
        if not paths:
            return
        for src in paths:
            base = os.path.basename(src)
            if base.lower().endswith(".bor"):
                dst = os.path.join(mdir, base)
                if os.path.abspath(src) != os.path.abspath(dst):
                    import shutil
                    try:
                        shutil.copy2(src, dst)
                    except OSError as ex:
                        QMessageBox.warning(self, "添加音乐", str(ex))
                        continue
            elif base.lower().endswith(".wav"):
                dst = os.path.join(mdir,
                                   os.path.splitext(base)[0] + ".bor")
                if os.path.exists(dst):
                    r = QMessageBox.question(
                        self, "转码", f"{dst} 已存在，覆盖吗？")
                    if r != QMessageBox.Yes:
                        continue
                err = wav_to_bor(src, dst)
                if err:
                    QMessageBox.warning(self, "转码失败", f"{base}：{err}")
                else:
                    QMessageBox.information(
                        self, "转码完成",
                        f"{base} 已转成 {os.path.basename(dst)}")
            else:
                continue
        self.refresh_music()

    def _rename_music(self):
        path = self._cur_music_path()
        if not path:
            QMessageBox.information(self, "重命名", "先选中一个音乐。")
            return
        name, ok = QInputDialog.getText(
            self, "重命名", "新文件名（保持 .bor 后缀）：",
            text=os.path.basename(path))
        if not ok or not name.strip():
            return
        name = name.strip()
        if not name.lower().endswith(".bor"):
            name += ".bor"
        dst = os.path.join(os.path.dirname(path), name)
        if os.path.abspath(dst) == os.path.abspath(path):
            return
        try:
            os.rename(path, dst)
        except OSError as ex:
            QMessageBox.warning(self, "重命名", str(ex))
            return
        self.refresh_music()

    # ---------------- 场景 ----------------
    def refresh_scenes(self):
        self.lst_scenes.clear()
        sdir = self._scenes_dir()
        if sdir and os.path.isdir(sdir):
            try:
                for f in sorted(os.listdir(sdir)):
                    if f.lower().endswith(".txt"):
                        it = QListWidgetItem(f"data/scenes/{f}")
                        it.setData(Qt.UserRole, os.path.join(sdir, f))
                        self.lst_scenes.addItem(it)
            except OSError:
                pass
        # 固定读取的其它文件（不在 scenes 里）：gif 用金色区分
        d = self._data_dir()
        for rel in ("bgs/title.gif", "bgs/titleb.gif",
                    "bgs/logo.gif", "bgs/select.gif", "bgs/unlockbg.gif"):
            if d:
                p = os.path.join(d, rel.replace("/", os.sep))
                if os.path.exists(p):
                    it = QListWidgetItem(f"data/{rel}")
                    it.setData(Qt.UserRole, p)
                    it.setData(Qt.UserRole + 1, "gif")
                    it.setForeground(QColor(255, 200, 80))
                    self.lst_scenes.addItem(it)
        if not self.lst_scenes.count():
            self.lst_scenes.addItem("（没有 scenes 目录或场景）")

    def _scene_sel(self):
        self.lst_lines.clear()
        it = self.lst_scenes.currentItem()
        if it is None:
            return
        path = it.data(Qt.UserRole)
        if not path or not os.path.exists(path):
            return
        if it.data(Qt.UserRole + 1) == "gif":
            self.lst_lines.addItem("（这是固定读取的 gif，不是场景 txt）")
            self._gif_widget.load(path)
            return
        self._scene_path = path
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fp:
                lines = fp.read().splitlines()
        except OSError:
            return
        for i, ln in enumerate(lines):
            code = ln.split("#", 1)[0].strip()
            if not code:
                continue
            item = QListWidgetItem(code)
            item.setData(Qt.UserRole, i)      # 原文行号
            # 引用了 gif 但找不到文件：整行浅红背景提示
            if ".gif" in code.lower() and self._resolve_gif(code) is None:
                item.setBackground(QColor(226, 166, 166))
            self.lst_lines.addItem(item)

    def _resolve_gif(self, text):
        """从行文本里找 gif 引用的实际路径；返回路径或 None。

        文件名是独立词，后面的参数串不参与；路径可能从 data/ 写起
        （相对游戏根），也可能省掉 bgs 目录。
        """
        d = self._data_dir()
        if not d:
            return None
        root = os.path.dirname(d)
        for tok in text.split():
            if ".gif" not in tok.lower():
                continue
            rel = tok.replace("\\", "/").strip('",')
            cands = [os.path.join(d, rel),              # 直接相对 data
                     os.path.join(root, rel),           # 带 data/ 前缀
                     os.path.join(d, "bgs", rel),
                     os.path.join(d, "bgs",
                                  os.path.basename(rel))]
            for cand in cands:
                if os.path.exists(cand):
                    return cand
        return None

    def _line_sel(self):
        it = self.lst_lines.currentItem()
        if it is None:
            return
        text = it.text()
        if ".gif" in text.lower():
            cand = self._resolve_gif(text)
            if cand is not None:
                self._gif_widget.load(cand)

    def _scene_lines(self):
        """当前场景的原文行列表。"""
        path = getattr(self, "_scene_path", "")
        if not path:
            return None, None
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fp:
                return fp.read().splitlines(), path
        except OSError:
            return None, None

    def _save_scene(self, lines, path):
        try:
            with open(path, "w", encoding="utf-8", newline="\n") as fp:
                fp.write("\n".join(lines) + "\n")
        except OSError as ex:
            QMessageBox.warning(self, "保存失败", str(ex))
            return False
        return True

    def _add_line(self):
        lines, path = self._scene_lines()
        if lines is None:
            QMessageBox.information(self, "添加行", "先选中一个场景。")
            return
        names = [c for c, _h in SCENE_CMDS]
        dlg = QDialog(self)
        dlg.setWindowTitle("添加场景行")
        v = QVBoxLayout(dlg)
        cmb = QComboBox()
        cmb.addItems(names)
        v.addWidget(cmb)
        hint = QLabel(SCENE_CMDS[0][1])
        hint.setWordWrap(True)
        v.addWidget(hint)
        cmb.currentIndexChanged.connect(
            lambda i: hint.setText(SCENE_CMDS[i][1]))
        ed = QLineEdit()
        ed.setPlaceholderText("参数（空格分隔）")
        v.addWidget(ed)
        row = QHBoxLayout()
        ok = QPushButton("添加")
        cc = QPushButton("取消")
        row.addWidget(ok)
        row.addWidget(cc)
        v.addLayout(row)
        ok.clicked.connect(dlg.accept)
        cc.clicked.connect(dlg.reject)
        if dlg.exec_() != QDialog.Accepted:
            return
        cmd = cmb.currentText()
        args = ed.text().strip()
        new = cmd if not args else f"{cmd} {args}"
        # 插到当前选中行后面（没选就追加到末尾）
        it = self.lst_lines.currentItem()
        if it is not None and it.data(Qt.UserRole) is not None:
            at = it.data(Qt.UserRole) + 1
        else:
            at = len(lines)
        lines.insert(at, new)
        if self._save_scene(lines, path):
            self._scene_sel()

    def _edit_line(self):
        lines, path = self._scene_lines()
        it = self.lst_lines.currentItem()
        if lines is None or it is None or it.data(Qt.UserRole) is None:
            QMessageBox.information(self, "修改", "先选中一行。")
            return
        idx = it.data(Qt.UserRole)
        text, ok = QInputDialog.getText(
            self, "修改行", "该行的新内容：", text=lines[idx])
        if not ok:
            return
        lines[idx] = text
        if self._save_scene(lines, path):
            self._scene_sel()

    def _del_line(self):
        lines, path = self._scene_lines()
        it = self.lst_lines.currentItem()
        if lines is None or it is None or it.data(Qt.UserRole) is None:
            QMessageBox.information(self, "删除行", "先选中一行。")
            return
        del lines[it.data(Qt.UserRole)]
        if self._save_scene(lines, path):
            self._scene_sel()

    # ---------------- 按键：空格播放（左右按焦点分区） ----------------
    # 用 QShortcut 拦截：空格按在列表控件上时会被 QAbstractItemView
    # 吃掉（选中/切换），父级 keyPressEvent 根本收不到，所以这里在
    # 事件进控件前就截下来。
    def _install_keys(self):
        from PyQt5.QtGui import QKeySequence
        from PyQt5.QtWidgets import QShortcut
        self._sc_space = QShortcut(QKeySequence(Qt.Key_Space), self)
        self._sc_space.setContext(Qt.WidgetWithChildrenShortcut)
        self._sc_space.activated.connect(self._space_pressed)
        self._sc_cspace = QShortcut(QKeySequence("Ctrl+Space"), self)
        self._sc_cspace.setContext(Qt.WidgetWithChildrenShortcut)
        self._sc_cspace.activated.connect(self._space_loop_pressed)

    def _focus_side(self):
        fw = QApplication.focusWidget()
        if fw is None:
            return ""
        if self._side["left"].isAncestorOf(fw) or fw is self._side["left"]:
            return "music"
        if self._side["right"].isAncestorOf(fw) \
                or fw is self._side["right"]:
            return "gif"
        return ""

    def _space_pressed(self):
        side = self._focus_side()
        if side == "music":
            self._toggle_play(loop=False)
        elif side == "gif":
            self._gif_widget.toggle(loop=False)

    def _space_loop_pressed(self):
        side = self._focus_side()
        if side == "music":
            self._toggle_play(loop=True)
        elif side == "gif":
            self._gif_widget.toggle(loop=True)
