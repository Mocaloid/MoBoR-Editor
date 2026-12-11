# -*- coding: utf-8 -*-
"""摔技（slam）演示与编辑窗口。

判据：动画里**调用了哪些 script 函数**（slamstart / slamstart2 /
slamstart3 …），而不是“有没有引 escript.c”——同样的函数也可能被定义
在别的 .c / .h 里。函数表见 bor_data.SLAM_FUNCS。

窗口分三块：
  1. 场景：施技者 + 受击对象，按脚本函数的顺序把整套摔技演一遍；
  2. 命令表：这个动画里所有 @cmd 调用，可以改参数 / 插入 / 删除；
  3. 日志：每一步做了什么，以及受击对象“不配合”（缺 fall / pain /
     rise）时引擎会怎么异常地把这套摔技做完。
"""
from PyQt5.QtCore import QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QBrush, QColor, QFont, QPainter, QPen
from PyQt5.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox,
                             QDialog, QDialogButtonBox, QDoubleSpinBox,
                             QFormLayout, QHBoxLayout, QHeaderView, QLabel,
                             QLineEdit, QMessageBox, QPushButton, QSlider,
                             QSpinBox, QSplitter, QTableWidget,
                             QTableWidgetItem, QTextEdit, QVBoxLayout, QWidget)

import bor_data as bd
from bor_data import Line, anim_slam_calls, canon_line
from bor_view import Actor, BorTimeline, SceneCanvas, TICK_MS


# ---------------------------------------------------------------- 常量
# damageentity 的 attack type → 受击动画（照抄引擎 engine_openbor.c 的
# pains[] 表：ATK_NORMAL=pain，ATK_NORMAL2=pain2 … ATK_NORMAL7=pain7）
ATK_VALUES = {
    "ATK_NORMAL": 0, "ATK_NORMAL1": 0, "ATK_NORMAL2": 1, "ATK_NORMAL3": 2,
    "ATK_NORMAL4": 3, "ATK_BLAST": 4, "ATK_BURN": 5, "ATK_FREEZE": 6,
    "ATK_SHOCK": 7, "ATK_STEAL": 8, "ATK_NORMAL5": 9, "ATK_NORMAL6": 10,
    "ATK_NORMAL7": 11, "ATK_NORMAL8": 12, "ATK_NORMAL9": 13,
    "ATK_NORMAL10": 14,
}
PAIN_ANIM = {0: "pain", 1: "pain2", 2: "pain3", 3: "pain4",
             4: "pain", 5: "burnpain", 6: "pain", 7: "shockpain",
             8: "pain", 9: "pain5", 10: "pain6", 11: "pain7",
             12: "pain8", 13: "pain9", 14: "pain10"}
# 击倒（drop=1）时用的是 falls[] 表：ATK_NORMAL7 → fall7（不是 fall！）
FALL_ANIM = {0: "fall", 1: "fall2", 2: "fall3", 3: "fall4",
             4: "fall", 5: "burn", 6: "fall", 7: "shock",
             8: "fall", 9: "fall5", 10: "fall6", 11: "fall7",
             12: "fall8", 13: "fall9", 14: "fall10"}

# escript 里 finish / throw 的第二个参数是“第几种”，脚本内部写死了映射
# （**不能**当成 attack type 直接查 falls 表，那样会差一位）：
#   finish：1 → ATK_NORMAL(fall)      2 → ATK_NORMAL9(fall9)
#   throw ：1 → ATK_NORMAL(fall)      2 → ATK_NORMAL9(fall9)
#           3 → ATK_NORMAL2(fall2)
FINISH_TYPES = {1: (ATK_VALUES["ATK_NORMAL"], "fall"),
                2: (ATK_VALUES["ATK_NORMAL9"], "fall9")}
THROW_TYPES = {1: (ATK_VALUES["ATK_NORMAL"], "fall"),
               2: (ATK_VALUES["ATK_NORMAL9"], "fall9"),
               3: (ATK_VALUES["ATK_NORMAL2"], "fall2")}

GRAVITY = 0.1           # 引擎默认 level gravity（每 10ms 刻，GAME_SPEED=200）
SLAM_GOLD = QColor(255, 196, 42)
WARN_COLOR = QColor(226, 120, 40)
ERR_COLOR = QColor(214, 60, 50)


def _f(v, d=0.0):
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return d


def _i(v, d=0):
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return d


def atk_value(v):
    """把 @cmd 里写的攻击类型翻译成引擎里的整数。

    可以是 11、"ATK_NORMAL7"，也可以写成 openborconstant("ATK_NORMAL7")。
    """
    s = str(v or "").strip()
    if not s:
        return 0
    up = s.upper().replace('"', "").replace("'", "")
    for k, val in ATK_VALUES.items():
        if k in up:                       # openborconstant("ATK_NORMAL7")
            return val
    return max(0, min(14, _i(s)))


# ================================================================ 演员
class SlamActor(Actor):
    """比预览里的 Actor 多几样东西：抛飞、绑定、定帧、躺地计时。"""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.air = 0.0            # 抛飞高度（画在屏幕上要往上减）
        self.vx = self.vy = self.vz = 0.0
        self.flying = False
        self.bind = None          # (host, dx, dz, dy)：position 绑定
        self.land_damage = 0      # throw 挂的 damage_on_landing
        self.down_until = -1.0    # stayDown：到这个时刻之前不许起身
        self.state = "idle"
        self.uncoop = False       # 受击动画播完了，不再配合 position
        self.frozen = False       # 钉在某一帧不动（没有 rise / 后续动画）
        self.thrown_state = False  # 引擎里的 attacking/projectile（被抛状态）
        self.hurt = 0             # 本次摔技累计掉的血（只是显示用）

    # ---- 位置 ----
    def pos(self):
        x, z, y = super().pos()
        return (x, z, y + self.air)

    # ---- 朝向 ----
    @property
    def direction(self):
        """引擎里的 facing：1 = 朝右（DIRECTION_RIGHT），0 = 朝左。

        图默认画的是朝右的样子，所以朝左 = 把图左右翻转。
        """
        return 0 if self.flipx else 1

    @direction.setter
    def direction(self, d):
        self.flipx = (int(d) == 0)

    def dir_text(self):
        return "朝右" if self.direction == 1 else "朝左"

    def follow_bind(self):
        """绑定状态下跟着施技者走。

        照抄引擎 adjust_bind()：x 偏移是**施技者面朝的方向**，
        施技者朝左时这个偏移要用 -dx（否则人会跑到背后去）。
        施技者跳跃时，受击方也要跟着一起升/降（把施技者离地高度加上）。
        """
        if not self.bind:
            return
        host, dx, dz, dy = self.bind
        hx, hz, hy = host.pos()
        sgn = 1.0 if host.direction == 1 else -1.0
        self.base_x, self.base_z = hx + sgn * dx, hz + dz
        self.air = dy + hy

    def snap_to_frame(self, i):
        """updateframe：跳到第 i 帧，并**从这一帧重新开始计时**。

        引擎里这就是 position() 干的事——受击方的动画进度被强制刷新，
        下一轮它又从这一帧按自己的 delay 慢慢往前走。
        """
        if self.frames:
            self.frame = max(0, min(int(i), len(self.frames) - 1))
            self.wait = bd.delay_of(self.frames[self.frame])
            self.done = False

    def physics(self, g=GRAVITY):
        """抛飞推进一帧；返回 True 表示这一刻落地了。"""
        if not self.flying:
            return False
        self.base_x += self.vx
        self.base_z += self.vz
        self.air += self.vy
        self.vy -= g
        if self.air <= 0.0:
            self.air = 0.0
            self.flying = False
            self.vx = self.vy = self.vz = 0.0
            return True
        return False

    def toss(self, height, vx, vz):
        self.flying = True
        self.vx, self.vz = float(vx), float(vz)
        self.vy = abs(float(height)) or 0.0
        self.bind = None

    def play(self, name, loop=False):
        """换动画；返回有没有找到。（uncoop 只在新的受击开始时清）"""
        got = self.set_anim(name, loop=loop)
        if got:
            self.frozen = False
        return got

    def tick(self):
        """frozen = 钉住不动（引擎里没有后续动画时的表现）。"""
        if self.frozen:
            return False
        return super().tick()

    def freeze_last(self):
        """钉在当前动画的最后一帧不再动。

        引擎里受击动画播完却没有 rise（或没有 land 之后的动作）时，
        实体就一直停在最后一帧——**不会**自己弹回 idle。
        """
        if self.frames:
            self.frame = len(self.frames) - 1
        self.wait = 0
        self.frozen = True


# ================================================================ 模拟器
class SlamSim:
    """按 escript.c 的语义把这套摔技演一遍。

    只模拟“看得见”的那部分：谁被抓起、被摆到哪儿、什么时候被扔出去、
    受击方播什么动画、落不落地。伤害数值只记不结算（预览不真打）。
    """

    def __init__(self, panel, anim, main, victim=None):
        self.panel = panel
        self.anim = anim
        self.main = main
        self.victim = victim
        self.calls = anim_slam_calls(anim) if anim else []
        self.log = []             # [(刻, 帧, 级别, 文字)] 级别: i/w/e
        self.t = 0.0              # 已经过去的“游戏刻”
        self.grabbed = False      # slamstart 过
        self.target = None        # 脚本里的 Target 变量
        self.vars = {}            # 局部变量（clearL 会清）
        self.issues = []          # 受身缺失之类的异常（给 UI 显示）
        self.seen = set()         # 已经执行过脚本的帧（同一帧不重复触发）
        # 实时预览：参数编辑对话框拖 gauge 时临时替换某条 @cmd 的参数，
        # 不落进文档；关闭对话框（取消 / 确认）时清掉。
        self.arg_override = None  # (line, [args])

    # ---- 日志 ----
    def say(self, level, text, frame=None):
        self.log.append((self.t, frame, level, text))
        if level in ("w", "e"):
            self.issues.append({"level": level, "frame": frame,
                                "text": text})

    def reset(self):
        self.log = []
        self.issues = []
        self.t = 0.0
        self.grabbed = False
        self.target = None
        self.vars = {}
        self.seen = set()
        if self.victim is not None:
            v = self.victim
            v.air = 0.0
            v.flying = False
            v.bind = None
            v.land_damage = 0
            v.down_until = -1.0
            v.hurt = 0
            v.uncoop = False
            v.frozen = False
            v.thrown_state = False
            v.state = "idle"
            v.flipx = False
            v.base_x, v.base_z = 90.0, 0.0
            self._idle(v)

    def _idle(self, v):
        if v is None:
            return
        if not v.play("idle", loop=True) and v.doc is not None \
                and v.doc.anims:
            v.play(v.doc.anims[0].name, loop=True)
        v.state = "idle"

    # ---- 主循环 ----
    def on_frame(self, i):
        """施技者进入第 i 帧：执行这一帧上的脚本调用（同一帧只演一次）。"""
        if i in self.seen:
            return
        self.seen.add(i)
        for c in self.calls:
            if c["frame"] == i and c["where"] == "@cmd":
                self.exec_call(c, i)

    def tick(self):
        """每个游戏刻：绑定跟随 + 抛飞物理（动画推进在窗口的 _tick 里）。"""
        self.t += 1
        v = self.victim
        if v is None:
            return
        if v.bind:
            v.follow_bind()
        if v.flying and v.physics():
            self._on_land(v)

    def _on_land(self, v):
        """受击方落地。"""
        dmg = v.land_damage
        v.land_damage = 0
        if dmg:
            v.hurt += dmg
            self.say("i", f"落地结算 damage_on_landing {dmg}")
        if v.state in ("fall", "flying", "down"):
            if self.t < v.down_until:
                v.state = "down"
                self.say("i", "stayDown 生效：继续躺着")
                return
            if v.play("rise"):
                v.state = "rise"
            else:
                self.say("w", "受击对象没有 rise：摔倒后爬不起来，"
                              "引擎会让它卡在受击动画最后一帧（异常收场）")
                v.state = "down"
                v.freeze_last()
        elif v.state == "rise":
            self._idle(v)

    def on_victim_anim_end(self):
        """受击方当前动画播完（它自己的 delay 走完了）。

        绑定中播完 = position 之间 gap 太长（或受击动画做得太快）：
        受击方“不配合”了——后续 position 拿不到人，只能抓空气。
        """
        v = self.victim
        if v is None or not v.done:
            return
        if v.state in ("fall", "fall7", "flying"):
            if v.bind:
                v.uncoop = True
                self.say("w", "受击动画在解绑之前就播完了：受击方不再"
                              "配合 position（主动方接下来的摆位动作"
                              "会抓空气）——要么把 position 写得密一点，"
                              "要么把受击动画的 delay 加长")
            # 无论绑没绑，受击动画演完都按“摔倒结束”走
            if self.t < v.down_until:
                v.state = "down"
                v.freeze_last()
                return
            if v.play("rise"):
                v.state = "rise"
            else:
                self.say("w", "受击对象没有 rise：受击动画播完后引擎会"
                              "让它**钉在最后一帧不动**（既站不起来也"
                              "回不到 idle，异常收场）")
                v.freeze_last()
        elif v.state == "pain":
            self._idle(v)
        elif v.state == "rise":
            self._idle(v)

    # ---- 受身：按引擎的回退链找动画 ----
    def victim_play_chain(self, names, reason=""):
        """按顺序找第一个受击方有的动画去播。

        引擎里 damageentity 的回退：falls[type] → ANI_FALL（→ 有的
        mod 还会退 pain）。这里把整条链按顺序试一遍，走到哪一步
        退的，日志里说清楚。
        """
        v = self.victim
        if v is None:
            self.say("w", f"{reason}：还没选受击对象，这一步白做了")
            return None
        tried = []
        for nm in names:
            if bd.anim_of(v.doc, nm) is not None:
                if tried:
                    self.say("w", f"{reason}：受击对象 {v.name} 没有 "
                                  f"{'、'.join(tried)}，引擎会退到 {nm}"
                                  "——摔技观感会不对")
                v.play(nm)
                v.state = nm
                return nm
            tried.append(nm)
        self.say("e", f"{reason}：受击对象 {v.name} 连 "
                      f"{'、'.join(tried)} 都没有，受击对象会僵在原地，"
                      "这套摔技会以“抓空气”的异常形式演完")
        self._idle(v)
        return None

    def damage(self, force, drop, atk, frame=None, why=""):
        """damageentity(受击方, 施技方, force, drop, type)。

        drop=1 → falls[] 表（ATK_NORMAL7 = fall7！finish 的 Type=1 →
        fall、Type=2 → fall9）；drop=0 → pains[] 表。
        """
        v = self.victim
        if v is None:
            self.say("w", f"{why}：没有受击对象")
            return
        v.hurt += force
        v.uncoop = False          # 新一轮受击：重新开始配合
        if drop:
            nm = FALL_ANIM.get(atk, "fall")
            got = self.victim_play_chain([nm, "fall", "pain"],
                                         reason=why or "击倒")
            v.state = got or "fall"
        else:
            nm = PAIN_ANIM.get(atk, "pain")
            got = self.victim_play_chain([nm, "pain"],
                                         reason=why or "受击")
            v.state = got or "pain"

    # ---- 逐个函数 ----
    def exec_call(self, c, frame=None):
        fn = c["func"]
        self.cur_func = fn            # slamstart3 之类的分支要用原始名
        a = list(c.get("args") or [])
        ov = getattr(self, "arg_override", None)
        if ov is not None and c.get("line") == ov[0]:
            a = list(ov[1])           # 对话框里的实时预览值
        try:
            getattr(self, "_f_" + fn.split()[0], self._f_unknown)(
                bd.slam_label(fn), a, frame)
        except Exception as ex:                      # 别让预览崩掉
            self.say("e", f"{fn} 模拟出错：{ex}")

    def _f_unknown(self, fn, a, frame):
        self.say("i", f"{fn}（预览里没有模拟这个函数）")

    # ---- 起摔 ----
    def _f_slamstart(self, fn, a, frame):
        v = self.victim
        self.grabbed = True
        self.target = v
        self.vars["Target"] = True
        self.vars["entityvar0"] = True
        # slamstart3：受击方是 obstacle 时不吃摔——反而是**施技者自己**
        # 播 ANI_PAIN，目标被解绑。这一摔就白摔了。
        if getattr(self, "cur_func", "") == "slamstart3" and v is not None:
            try:
                tp = (self.panel.entity_type(v.name) or "").lower()
            except Exception:
                tp = ""
            if tp == "obstacle":
                self.say("w", f"{fn}：受击对象 {v.name} 是 obstacle，"
                              "引擎不会摔它——改成施技者自己播 pain"
                              "（这一摔无效，多半是脚本写错了）", frame)
                if self.main is not None and self.main.play("pain"):
                    self.say("i", "施技者改为播 pain", frame)
                v.bind = None
                self.grabbed = False
                return
        self.say("i", f"{fn}：damageentity(受击方, 0, drop=1, "
                      "ATK_NORMAL7)　→　受击方开始播 fall7（回退链见下）",
                 frame)
        self.damage(0, 1, ATK_VALUES["ATK_NORMAL7"], frame, "起摔")

    _f_slamstart2 = _f_slamstart
    _f_slamstart3 = _f_slamstart

    # ---- 抓取锁定：escript.c 的 lock() / lockEntity(noair)（#143）----
    def _f_lock(self, fn, a, frame):
        """只建立「谁被抓」的锁定关系，和 slamstart 有本质区别。

        lock() 在 escript.c 里就是 lockEntity(1)：取 grabbing，没有就取
        opponent；都没有 / 是 obstacle / dead / antigrab /（noair=1 且
        目标离地）时施技者自己回 idle。成功时只写
            setentityvar(self,0,target); setentityvar(target,0,1)
        **不调 damageentity**，所以受击方不会切到 fall7，仍播 idle。
        后面得自己配 position / finish 之流才算完整摔技。
        """
        v = self.victim
        noair = _i(a[0], 1) if a else 1      # lock() = lockEntity(1)
        if v is None:
            self.say("w", f"{fn}：既没有 grabbing 也没有 opponent，"
                          "施技者改播 idle（这一摔抓不到人）", frame)
            self.vars["entityvar0"] = False
            if self.main is not None:
                self.main.play("idle")
            return
        try:
            tp = (self.panel.entity_type(v.name) or "").lower()
        except Exception:
            tp = ""
        if tp == "obstacle":
            self.say("w", f"{fn}：目标 {v.name} 是 obstacle，"
                          "引擎不锁它，施技者改播 idle", frame)
            if self.main is not None:
                self.main.play("idle")
            return
        if noair and v.air > 0:
            self.say("w", f"{fn}：Noair=1 且目标离地（a != base），"
                          "不锁定，施技者改播 idle", frame)
            if self.main is not None:
                self.main.play("idle")
            return
        # 锁定成功：后续 position 才抓得到人，不会报「slamstart 之前」
        self.grabbed = True
        self.target = v
        self.vars["entityvar0"] = True
        self.vars["Target"] = True
        self.say("i", f"{fn}：setentityvar(self,0,target) / "
                      "setentityvar(target,0,1)　→　只锁定，不切 fall7"
                      + (f"（Noair={noair}）" if a else "（=lockEntity(1)）"),
                 frame)

    _f_lockentity = _f_lock

    # ---- 摆位 ----
    def _f_position(self, fn, a, frame):
        v = self.victim
        if v is None:
            self.say("w", "position：没有受击对象", frame)
            return
        frm = _i(a[0]) if len(a) > 0 else 0
        dx = _f(a[1]) if len(a) > 1 else 0.0
        dy = _f(a[2]) if len(a) > 2 else 0.0
        dz = _f(a[3]) if len(a) > 3 else 0.0
        face = _i(a[4], 0) if len(a) > 4 else 0
        if not self.grabbed:
            self.say("w", "position 出现在 slamstart 之前："
                          "这时候还抓着谁？引擎多半抓不到人", frame)
        if v.uncoop:
            # 受击动画已经播完了：updateframe 对它已经不起作用
            self.say("w", f"position：受击方的受击动画已经播完，"
                          f"不会再配合摆位（第 {frm} 帧的指令落空，"
                          "抓的是空气）", frame)
            return
        if not v.frames:
            return
        over = frm >= len(v.frames)
        # updateframe：跳帧并**重新从这一帧开始计时**——受击方的动画
        # 进度被强制刷新，之后又按它自己的 delay 慢慢往前走
        v.snap_to_frame(frm)
        if over:
            self.say("w", f"position 的 Frame={frm} 超出受击动画"
                          f"（共 {len(v.frames)} 帧）：引擎会钉在最后一帧",
                     frame)
        # bindentity 的第 6 个参数（escript 的 face）在引擎里是
        # e_direction_adjust：
        #    0  不动朝向      1  和施技者同向     -1 和施技者反向
        #    2  强制朝右      -2 强制朝左
        old_dir = v.direction
        if face == 1:
            v.direction = self.main.direction
        elif face == -1:
            v.direction = 1 - self.main.direction
        elif face == 2:
            v.direction = 1
        elif face == -2:
            v.direction = 0
        v.bind = (self.main, dx, dz, dy)
        v.follow_bind()
        face_txt = {0: "朝向不变", 1: "转向和施技者一致",
                    -1: "转向和施技者相反", 2: "强制朝右",
                    -2: "强制朝左"}.get(face, f"face={face}（引擎按原样处理）")
        turn = "" if v.direction == old_dir else \
            f"，受击方从{'左' if old_dir == 0 else '右'}转到" \
            f"{v.dir_text()}"
        self.say("i", f"position：受击方跳到第 {frm} 帧重新计时，"
                      f"绑到身上 (前{dx:+.0f} z{dz:+.0f} 高{dy:+.0f})；"
                      f"{face_txt}{turn}", frame)

    def _f_depost(self, fn, a, frame):
        v = self.victim
        if v is None:
            return
        gr = _i(a[0]) if a else 0
        v.bind = None
        if gr == 1:
            v.air = 0.0
        self.say("i", "depost：解绑" + ("，并把受击方压回地面" if gr == 1
                                        else ""), frame)

    def _f_clearslam(self, fn, a, frame):
        v = self.victim
        if v is None:
            return
        m = self.main
        mx, mz, _my = m.pos()
        vx, vz, _vy = v.pos()
        v.bind = None
        # 照抄脚本：从受击方所在 x 开始，往远离自己的方向找位置
        v.base_x = vx + (2 if mx > vx else -2)
        v.base_z = mz
        v.air = 0.0
        self.say("i", "clearSlam：解绑，把受击方丢在自己旁边", frame)

    def _f_staydown(self, fn, a, frame):
        v = self.victim
        if v is None:
            return
        v.down_until = self.t + 400          # 400 厘秒 = 4 秒
        self.say("i", "stayDown：受击方 4 秒内爬不起来", frame)

    def _f_antiwall(self, fn, a, frame):
        self.say("i", "antiwall：预览里没有墙，这一步不产生位移"
                      "（真机上才会把施技者推开）", frame)

    # ---- 收尾：摔出去 ----
    def _f_finish(self, fn, a, frame):
        v = self.victim
        if v is None:
            self.say("w", "finish：没有受击对象", frame)
            return
        dmg = _i(a[0]) if len(a) > 0 else 0
        kind = _i(a[1]) if len(a) > 1 else 0
        vx = _f(a[2]) if len(a) > 2 else 0.0
        vy = _f(a[3]) if len(a) > 3 else 0.0
        vz = _f(a[4]) if len(a) > 4 else 0.0
        face = _i(a[5], 0) if len(a) > 5 else 0
        v.bind = None
        if v.uncoop:
            self.say("w", "finish：受击方已经不配合了，这最后一摔"
                          "摔的是空气", frame)
        # escript 的 finish(Damage, Type, ...)：Type 是“第几种收尾”，
        # **不是** attack type —— 脚本里写死了对应哪一组：
        #   1 → ATK_NORMAL → falls 表的 fall；2 → ATK_NORMAL9 → fall9
        atk, nm = FINISH_TYPES.get(kind, (ATK_VALUES["ATK_NORMAL"], "fall"))
        self.damage(dmg, 1, atk, frame, "finish 收尾")
        # 受击方朝左时水平速度取反（脚本里明写的）
        vx = -vx if v.direction == 0 else vx
        # Face：0 = 保持受击方原本朝向，1 = 反过来（基于**受击方自己**，
        # 不是施技者）
        old_dir = v.direction
        if face == 1:
            v.direction = 1 - old_dir
        if face not in (0, 1):
            self.say("w", f"finish 的 Face={face} 脚本里没处理"
                          f"（只有 0/1 有意义，引擎里会是未初始化的值）",
                     frame)
        v.toss(vy, vx, vz)
        v.state = "flying"
        self.say("i", f"finish：伤害 {dmg}、收尾类型 {kind}（{nm}），"
                      f"抛飞 高{vy:.0f} x{vx:+.0f} z{vz:+.0f}，"
                      f"受击方朝向 {v.dir_text()}"
                      f"{'' if v.direction == old_dir else '（被翻转）'}",
                 frame)

    def _f_throw(self, fn, a, frame):
        v = self.victim
        if v is None:
            self.say("w", "throw：没有受击对象", frame)
            return
        dmg = _i(a[0]) if len(a) > 0 else 0
        kind = _i(a[1]) if len(a) > 1 else 0
        vx = _f(a[2]) if len(a) > 2 else 0.0
        vy = _f(a[3]) if len(a) > 3 else 0.0
        vz = _f(a[4]) if len(a) > 4 else 0.0
        face = _i(a[5], 0) if len(a) > 5 else 0
        if v.uncoop:
            self.say("w", "throw：受击方已经不配合了，这一扔"
                          "扔的是空气", frame)
        v.bind = None
        # throw 的 Type 也是“第几种”：1/2/3 → ATK_NORMAL/NORMAL9/NORMAL2
        atk, nm = THROW_TYPES.get(kind, (ATK_VALUES["ATK_NORMAL"], "fall"))
        v.land_damage = dmg          # damage_on_landing
        self.damage(0, 1, atk, frame, "throw 起抛")
        # 受击方朝左时水平速度取反（脚本里明写的）
        vx = -vx if v.direction == 0 else vx
        old_dir = v.direction
        if face == 1:
            v.direction = 1 - old_dir
        if face not in (0, 1):
            self.say("w", f"throw 的 Face={face} 脚本里没处理"
                          f"（只有 0/1 有意义）", frame)
        # 副产品：被抛状态（engine: attacking / projectile = 1）
        v.thrown_state = True
        # Vz 取反看的是**施技者**的 z 是否过了关卡 z 范围的中点
        # （预览里没有关卡数据，按中点 0 近似）
        mz = self.main.pos()[1]
        if mz > 0:
            vz = -vz
        v.toss(vy, vx, vz)
        v.state = "flying"
        self.say("i", f"throw：类型 {kind}（{nm}）、落地伤害 {dmg}，"
                      f"抛飞 高{vy:.0f} x{vx:+.0f} z{vz:+.0f}，"
                      f"受击方 {v.dir_text()}"
                      f"{'' if v.direction == old_dir else '（被翻转）'}",
                 frame)

    def _f_clearl(self, fn, a, frame):
        self.vars = {}
        self.target = None
        self.say("i", "clearL：清掉所有局部变量（摔技流程收尾）", frame)

    # ---- 受击方自己那边的函数 ----
    def _f_dethrown(self, fn, a, frame):
        v = self.victim
        if v is None:
            return
        v.flying = False
        v.thrown_state = False
        v.land_damage = 0
        self.say("i", "dethrown：结束被抛状态（清掉 attacking / "
                      "projectile / damage_on_landing）", frame)

    def _f_thrown(self, fn, a, frame):
        v = self.victim
        if v is None:
            return
        # escript：还有血 → 进入被抛状态；没血了 → 直接播普通 fall
        if getattr(v, "hurt", 0) <= 0:
            if v.play("fall"):
                v.state = "fall"
                self.say("i", "thrown：还有血，进入被抛状态"
                              "（attacking / projectile = 1）", frame)
            else:
                self.say("e", "thrown：受击对象没有 fall，"
                              "被扔出去时会僵在空中（异常）", frame)
        else:
            v.play("fall")
            v.state = "fall"
            self.say("i", "thrown：血量已经见底，直接播普通 fall", frame)

    def _f_land(self, fn, a, frame):
        v = self.victim
        if v is None:
            return
        v.thrown_state = False
        if getattr(v, "hurt", 0) <= 0:
            if v.play("land"):
                v.state = "rise"
                self.say("i", "land：受击方播落地动画", frame)
            else:
                self.say("w", "land：受击对象没有 land 动画，"
                              "落地会直接切 rise（观感突兀）", frame)
                if v.play("rise"):
                    v.state = "rise"
                else:
                    self.say("w", "land：连 rise 也没有，落地后就钉在"
                                  "当前这一帧不动（异常收场）", frame)
                    v.freeze_last()
        else:
            # escript：没血了 → damageentity(self,self,1000,1,ATK_NORMAL)
            self.say("w", "land：血量已经见底，脚本会直接给自己 1000 点"
                          "伤害（这一摔摔死，不会再爬起来）", frame)
            v.hurt += 1000
            v.state = "down"
            v.freeze_last()

    def _f_slammed(self, fn, a, frame):
        v = self.victim
        if v is None:
            return
        dmg = _i(a[0]) if a else 0
        # 写在**受击方**动画里的自伤：damageentity(self,self,Damage,1,
        # ATK_NORMAL9) → 自己播 fall9，再把自己弹起 2
        v.hurt += dmg
        v.uncoop = False
        v.frozen = False
        got = self.victim_play_chain(["fall9", "fall"], reason="被摔者自伤")
        v.state = got or "fall9"
        v.toss(2, 0, 0)
        self.say("i", f"slammed：被摔者自己吃 {dmg} 伤害并弹一下", frame)


# ================================================================ 场景
class SlamScene(SceneCanvas):
    """在攻击预览的场景上补几样摔技专属的画法。"""

    def actor_order(self, acts):
        """「层」设置：施技者 / 受击方谁盖在谁上面。

        后画的盖在上面。默认仍按 z 深度；选「受击方在上」就把施技者
        排到前面先画，受击方最后画；「施技者在上」反过来。
        """
        mode = getattr(self.win, "layer_mode", "z")
        main, victim = self.win.main, self.win.victim
        if mode == "victim" and main is not None:
            return sorted(acts, key=lambda a: (a is not main, a.pos()[1]))
        if mode == "main" and victim is not None:
            return sorted(acts, key=lambda a: (a is not victim, a.pos()[1]))
        return super().actor_order(acts)

    def paintEvent(self, e):
        super().paintEvent(e)
        p = QPainter(self)
        w = self.win
        v = getattr(w, "victim", None)
        if v is None or v.cur is None:
            return
        px, pz, py = v.pos()
        sx, sy = self.x_to_x(px), self.z_to_y(pz)
        # 绑定：从施技者画一条金色的“抓手”线
        if v.bind and w.main is not None:
            mx, mz, my = w.main.pos()
            a = QPointF(self.x_to_x(mx), self.z_to_y(mz) - my * self.scale)
            b = QPointF(sx, sy - py * self.scale)
            pen = QPen(SLAM_GOLD, 2, Qt.DashLine)
            p.setPen(pen)
            p.drawLine(a, b)
            p.setBrush(SLAM_GOLD)
            p.drawEllipse(b, 3.5, 3.5)
        # 受击状态气泡
        txt = ""
        col = QColor(235, 240, 250)
        if v.flying:
            txt, col = "飞出去", QColor(255, 208, 96)
        elif v.bind:
            if getattr(v, "uncoop", False):
                txt, col = "不配合!", ERR_COLOR
            else:
                txt, col = "被抓住", SLAM_GOLD
        elif getattr(v, "frozen", False):
            txt, col = "卡住!", ERR_COLOR
        elif v.state in ("fall", "fall7", "down"):
            txt, col = ("躺地" if v.state == "down" else "倒地"), \
                QColor(255, 140, 90)
        elif v.state == "rise":
            txt, col = "起身", QColor(150, 220, 160)
        elif getattr(v, "hurt", 0):
            txt, col = f"累计 -{v.hurt}", QColor(255, 120, 110)
        if txt:
            f = QFont(self.font())
            f.setBold(True)
            p.setFont(f)
            p.setPen(col)
            p.drawText(QRectF(sx - 52, sy - py * self.scale - 34, 104, 16),
                       Qt.AlignCenter, txt)
        # 异常提示
        if getattr(w, "sim", None) and w.sim.issues:
            bad = [x for x in w.sim.issues if x["level"] == "e"]
            if bad:
                p.setPen(ERR_COLOR)
                p.drawText(QRectF(6, self.height() - 20,
                                  self.width() - 12, 16),
                           Qt.AlignLeft | Qt.AlignVCenter,
                           "⚠ " + bad[-1]["text"])


# ================================================================ 时间轴宿主
class SlamHost:
    """让 BorTimeline 能驱动摔技窗口（接口与主面板一致）。"""

    def __init__(self, win):
        self.win = win

    def current_anim(self):
        return self.win.anim

    @property
    def frame_idx(self):
        return self.win.main.frame if self.win.main else 0

    def set_frame_idx(self, i):
        self.win.seek(i)

    @property
    def _play_mode(self):
        return self.win.play_mode

    def start_play(self, mode):
        self.win.start_play(mode)

    def stop_play(self, restore=False):
        self.win.stop_play()

    def anim_markers(self):
        return self.win.markers()

    @property
    def root_dirs(self):
        return self.win.panel.root_dirs

    def edit_frame_script(self, i):
        pass


# ================================================================ 命令编辑
class CmdEditDialog(QDialog):
    """改一条 @cmd 的参数：按参数类型给不同控件，不搞一刀切滑杆。

    - Frame 等整数：数值框只允许整数（frame 绝不能出现 x.5）
    - face / type / gr 这类离散取值：可编辑下拉（能选常用值，也能手输）
    - 其余连续量：大范围数值框（±9999999，键盘直接敲任意值、
      也能点上下微调 / 滚轮；滑杆会把量程钉死在一小段里，不同角色的
      位移、伤害能差好几个数量级，不合适）
    任何改动都会立刻发 valueChanged，摔技窗口据此重演整套动作；
    点「确定」才写回文档，点「取消」恢复原状。非数值写法
    （如 openborconstant("ATK_NORMAL7")）退回文本框保留原文。
    """

    valueChanged = pyqtSignal(list)

    INT_NAMES = {"frame", "damage"}          # 整数，frame 尤其不许 .5
    ENUM_CHOICES = {
        "face": ["0", "1"],
        "type": ["0", "1", "2", "3"],
        "gr": ["0", "1"],
    }
    BIG = 9999999.0

    def __init__(self, parent, func, args, nframes=0):
        super().__init__(parent)
        self.setWindowTitle(f"改 {bd.slam_label(func)}（拖动即时预览）")
        self.setMinimumWidth(430)
        self.func = func
        self._loading = True
        self._rows = []               # [{"kind":..., "widget":...}]
        spec = bd.SLAM_FUNCS.get(func)
        names = list(spec[1]) if spec else []
        info = spec[2] if spec else ""
        form = QFormLayout(self)
        form.setSpacing(6)
        if info:
            lb = QLabel(info)
            lb.setWordWrap(True)
            lb.setProperty("role", "dim")
            form.addRow(lb)
        n = max(len(names), len(args))
        for i in range(n):
            nm = names[i] if i < len(names) else f"参数{i + 1}"
            raw = args[i] if i < len(args) else ""
            form.addRow(nm, self._make_row(i, nm, raw))
        if not n:
            form.addRow(QLabel("（这个函数不带参数）"))
        tip = QLabel("数值框可直接键入任意值（Frame 只能整数）；\n"
                     "face / type / gr 是离散选项，可从下拉挑也能手输。\n"
                     "改动即时重演左侧场景；确定＝写回 TXT，取消＝还原。")
        tip.setWordWrap(True)
        tip.setProperty("role", "dim")
        form.addRow(tip)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)
        self._loading = False

    @staticmethod
    def _num(s):
        try:
            float(str(s).strip())
            return True
        except (TypeError, ValueError):
            return False

    def _make_row(self, i, name, raw):
        """一行参数：整数 / 浮点 / 离散下拉 / 原文文本框，四选一。"""
        low = (name or "").strip().lower()
        if low in self.ENUM_CHOICES:
            cb = QComboBox()
            cb.setEditable(True)
            cb.addItems(self.ENUM_CHOICES[low])
            s = str(raw)
            if s and s not in self.ENUM_CHOICES[low]:
                cb.insertItem(0, s)
            cb.setCurrentText(s or self.ENUM_CHOICES[low][0])
            cb.setToolTip("离散取值：可从下拉选，也可以直接键入别的值")
            cb.currentTextChanged.connect(self._emit)
            cb.editTextChanged.connect(self._emit)
            self._rows.append({"kind": "enum", "widget": cb})
            return cb
        if not self._num(raw):
            ed = QLineEdit(str(raw))
            ed.textChanged.connect(self._emit)
            self._rows.append({"kind": "text", "widget": ed})
            return ed
        if low in self.INT_NAMES:
            sp = QSpinBox()
            sp.setRange(0, int(self.BIG))
            sp.setSingleStep(1)
            sp.setValue(int(round(_f(raw, 0.0))))
            sp.valueChanged.connect(self._emit)
            self._rows.append({"kind": "int", "widget": sp})
            return sp
        sp = QDoubleSpinBox()
        sp.setDecimals(2)
        sp.setRange(-self.BIG, self.BIG)
        sp.setSingleStep(0.5)
        sp.setValue(_f(raw, 0.0))
        sp.valueChanged.connect(self._emit)
        self._rows.append({"kind": "float", "widget": sp})
        return sp

    def _emit(self, *_a):
        if not self._loading:
            self.valueChanged.emit(self.values())

    def values(self):
        out = []
        for r in self._rows:
            k, w = r["kind"], r["widget"]
            if k == "int":
                out.append(str(int(w.value())))
            elif k == "float":
                out.append(f"{w.value():g}")
            elif k == "enum":
                out.append(w.currentText().strip())
            else:
                out.append(w.text().strip())
        while out and out[-1] == "":
            out.pop()
        return out


class CmdInsertDialog(QDialog):
    """往某一帧上插一条摔技 @cmd。"""

    def __init__(self, parent, nframes, cur=0):
        super().__init__(parent)
        self.setWindowTitle("插入摔技命令")
        form = QFormLayout(self)
        self.sp_frame = QComboBox()
        self.sp_frame.addItems([str(i) for i in range(max(1, nframes))])
        # 默认落在**当前正在看的那一帧**上，省得每次都重新选一遍
        cur = max(0, min(int(cur), max(0, nframes - 1)))
        self.sp_frame.setCurrentIndex(cur)
        form.addRow("插在第几帧之前", self.sp_frame)
        self.cmb_func = QComboBox()
        order = sorted(bd.SLAM_FUNCS,
                       key=lambda k: (bd.SLAM_FUNCS[k][0], bd.ci_key(k)))
        for k in order:
            self.cmb_func.addItem(bd.slam_label(k), k)
        self.cmb_func.currentIndexChanged.connect(
            lambda _i: self._fill_tip(self.cmb_func.currentData()))
        form.addRow("函数", self.cmb_func)
        self.lbl_tip = QLabel("")
        self.lbl_tip.setWordWrap(True)
        self.lbl_tip.setProperty("role", "dim")
        form.addRow(self.lbl_tip)
        self.ed_args = QLineEdit("")
        form.addRow("参数（空格分开）", self.ed_args)
        self._fill_tip(self.cmb_func.currentText())
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        form.addRow(bb)

    def _fill_tip(self, fn):
        spec = bd.SLAM_FUNCS.get(fn)
        if not spec:
            self.lbl_tip.setText("")
            return
        names = spec[1]
        self.lbl_tip.setText(
            spec[2] + (f"\n参数：{' '.join(names)}" if names else ""))
        if self.ed_args.text().strip() == "" and names:
            self.ed_args.setText(" ".join(["0"] * len(names)))

    def frame(self):
        return int(self.sp_frame.currentText())

    def func(self):
        return self.cmb_func.currentData() or self.cmb_func.currentText()

    def args(self):
        return self.ed_args.text().split()


# ================================================================ 窗口
class SlamPreview(QWidget):
    """摔技演示窗口（非模态，可以一直开着改参数、改命令）。"""

    QSS = ("QWidget{background:#22252b;color:#e6eaf2;}"
           "QPushButton{background:#333842;color:#e6eaf2;border:1px solid "
           "#4a5260;border-radius:4px;padding:3px 8px;}"
           "QPushButton:hover{background:#3d444f;}"
           "QPushButton:disabled{color:#7a8290;}"
           "QComboBox,QSpinBox,QLineEdit{background:#2b2f36;color:#e6eaf2;"
           "border:1px solid #4a5260;padding:2px 4px;}"
           "QCheckBox{color:#e6eaf2;}"
           "QTableWidget{background:#262a31;alternate-background-color:"
           "#2b3038;gridline-color:#3a414d;}"
           # 进度表表头：深色底 + 纯白粗体，之前默认浅灰字太淡看不清
           "QHeaderView::section{background:#3d4552;color:#ffffff;"
           "font-weight:bold;border:0;border-right:1px solid #59636f;"
           "border-bottom:1px solid #59636f;padding:3px 6px;}")

    def __init__(self, panel, anim=None):
        super().__init__()
        self.panel = panel
        self.anim = anim or panel.current_anim()
        self.doc = panel.doc
        self.setWindowTitle("摔技演示 —— slam 流程模拟")
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.resize(1080, 720)
        self.setStyleSheet(self.QSS)

        self.main = None
        self.victim = None
        self.actors = []
        self.fx = []
        self.play_mode = None
        # 「层」：投技时施技者 / 受击方谁盖在谁上面（只影响本预览绘制顺序）
        self.layer_mode = "z"          # z / victim / main
        self._hl_frame = None          # 命令表当前高亮到第几帧
        self._live_override = None     # (line, [args]) 参数对话框实时预览
        self._drag_pos = None          # 拖动受击方时的临时位置
        self._slam_hit_frame = None    # 追加攻击：施技者当前帧已命中过的帧号
        # 本窗口**独立**的撤销栈：改 @cmd 参数 / 插命令 / 删命令都走它，
        # 不和主程序的撤销栈混用（主程序那份不动）
        self._undo = []
        self._redo = []
        self.timer = QTimer(self)
        self.timer.setInterval(TICK_MS)
        self.timer.timeout.connect(self._tick)

        # ---------- 顶部条 ----------
        top = QHBoxLayout()
        top.setSpacing(8)
        self.lbl_anim = QLabel()
        self._fill_title()
        top.addWidget(self.lbl_anim)
        self.btn_play = QPushButton("▶ 播放")
        self.btn_play.clicked.connect(self._toggle_play)
        self.btn_loop = QPushButton("▶ 循环")
        self.btn_loop.clicked.connect(self._toggle_loop)
        self.btn_reset = QPushButton("重置")
        self.btn_reset.clicked.connect(self.reset)
        for b in (self.btn_play, self.btn_loop, self.btn_reset):
            top.addWidget(b)
        top.addSpacing(10)
        self.cmb_victim = QComboBox()
        self.cmb_victim.setMinimumWidth(180)
        self.cmb_victim.currentIndexChanged.connect(self._pick_victim)
        top.addWidget(QLabel("受击对象"))
        top.addWidget(self.cmb_victim)
        self.cmb_layer = QComboBox()
        self.cmb_layer.blockSignals(True)
        self.cmb_layer.addItem("层：按 z 深度", "z")
        self.cmb_layer.addItem("层：受击方在上", "victim")
        self.cmb_layer.addItem("层：施技者在上", "main")
        self.cmb_layer.blockSignals(False)
        self.cmb_layer.setToolTip(
            "投技动画里攻击方 / 受击方谁盖在谁上面。\n"
            "只影响本预览窗口的绘制顺序（想改真机观感请调 position 的 dz）")
        self.cmb_layer.currentIndexChanged.connect(self._on_layer)
        top.addWidget(self.cmb_layer)
        top.addStretch(1)
        for ck, tip in (("框", "画 BBox（蓝）与 Attack（红）"),
                        ("网格", ""), ("影子", ""), ("跟随", "相机跟着施技者")):
            c = QCheckBox(ck)
            c.setChecked(True)
            if tip:
                c.setToolTip(tip)
            c.toggled.connect(self._on_view)
            setattr(self, "ck_" + {"框": "boxes", "网格": "grid",
                                   "影子": "shadow", "跟随": "follow"}[ck], c)
            top.addWidget(c)

        # ---------- 场景 + 右栏 ----------
        self.scene = SlamScene(self)
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(4)
        rv.addWidget(QLabel("<b>摔技命令（@cmd）</b>　双击改参数"))
        self.tbl = QTableWidget(0, 5)
        self.tbl.setHorizontalHeaderLabels(["帧", "函数", "参数", "说明",
                                            "行"])
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tbl.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl.horizontalHeader().setSectionResizeMode(
            3, QHeaderView.Stretch)
        self.tbl.setColumnWidth(0, 40)
        self.tbl.setColumnWidth(1, 96)
        self.tbl.setColumnWidth(4, 40)
        self.tbl.doubleClicked.connect(self._edit_cmd)
        rv.addWidget(self.tbl, 3)
        row = QHBoxLayout()
        self.btn_ins = QPushButton("＋ 插命令")
        self.btn_ins.clicked.connect(self._insert_cmd)
        self.btn_del = QPushButton("✕ 删命令")
        self.btn_del.clicked.connect(self._delete_cmd)
        for b in (self.btn_ins, self.btn_del):
            row.addWidget(b)
        row.addStretch(1)
        rv.addLayout(row)
        self.lbl_check = QLabel("")
        self.lbl_check.setWordWrap(True)
        rv.addWidget(self.lbl_check)
        rv.addWidget(QLabel("<b>流程日志</b>"))
        self.logbox = QTextEdit()
        self.logbox.setReadOnly(True)
        self.logbox.setFixedHeight(150)
        rv.addWidget(self.logbox, 2)

        sp = QSplitter(Qt.Horizontal)
        sp.setChildrenCollapsible(False)
        sp.addWidget(self.scene)
        sp.addWidget(right)
        sp.setSizes([640, 420])

        root = QVBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)
        root.addLayout(top)
        root.addWidget(sp, 1)
        self.host = SlamHost(self)
        self.timeline = BorTimeline(self.host, with_attack_button=False)
        root.addWidget(self.timeline)
        # ---------- 双动画进度对照 ----------
        self.tbl_prog = QTableWidget(0, 8)
        self.tbl_prog.setHorizontalHeaderLabels(
            ["", "动画", "帧(0起)", "本帧 delay", "已过", "剩到下一帧",
             "剩到动画结束", "状态"])
        self.tbl_prog.verticalHeader().setVisible(False)
        self.tbl_prog.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_prog.setSelectionMode(QAbstractItemView.NoSelection)
        self.tbl_prog.setFixedHeight(98)
        hh = self.tbl_prog.horizontalHeader()
        hh.setSectionResizeMode(QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(7, QHeaderView.Stretch)
        self.tbl_prog.setToolTip(
            "“已过” = 这一帧从开始播到现在已经走了多少个 delay；\n"
            "“剩到下一帧” = 还要多少个 delay 才换下一帧；\n"
            "“剩到动画结束” = 从现在起到这套动画播完还要多少 delay。\n"
            "受击方是按**它自己的 delay** 独立走的：主方下一个 position\n"
            "一到，受击方的帧会被强制刷新回指定帧（看“已过”归零）。\n"
            "所以“主方剩到下一帧”比“受方剩到下一帧”小时，受方根本来不及\n"
            "换帧；反过来受方就会先自己播下去，然后被 position 拽回来。")
        root.addWidget(self.tbl_prog)

        self._fill_victims()
        self._on_view()
        self.reset()
        self._fill_cmd_table()

    # ---------------- 标题 / 受击对象 ----------------
    def _fill_title(self):
        nm = self.anim.name if self.anim else "（无动画）"
        self.lbl_anim.setText(
            f"<b>{nm}</b>　<span style='color:#ffc42a;"
            f"font-weight:bold'>S</span> 摔技")

    def _my_type(self):
        if self.doc is None:
            return ""
        h = self.doc.header_get("type")
        return (h[0] if h else "").lower()

    def _victim_names(self):
        """受击对象候选：施技者是 enemy 就优先 player，反之优先 enemy。"""
        myt = self._my_type()
        want = ("player" if myt == "enemy" else
                "enemy" if myt == "player" else "")
        items = []
        for n, _p, _iss in self.panel.entities:
            if not n:
                continue
            items.append((n, self.panel.entity_type(n)))
        if want:
            def rank(it):
                _n, t = it
                if t == want:
                    return (0, _n.lower())
                return (1 if t else 2, _n.lower())
            items.sort(key=rank)
        else:
            items.sort(key=lambda it: it[0].lower())
        return items

    def _fill_victims(self):
        self.cmb_victim.blockSignals(True)
        self.cmb_victim.clear()
        self.cmb_victim.addItem("（不放假人）")
        for n, t in self._victim_names():
            self.cmb_victim.addItem(f"{n}（{t or '?'}）", n)
        self.cmb_victim.blockSignals(False)
        if self.cmb_victim.count() > 1:
            self.cmb_victim.setCurrentIndex(1)      # 默认挑最合适的那个

    # ---------------- 模拟 ----------------
    def reset(self):
        self.stop_play()
        self.actors = []
        self.fx = []
        self._slam_hit_frame = None
        if self.anim is None:
            self.main = None
            self.scene.update()
            return
        nm = self.doc.header_get("name") if self.doc else None
        self.main = SlamActor(self.doc, (nm[0] if nm else "?"),
                              self.panel, x=0.0, z=0.0)
        self.main.set_anim(self.anim.name, loop=False)
        self.main.track = bd.MotionTrack(self.anim, None)
        self.actors.append(self.main)
        self.sim = SlamSim(self.panel, self.anim, self.main, None)
        if self._live_override is not None:
            self.sim.arg_override = self._live_override
        self._respawn_victim(True)
        self.seek(0)
        self.scene.update()
        self.timeline.update()
        self._flush_log()
        self._fill_progress()

    def _respawn_victim(self, keep=False):
        idx = self.cmb_victim.currentIndex()
        old = self.victim
        if old in self.actors:
            self.actors.remove(old)
        self.victim = None
        if idx <= 0:
            if self.main is not None:
                self.sim.victim = None
            self._fill_check()
            return
        name = self.cmb_victim.itemData(idx) or \
            self.cmb_victim.itemText(idx)
        doc = self.panel._entity_doc(name)
        if doc is None:
            self._fill_check()
            return
        x, z = (90.0, 0.0)
        if keep and old is not None:
            x, z = old.base_x, old.base_z
        v = SlamActor(doc, name, self.panel, x=x, z=z)
        v.play("idle", loop=True) or (doc.anims and
                                      v.play(doc.anims[0].name, loop=True))
        self.victim = v
        self.actors.append(v)
        if getattr(self, "sim", None) is None:
            # 构造期间（下拉框第一次填值会触发信号）：等 reset() 来接管
            self._fill_check()
            return
        self.sim.victim = v
        self.sim.reset()
        self._fill_check()

    def _pick_victim(self, _idx):
        self._respawn_victim(False)
        self.reset_keep_frame()

    def reset_keep_frame(self):
        f = self.main.frame if self.main else 0
        self.reset()
        self.seek(f)
        self.scene.update()

    def seek(self, i):
        """跳到第 i 帧：把整套摔技**从头快进演到这一帧**。

        不能只“新建个 idle 假人 + 执行这一帧的 @cmd”——那样拖到某个
        position 帧时受击方根本还没被 slamstart 打过，显示的会是 idle
        的帧。受击方的动画/帧/剩余 delay 都是前面所有步骤累积出来的。
        """
        if self.main is None or not self.main.frames:
            return
        i = max(0, min(int(i), len(self.main.frames) - 1))
        self.main.frame = 0
        self.main.wait = bd.delay_of(self.main.frames[0])
        self.main.done = False
        self.sim.reset()
        self._respawn_victim(True)
        self.sim.on_frame(0)                 # 第 0 帧上的命令先演一遍
        guard = 0
        while self.main.frame < i and not self.main.done:
            self._step()
            guard += 1
            if guard > 200000:               # 防呆，正常不会到
                break
        self.timeline.ensure_visible(self.main.frame)
        self.scene.update()
        self.timeline.update()
        self._flush_log()
        self._fill_progress()
        self._highlight_cmd_frame(self.main.frame)

    def start_play(self, mode):
        if self.main is None or not self.main.frames:
            return
        self.reset()
        self.main.wait = bd.delay_of(self.main.frames[0])
        self.play_mode = mode
        self.timer.start()
        self.scene.update()
        self.timeline.update()

    def stop_play(self):
        self.play_mode = None
        self.timer.stop()
        self.scene.update()
        self.timeline.update()

    def _toggle_play(self):
        self.stop_play() if self.play_mode is not None \
            else self.start_play("once")

    def _toggle_loop(self):
        self.stop_play() if self.play_mode == "loop" \
            else self.start_play("loop")

    def markers(self):
        out = {"jumpframe": [], "dropframe": [], "landframe": [],
               "sound": set(), "spawn": set(), "slam": set()}
        if self.anim is None:
            return out
        j = bd.jump_cmds(self.anim)
        for src, dst in (("jump", "jumpframe"), ("drop", "dropframe"),
                         ("land", "landframe")):
            v = j[src]
            if v is None:
                continue
            out[dst] = [v[0]] if isinstance(v, tuple) else [v]
        for i, fr in enumerate(self.anim.frames()):
            if any(c == "sound" for _, c, _ in fr["extras"]):
                out["sound"].add(i)
        for c in bd.anim_slam_calls(self.anim):
            if c["frame"] >= 0:
                out["slam"].add(c["frame"])
        return out

    def _step(self):
        """推进一个游戏刻（播放和快进共用）。

        施技者换帧 → 执行这一帧的 @cmd → 绑定/抛飞物理 →
        受击方**按它自己的 delay** 独立演进（绑定中也一样走）。
        """
        if self.main is None:
            return False
        changed = self.main.tick()           # 施技者换帧？
        landed = self._main_jump_land()      # 空中帧内落地 → 跳 landframe
        if changed or landed:
            self.sim.on_frame(self.main.frame)
        self.sim.tick()
        v = self.victim
        if v is not None:
            if v.tick():                     # 受击方自己的帧走完了
                self.sim.on_victim_anim_end()
        return changed or landed

    def _main_jump_land(self):
        """施技者空中帧内落地 → 跳到 landframe（不等本帧 delay 完）。

        返回 True 表示跳了帧（和普通换帧一样要触发 on_frame）。
        """
        m = self.main
        track = getattr(m, "track", None) if m is not None else None
        if track is None or not m.frames:
            return False
        lt = track.land_tick_at(m.frame)
        if lt is None or m.tick_elapsed() < lt:
            return False
        land = track.jump.get("land")
        if land is None or land[0] >= len(m.frames):
            return False
        m.frame = land[0]
        m.wait = bd.delay_of(m.frames[m.frame])
        m.done = False
        return True

    def _tick(self):
        if self.play_mode is None:
            self.timer.stop()
            return
        if self._step():
            self.timeline.ensure_visible(self.main.frame)
            self._highlight_cmd_frame(self.main.frame)
        self._check_slam_hit()          # 追加攻击：被扔出去后攻击框可命中
        self._advance_fx()              # 白闪衰减 + 命中爆闪特效推进/过期
        self._flush_log()
        self._fill_progress()
        if self.scene.follow and self.main is not None:
            self.scene.cam_x = self.main.pos()[0]
        if self.main is not None and self.main.done \
                and self.play_mode == "once":
            # 施技者演完了，但受击方可能还在飞 / 倒地 / 爬起来——
            # 等它回到 idle（或躺平）再停，否则受身反应会冻在半截
            v = self.victim
            if v is None or (not v.flying
                             and v.state in ("", "idle", "down")):
                self.stop_play()
        self.scene.update()
        self.timeline.update()

    def _advance_fx(self):
        """白闪衰减、命中爆闪特效推进并过期（与攻击预览一致）。

        之前这里漏了 flash 衰减和 fx 推进：受击方白闪会一直停在满值（变成
        一大片白块），命中爆闪也永远卡在第一帧。
        """
        for a in self.actors:
            if getattr(a, "flash", 0) > 0:
                a.flash -= 1
        self.fx = [f for f in self.fx if f["t"] < f["life"]]
        for f in self.fx:
            f["t"] += 1

    # ---------------- 追加攻击（被扔出去后的攻击框命中） ----------------
    def _check_slam_hit(self):
        """摔技后的追加攻击：施技者攻击框 vs 受击方 bbox。

        slamstart ~ throw 之间受击方被抓住（bind 非空）时**忽略**碰撞；
        被扔出去（flying / thrown_state）后恢复常规碰撞，让后续的
        attack box 能击中还浮在空中的实体。
        """
        m, v = self.main, self.victim
        if m is None or v is None or m.cur is None or v.cur is None:
            return
        if v.bind is not None:
            return                      # 被抓：忽略攻击框碰撞
        if self._slam_hit_frame == m.frame:
            return                      # 本帧已经命中过，不重复
        atk = bd.attack_box(m.cur)
        if atk is None:
            return
        bb = bd.bbox_of(v.cur)
        if bb is None:
            return
        mb = m.scene_box(atk[:4] + (atk[6] or 40,))
        vb = v.scene_box(bb)
        if not bd.boxes_overlap(mb, vb):
            return
        self._slam_hit_frame = m.frame
        self._slam_hit(atk)

    def _slam_hit(self, atk):
        v = self.victim
        if v is None or self.sim is None:
            return
        drop = 1 if atk[5] >= 1 else 0
        self.sim.damage(atk[4], drop, ATK_VALUES.get("ATK_NORMAL", 0),
                        self.main.frame, "追加攻击")
        self.sim.say("i", f"追加攻击命中：伤害 {atk[4]}"
                     f"（{'击倒' if drop else '受击'}）",
                     self.main.frame)

    # ---------------- 双动画进度对照 ----------------
    def _prog_cells(self, a, state):
        """一个角色当前的动画进度：帧号、本帧 delay、已过 / 还剩多少。"""
        if a is None or not a.frames:
            return ["—", "—", "—", "—", "—", "—", state]
        n = len(a.frames)
        i = min(a.frame, n - 1)
        d = bd.delay_of(a.frames[i])
        rest = max(0, int(a.wait))
        elapsed = max(0, int(d) - rest)
        if a.loop:
            rest_all = "∞（循环）"
        else:
            rest_all = str(rest + sum(bd.delay_of(f)
                                      for f in a.frames[i + 1:]))
        return [a.anim.name if a.anim else "?", f"{i} / {n - 1}", str(d),
                str(elapsed), str(rest), rest_all, state]

    def _victim_state_text(self, v):
        if v is None:
            return "（没有受击对象）"
        if v.flying:
            return "飞出去（已解绑）"
        if getattr(v, "frozen", False):
            return f"钉在最后一帧不动（缺 rise / 后续动画，{v.dir_text()}）"
        if v.bind:
            return ("被抓住，但已经不配合！" if getattr(v, "uncoop", False)
                    else f"被抓住（配合中，{v.dir_text()}）")
        if v.state == "down":
            return "躺地（stayDown 未到时）"
        if v.state in ("fall", "fall7", "fall2"):
            return "倒地"
        if v.state == "rise":
            return "爬起来"
        return "idle"

    def _fill_progress(self):
        """刷新“施技者播到哪一帧时，受击方播到了哪一帧”这张表。"""
        t = getattr(self, "tbl_prog", None)
        if t is None:
            return
        m = self.main
        fns = []
        if m is not None and getattr(self, "sim", None):
            fns = [bd.slam_label(c["func"]) for c in self.sim.calls
                   if c["frame"] == m.frame]
        mst = "本帧命令：" + "、".join(fns) if fns else "本帧没有摔技命令"
        rows = [["施技者"] + self._prog_cells(m, mst),
                ["受击者"] + self._prog_cells(self.victim,
                                              self._victim_state_text(
                                                  self.victim))]
        t.setRowCount(0)
        for r, cells in enumerate(rows):
            t.insertRow(r)
            for c, txt in enumerate(cells):
                it = QTableWidgetItem(str(txt))
                if c == 0:
                    f = it.font()
                    f.setBold(True)
                    it.setFont(f)
                if c == 7 and r == 1 and "不配合" in str(txt):
                    it.setForeground(ERR_COLOR)
                t.setItem(r, c, it)

    # ---------------- 日志 / 受身检查 ----------------
    def _flush_log(self):
        lines = []
        for t, fr, lv, txt in self.sim.log:
            mark = {"i": "·", "w": "⚠", "e": "✖"}.get(lv, "·")
            where = "" if fr is None else f"[{fr}] "
            lines.append(f"{mark} {where}{txt}")
        self.logbox.setPlainText("\n".join(lines))
        sb = self.logbox.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _fill_check(self):
        v = self.victim
        if v is None:
            self.lbl_check.setText(
                "<span style='color:#c07a1a'>先挑一个受击对象</span>")
            return
        need = [("fall7", "slamstart 的 ATK_NORMAL7（drop=1 走 falls 表）"),
                ("fall", "finish Type=1 / 通用击倒"),
                ("pain7", "不带 drop 的 ATK_NORMAL7"),
                ("pain", "普通受击"),
                ("rise", "爬起来"), ("land", "落地")]
        miss = []
        for k, why in need:
            if bd.anim_of(v.doc, k) is None:
                miss.append(f"{k}（{why}）")
        if not miss:
            self.lbl_check.setText(
                f"<span style='color:#8fd18f'>受身齐全："
                f"{v.name} 有 fall7 / fall / pain7 / pain / rise / land"
                "</span>")
        else:
            self.lbl_check.setText(
                "<span style='color:#e27828'>缺受身："
                + "、".join(miss)
                + "</span>　—— 缺的那一步会用异常形式演出来")

    # ---------------- 命令表 ----------------
    def _fill_cmd_table(self):
        self.tbl.blockSignals(True)
        self.tbl.setRowCount(0)
        for c in self.sim.calls:
            r = self.tbl.rowCount()
            self.tbl.insertRow(r)
            spec = bd.SLAM_FUNCS.get(c["func"])
            vals = [str(c["frame"] if c["frame"] >= 0 else "-"),
                    bd.slam_label(c["func"]), " ".join(c["args"]),
                    (spec[2] if spec else "（@script 块里调用的）"),
                    str(c["line"])]
            for col, txt in enumerate(vals):
                it = QTableWidgetItem(txt)
                if col == 1:
                    it.setForeground(SLAM_GOLD)
                self.tbl.setItem(r, col, it)
            self.tbl.setRowHeight(r, 20)
        self.tbl.blockSignals(False)
        # 表格刚重建过：按当前帧重新刷一遍高亮（force 覆盖缓存）
        self._highlight_cmd_frame(
            self.main.frame if self.main else -1, force=True)

    def _highlight_cmd_frame(self, frame, force=False):
        """时间轴拖到 / 播到第 frame 帧 → 右侧命令表实时高亮这帧的条目。

        只改底色与字重，不动 currentRow（双击改参数仍以用户自己选中的
        那一行为准）。帧没变就早退，播放时每刻调用也不会有额外开销。
        """
        if frame == self._hl_frame and not force:
            return
        self._hl_frame = frame
        t = self.tbl
        hi_bg = QColor(255, 196, 42, 58)
        first = -1
        t.blockSignals(True)
        for r, c in enumerate(self.sim.calls):
            on = (c["frame"] == frame)
            for col in range(t.columnCount()):
                it = t.item(r, col)
                if it is None:
                    continue
                it.setBackground(hi_bg if on else QBrush())
                f = it.font()
                f.setBold(bool(on))
                it.setFont(f)
            if on and first < 0:
                first = r
        t.blockSignals(False)
        if first >= 0:
            it = t.item(first, 0)
            if it is not None:
                t.scrollToItem(it, QAbstractItemView.PositionAtCenter)

    def _on_layer(self, _i):
        self.layer_mode = self.cmb_layer.currentData() or "z"
        self.scene.update()
        self.status_tip("层设置：" + self.cmb_layer.currentText())

    def _cur_call(self):
        r = self.tbl.currentRow()
        if r < 0 or r >= len(self.sim.calls):
            return None
        return self.sim.calls[r]

    def _edit_cmd(self, _idx=None):
        c = self._cur_call()
        if c is None:
            return
        if c["where"] != "@cmd":
            QMessageBox.information(
                self, "改命令",
                "这一条是在 @script 块里调用的，请到文本里改。")
            return
        nframes = len(self.main.frames) if self.main else 0
        dlg = CmdEditDialog(self, c["func"], c["args"], nframes)
        # gauge 一动就临时预览：只改模拟器的参数，不落进文档
        dlg.valueChanged.connect(
            lambda args, li=c["line"]: self._live_preview_args(li, args))
        if dlg.exec_() != QDialog.Accepted:
            self._clear_live_preview()   # 取消 = 按原参数重演一遍
            return
        args = dlg.values()
        self._clear_live_preview(replay=False)   # 下面 _after_edit 会重演
        self._push_undo()          # 摔技窗口自己的撤销栈
        ln = self.anim.lines[c["line"]]
        ln.set_args("@cmd", [c["func"]] + args)
        self._after_edit()

    def _live_preview_args(self, line, args):
        """参数对话框拖 gauge：临时替换这条 @cmd 的参数并重演到当前帧。

        不写文档、不记撤销，纯预览。画面上的动画帧、位置、朝向都会
        跟着新参数立刻变（等于把整套摔技从头快进到当前帧）。
        """
        self._live_override = (line, list(args))
        self.reset_keep_frame()

    def _clear_live_preview(self, replay=True):
        self._live_override = None
        if getattr(self, "sim", None) is not None:
            self.sim.arg_override = None
        if replay:
            self.reset_keep_frame()

    # ---- 场景里拖受击方：位置落实为 position 参数 ----
    def on_victim_dragged(self, x, z):
        """拖动中：实时改绑定偏移，让 follow_bind() 不再把人拉回原位。"""
        self._drag_pos = (x, z)
        v = self.victim
        if v is None:
            return
        if v.bind:
            host, _dx, _dz, dy = v.bind
            hx, hz, _hy = host.pos()
            sgn = 1.0 if host.direction == 1 else -1.0
            v.bind = (host, sgn * (x - hx), z - hz, dy)
        self.scene.update()

    def _position_call_for_drag(self):
        """找该由拖动来改的那条 position：优先「当前帧正在生效」的那条。"""
        fr = self.main.frame if self.main else 0
        calls = [c for c in self.sim.calls
                 if c["func"] == "position" and c["where"] == "@cmd"]
        cur = [c for c in calls if c["frame"] <= fr]
        return (cur or calls)[-1] if (cur or calls) else None

    def on_victim_drag_end(self, x, z):
        """松手：把拖到的位置反算成 position 的 dx / dz 写回 TXT。"""
        if self._drag_pos is None or self.main is None:
            return
        self._drag_pos = None
        c = self._position_call_for_drag()
        if c is None:
            self.status_tip("这套摔技里还没有 position 命令，先插一条再拖")
            return
        hx, hz, _hy = self.main.pos()
        sgn = 1.0 if self.main.direction == 1 else -1.0
        dx, dz = sgn * (x - hx), z - hz
        args = list(c["args"]) + ["0"] * 5
        args = args[:5]
        args[1] = f"{round(dx):g}"
        args[3] = f"{round(dz):g}"
        self._push_undo()
        self.anim.lines[c["line"]].set_args("@cmd", [c["func"]] + args)
        self._after_edit()
        self.status_tip(f"已写回 position：dx {args[1]}　dz {args[3]}")

    def _insert_cmd(self):
        frames = self.anim.frames() if self.anim else []
        dlg = CmdInsertDialog(self, len(frames),
                              self.main.frame if self.main else 0)
        if dlg.exec_() != QDialog.Accepted:
            return
        fi = min(dlg.frame(), max(0, len(frames) - 1))
        start = frames[fi]["line_idx"]
        for i in range(start - 1, -1, -1):
            if self.anim.lines[i].cmd() == "frame":
                start = i + 1
                break
        else:
            start = 0
        self._push_undo()
        self.anim.lines.insert(
            start, Line(canon_line("@cmd", [dlg.func()] + dlg.args(), True)))
        self._after_edit()

    def _delete_cmd(self):
        c = self._cur_call()
        if c is None:
            return
        if c["where"] != "@cmd":
            QMessageBox.information(self, "删命令",
                                    "@script 块里的调用请到文本里删。")
            return
        r = QMessageBox.question(
            self, "删命令", f"删掉第 {c['frame']} 帧上的 @cmd {c['func']}？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if r != QMessageBox.Yes:
            return
        self._push_undo()
        del self.anim.lines[c["line"]]
        self._after_edit()

    def _after_edit(self):
        """改完命令：重新扫描 + 回写面板 + 重演。"""
        self.panel._mark_dirty()
        try:
            self.panel._refresh_all()     # 列表上的 A / f / S 标记也跟着变
        except Exception:
            pass
        f = self.main.frame if self.main else 0
        self.reset()
        self.seek(f)
        self._fill_cmd_table()
        self.scene.update()
        self.timeline.update()

    # ---------------- 本窗口自己的撤销栈（不和主程序混用） ----------------
    def _cur_text(self):
        return self.doc.to_text() if self.doc is not None else ""

    def _push_undo(self):
        """改动**之前**喊一声：把当前文本压进本窗口的栈。"""
        cur = self._cur_text()
        if self._undo and self._undo[-1] == cur:
            return
        self._undo.append(cur)
        if len(self._undo) > 60:
            self._undo.pop(0)
        self._redo.clear()

    def _apply_text(self, txt):
        """把整份文本写回文档，并把窗口刷新到一致状态。"""
        if self.doc is None or not txt:
            return
        name = self.anim.name if self.anim else None
        self.doc.load_text(txt, self.doc.path)
        if name:                      # load_text 重建了 anims：重新认领
            for a in self.doc.anims:
                if a.name == name:
                    self.anim = a
                    break
        f = self.main.frame if self.main else 0
        self.panel._mark_dirty()
        try:
            self.panel._refresh_all()
        except Exception:
            pass
        self.reset()
        self.seek(f)
        self._fill_cmd_table()
        self.scene.update()
        self.timeline.update()

    def undo_edit(self):
        """Ctrl+Z：撤掉本窗口里上一次改动（主程序的撤销栈不受影响）。"""
        if not self._undo:
            self.status_tip("摔技窗口里没有可撤销的改动")
            return
        self._redo.append(self._cur_text())
        self._apply_text(self._undo.pop())
        self.status_tip("已撤销（Ctrl+Shift+Z 重做）")

    def redo_edit(self):
        if not self._redo:
            self.status_tip("没有可重做的改动")
            return
        self._undo.append(self._cur_text())
        self._apply_text(self._redo.pop())
        self.status_tip("已重做")

    def status_tip(self, msg):
        """窗口里没有状态栏：借顶部标题那行字显示一会儿。"""
        self.lbl_anim.setText(f"<b>{self.anim.name}</b>　{msg}"
                              if self.anim else msg)
        QTimer.singleShot(2600, self._fill_title)

    # ---------------- 杂项 ----------------
    def _on_view(self):
        self.scene.show_boxes = self.ck_boxes.isChecked()
        self.scene.show_grid = self.ck_grid.isChecked()
        self.scene.show_shadow = self.ck_shadow.isChecked()
        self.scene.follow = self.ck_follow.isChecked()
        self.scene.update()

    def keyPressEvent(self, e):
        # 摔技窗口用自己的撤销栈（Ctrl+Z / Ctrl+Shift+Z / Ctrl+Y），
        # 与主程序的撤销互不干扰
        if e.modifiers() & Qt.ControlModifier and e.key() == Qt.Key_Z:
            self.redo_edit() if (e.modifiers() & Qt.ShiftModifier) \
                else self.undo_edit()
            return
        if e.modifiers() & Qt.ControlModifier and e.key() == Qt.Key_Y:
            self.redo_edit()
            return
        if e.key() in (Qt.Key_Space, Qt.Key_Left, Qt.Key_Right,
                       Qt.Key_Home, Qt.Key_End):
            self.timeline.keyPressEvent(e)
            return
        if e.key() == Qt.Key_Escape:
            self.close()
            return
        super().keyPressEvent(e)

    def closeEvent(self, e):
        self.timer.stop()
