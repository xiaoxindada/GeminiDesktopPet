"""行走与跑步：世界锁脚规划、踝-膝-髋反解与柔性次级摆动（纯数学，无 Qt 依赖）。

约定：
- 相位以「周期」计时，相位 0 为前侧（左）脚着地；另一只脚恒差半个周期。
- 脚部偏移以「基准像素」表示（1.0x 缩放），朝行进方向为正。
- 骨架贴图统一朝左，因此贴图坐标系中的「向前」是 -x；角度沿用 QPainter 正方向（顺时针）。
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from enum import Enum
import math
import random
from typing import Optional, Sequence

TWO_PI = 2.0 * math.pi


def _clamp(value: float, low: float, high: float) -> float:
    return low if value < low else high if value > high else value


def _smoothstep(p: float) -> float:
    p = _clamp(p, 0.0, 1.0)
    return p * p * (3.0 - 2.0 * p)


class _PeriodicCurve:
    """周期单调三次插值曲线：关键帧之间一阶连续且不过冲，平台段保持绝对水平。"""

    def __init__(self, keys: Sequence[tuple[float, float]]) -> None:
        self._xs = [k[0] for k in keys] + [keys[0][0] + 1.0]
        self._ys = [k[1] for k in keys] + [keys[0][1]]
        n = len(keys)
        secants = [
            (self._ys[i + 1] - self._ys[i]) / (self._xs[i + 1] - self._xs[i]) for i in range(n)
        ]
        slopes = []
        for i in range(n):
            left, right = secants[i - 1], secants[i]
            slopes.append(0.0 if left * right <= 0.0 else 2.0 * left * right / (left + right))
        self._ms = slopes + [slopes[0]]

    def __call__(self, x: float) -> float:
        x = self._xs[0] + (x - self._xs[0]) % 1.0
        i = min(bisect_right(self._xs, x) - 1, len(self._xs) - 2)
        h = self._xs[i + 1] - self._xs[i]
        t = (x - self._xs[i]) / h
        t2, t3 = t * t, t * t * t
        return (
            (2.0 * t3 - 3.0 * t2 + 1.0) * self._ys[i]
            + (t3 - 2.0 * t2 + t) * h * self._ms[i]
            + (-2.0 * t3 + 3.0 * t2) * self._ys[i + 1]
            + (t3 - t2) * h * self._ms[i + 1]
        )


class WalkGaitMode(str, Enum):
    WALK = "walk"
    RUN = "run"


def choose_gait_mode() -> WalkGaitMode:
    """每次自主出发只抽取一次，途中折返沿用相同步态。"""
    return WalkGaitMode.RUN if random.random() < 0.40 else WalkGaitMode.WALK


@dataclass(frozen=True)
class GaitProfile:
    """单种画风的步态参数（1.0x 缩放基准）。"""

    cruise_speed: float  # 巡航速度 px/s
    stride_px: float  # 一个完整步态周期（左右各一步）前进的距离
    duty: float  # 单脚支撑比例；大于半周期有双支撑，小于半周期有腾空
    settle_cadence: float  # 收步并脚时的步频（周期/秒）
    clearance_px: float  # 摆动脚额外离地高度
    kick: float = 0.0  # 后勾幅度占整步距离的比例
    lift_curve: Optional[_PeriodicCurve] = None

    @property
    def cadence(self) -> float:
        return self.cruise_speed / self.stride_px

    @property
    def reach_px(self) -> float:
        """支撑期行程的一半。"""
        return self.stride_px * self.duty * 0.5

    @property
    def landing_px(self) -> float:
        # 跑步中足在重心附近触地，把更多行程留给后蹬，以免前伸直腿顶起骨盆。
        return self.reach_px * (0.76 if self.duty < 0.5 else 1.0)


# 摆动期按离地到落地的归一化时间采样。标准版先收小腿再送膝伸足；
# Q 版短腿在后蹬后提早到达峰值，经过髋下时放低脚掌，给单段腿留出长度。
_RUN_KICK = _PeriodicCurve(((0.0, 0.0), (0.30, -1.0), (0.55, 0.0), (0.74, 0.29), (0.94, 0.0)))
_STD_RUN_LIFT = _PeriodicCurve(
    ((0.0, 0.0), (0.08, 0.39), (0.33, 1.0), (0.60, 0.78), (0.83, 0.51), (0.92, 0.32))
)
_CHIBI_RUN_LIFT = _PeriodicCurve(
    ((0.0, 0.0), (0.10, 0.76), (0.20, 1.0), (0.37, 0.58), (0.50, 0.45), (0.74, 0.60), (0.91, 0.39))
)

STD_WALK_GAIT = GaitProfile(130.0, 112.0, 0.59, 1.55, 11.5)
STD_RUN_GAIT = GaitProfile(224.0, 156.0, 0.40, 1.95, 34.0, kick=0.16, lift_curve=_STD_RUN_LIFT)
CHIBI_WALK_GAIT = GaitProfile(104.0, 74.0, 0.56, 1.85, 7.5)
CHIBI_RUN_GAIT = GaitProfile(180.0, 106.0, 0.38, 2.15, 14.0, kick=0.07, lift_curve=_CHIBI_RUN_LIFT)
STD_GAIT = STD_WALK_GAIT
CHIBI_GAIT = CHIBI_WALK_GAIT


def gait_profile(is_standard: bool, gait_mode: WalkGaitMode) -> GaitProfile:
    if gait_mode == WalkGaitMode.RUN:
        return STD_RUN_GAIT if is_standard else CHIBI_RUN_GAIT
    return STD_WALK_GAIT if is_standard else CHIBI_WALK_GAIT


def _swing_path(s: float, profile: GaitProfile, distance: float) -> tuple[float, float]:
    """返回摆动脚相对起点的世界位移和鞋底净空，短促并脚时一并减小抬脚量。"""
    step = _clamp(abs(distance) / profile.stride_px, 0.0, 1.0)
    advance = distance * _smoothstep(s)
    if profile.kick:
        advance += profile.kick * max(0.0, distance) * _RUN_KICK(s)
    height = profile.lift_curve(s) if profile.lift_curve else math.sin(math.pi * s) ** 2
    return advance, profile.clearance_px * math.sqrt(step) * height


@dataclass(frozen=True)
class FootPose:
    """单脚在当前帧的步态状态（供运动学反解消费）。"""

    offset: float = 0.0  # 鞋底相对髋部的前向偏移（基准像素）
    cycle: float = 0.0  # 该脚自身的周期相位 [0, 1)，0 为着地
    roll: float = 0.0  # 脚跟着地 / 脚尖蹬离滚动幅度 [0, 1]
    lift: float = 0.0  # 摆动离地高度（基准像素）


def _foot_roll(offset: float, profile: GaitProfile) -> float:
    """脚落在髋部正下方时踩平，前伸或后蹬时才充分滚动。"""
    return _smoothstep(abs(offset) / (0.65 * profile.landing_px))


def steady_foot(cycle: float, profile: GaitProfile, blend: float = 1.0) -> FootPose:
    """匀速巡航时的闭式解：支撑期偏移随身体前进线性后退，因而脚底相对地面零位移。"""
    u = cycle % 1.0
    offset = profile.landing_px - profile.stride_px * u
    if u < profile.duty:
        return FootPose(offset * blend, u, _foot_roll(offset, profile) * blend, 0.0)
    s = (u - profile.duty) / (1.0 - profile.duty)
    advance, lift = _swing_path(s, profile, profile.stride_px)
    return FootPose((offset + advance) * blend, u, blend, lift * blend)


# 摆动进度超过该比例后落点不再更改；收步时距目标多近即视为站定
_RETARGET_LIMIT = 0.62
_HOME_TOLERANCE_PX = 1e-5
# 收步时身体停稳后的并脚步频上限（周期/秒）
_SETTLE_FAST_CADENCE = 3.6


@dataclass
class _Foot:
    phase_offset: float
    offset: float = 0.0
    cycle: float = 0.0
    swinging: bool = False
    lift_cycle: float = 0.0
    lift_from: float = 0.0
    lift_roll: float = 0.0
    lift: float = 0.0
    target: float = 0.0
    homed: bool = True
    transition: Optional[tuple[float, float, float]] = None

    def swing_progress(self) -> float:
        return _clamp((self.cycle - self.lift_cycle) / (1.0 - self.lift_cycle), 0.0, 1.0)

    def take_off(self, cycle: float, profile: GaitProfile) -> None:
        self.swinging = True
        self.lift_cycle = cycle
        self.lift_from = self.offset
        self.lift_roll = _foot_roll(self.offset, profile)
        self.transition = None

    def replan(self, profile: GaitProfile, progress: float) -> None:
        """以当前脚位为新曲线的起点，保留已飞过的行程。"""
        advance, lift = _swing_path(progress, profile, self.target - self.lift_from)
        self.transition = (progress, self.offset - self.lift_from - advance, self.lift - lift)

    def pose(self, profile: GaitProfile) -> FootPose:
        if not self.swinging:
            # 折返末段可能把支撑延长到原来的摆动区间，脚掌应踩平而非贴地后勾。
            hold = _smoothstep((self.cycle - profile.duty) / 0.10)
            return FootPose(self.offset, self.cycle, _foot_roll(self.offset, profile) * (1.0 - hold), 0.0)
        s = self.swing_progress()
        # 滚动幅度从离地瞬间平滑过渡到预计落点幅度，保证支撑 / 摆动切换时脚踝角度连续
        land_roll = _foot_roll(self.target, profile)
        roll = self.lift_roll + (land_roll - self.lift_roll) * _smoothstep(s)
        return FootPose(self.offset, self.cycle, roll, self.lift)


class FootPlanner:
    """世界锁脚规划器。

    支撑脚按窗口真实位移反向平移，等价于钉在桌面上；摆动脚飞向预测落点。
    起步、变速、刹停都由落点决定脚的位置，而不是缩放动画幅度，因此任何速度曲线下都不滑步。
    """

    def __init__(self, profile: GaitProfile = STD_GAIT) -> None:
        self.profile = profile
        self.phase = 0.0
        self.front = _Foot(0.0)
        self.back = _Foot(0.5)

    @property
    def settled(self) -> bool:
        return self.front.homed and self.back.homed

    @property
    def nearly_settled(self) -> bool:
        """最后一只脚已进入落地段。"""
        return all(
            foot.homed or (foot.swinging and foot.swing_progress() >= _RETARGET_LIMIT)
            for foot in (self.front, self.back)
        )

    @property
    def committed_ahead(self) -> Optional[float]:
        """已落地（或即将落地、来不及改道）的前方脚相对髋部的前伸量；没有则返回 None。"""
        ahead = [
            foot.target if foot.swinging else foot.offset
            for foot in (self.front, self.back)
            if not foot.swinging or foot.swing_progress() >= _RETARGET_LIMIT
        ]
        best = max(ahead, default=0.0)
        return best if best > 3.0 else None

    def plant_home(self) -> None:
        """双脚立即并拢到髋部正下方。"""
        for foot in (self.front, self.back):
            foot.offset = foot.lift_from = foot.target = foot.lift_roll = foot.lift = 0.0
            foot.transition = None
            foot.swinging = False
            foot.homed = True

    def begin(self, profile: GaitProfile, *, turning: bool = False) -> None:
        """起步时从并脚站姿迈出，折返时从上一步的实际落点接续。"""
        self.profile = profile
        # 朝向反转后，左右图层互换，前进轴取反。保留原来的着地点，避免两脚瞬移到中间。
        front, back = (-self.back.offset, -self.front.offset) if turning else (0.0, 0.0)
        self.plant_home()
        self.front.offset, self.back.offset = front, back
        first = self.front if front <= back else self.back
        # 跑步从单支撑起跑，首摆略短；直接从 duty 起步会让另一只脚处于上轮腾空段。
        self.phase = max(0.5, profile.duty) - first.phase_offset
        for foot in (self.front, self.back):
            foot.homed = False
            foot.cycle = (self.phase + foot.phase_offset) % 1.0
        first.take_off(first.cycle, profile)
        first.target = first.offset

    def poses(self) -> tuple[FootPose, FootPose]:
        return (self.front.pose(self.profile), self.back.pose(self.profile))

    def switch_profile(self, profile: GaitProfile) -> None:
        """切换画风时保留双脚支撑/摆动状态，并将进度和落点映射到新步态。"""
        if self.profile is profile:
            return
        # 着地相位始终为 0，不按步幅缩放世界落点。已离地的脚沿用本步实际起摆相位，
        # 将新旧轨迹差在剩余摆动中消掉；未离地的脚由下一帧检查新的抬脚阈值。
        self.profile = profile
        for foot in (self.front, self.back):
            if foot.swinging:
                foot.replan(profile, foot.swing_progress())

    def step(
        self,
        dt: float,
        travel: float,
        speed: float,
        *,
        stop_distance: Optional[float] = None,
        settle_cadence: Optional[float] = None,
        turning: bool = False,
    ) -> None:
        """推进一帧。travel 为本帧前进位移；stop_distance 非空表示正在收步，值为剩余刹车距离。"""
        if self.settled and stop_distance == 0.0 and travel == 0.0:
            return
        profile = self.profile
        settling = stop_distance is not None
        cruise_rate = max(speed / profile.stride_px, profile.cadence * 0.95)
        rate = cruise_rate
        if settling:
            # 身体越慢并脚越快，避免站定后还在原地慢慢收脚
            slowed = 1.0 - _clamp(speed / profile.cruise_speed, 0.0, 1.0)
            base = settle_cadence or profile.settle_cadence
            rate = max(cruise_rate, base + (_SETTLE_FAST_CADENCE - base) * slowed)
        self.phase = (self.phase + rate * dt) % 1.0
        ahead = profile.landing_px * speed / (rate * profile.stride_px)
        for foot in (self.front, self.back):
            self._step_foot(foot, dt, travel, speed, rate, ahead, stop_distance, turning)

    def _step_foot(
        self,
        foot: _Foot,
        dt: float,
        travel: float,
        speed: float,
        rate: float,
        ahead: float,
        stop_distance: Optional[float],
        turning: bool,
    ) -> None:
        duty = self.profile.duty
        prev_cycle = foot.cycle
        prev_s = foot.swing_progress() if foot.swinging else 0.0
        foot.cycle = (self.phase + foot.phase_offset) % 1.0
        # 身体前移后，所有固定在世界坐标中的参考点都相对髋部后退
        foot.offset -= travel
        foot.lift_from -= travel
        foot.target -= travel
        if not foot.swinging:
            foot.homed = stop_distance is not None and abs(foot.offset - stop_distance) < _HOME_TOLERANCE_PX
            # 切换后若新阈值已经过去，立即从原地起摆，不能等下一周期。
            if foot.homed or foot.cycle < duty:
                return
            # 折返末段保留两脚的实际着地点，避免刚抬起一只脚就切换朝向。
            if turning and speed < 0.38 * self.profile.cruise_speed:
                return
            foot.take_off(max(prev_cycle, duty), self.profile)
            foot.target = ahead + speed * (1.0 - foot.cycle) / rate if stop_distance is None else stop_distance

        if foot.cycle < prev_cycle:
            foot.offset = foot.target
            foot.lift = 0.0
            foot.swinging = False
            foot.homed = stop_distance is not None and abs(foot.target - stop_distance) < _HOME_TOLERANCE_PX
            return
        s = foot.swing_progress()
        if stop_distance is not None:
            # 刹车改道只改终点，保留上一帧的实际脚位，避免快落地时脚尖突然缩回。
            if prev_s < _RETARGET_LIMIT and abs(foot.target - stop_distance) > _HOME_TOLERANCE_PX:
                foot.target = stop_distance
                foot.replan(self.profile, prev_s)
        elif s < _RETARGET_LIMIT:
            goal = ahead + speed * (1.0 - foot.cycle) / rate
            foot.target += (goal - foot.target) * (1.0 - math.exp(-24.0 * dt))
        advance, lift = _swing_path(s, self.profile, foot.target - foot.lift_from)
        if foot.transition is not None:
            start, dx, dy = foot.transition
            remaining = 1.0 - _smoothstep((s - start) / min(0.3, 1.0 - start))
            advance += dx * remaining
            lift += dy * remaining
        foot.offset = foot.lift_from + advance
        foot.lift = max(0.0, lift)


# ==================== 骨架几何与反解 ====================

# 脚掌俯仰（度，正为脚尖上翘）：脚跟着地 → 踩平 → 脚跟抬起 → 脚尖蹬离 → 摆动中回勾
_STD_FOOT_PITCH = _PeriodicCurve(
    ((0.0, 15.0), (0.11, 0.0), (0.36, 0.0), (0.59, -23.0), (0.68, -34.0), (0.87, 4.0), (0.96, 15.0))
)
_CHIBI_FOOT_PITCH = _PeriodicCurve(
    ((0.0, 16.0), (0.10, 0.0), (0.33, 0.0), (0.56, -23.0), (0.65, -30.0), (0.86, 7.0), (0.95, 16.0))
)
_STD_RUN_PITCH = _PeriodicCurve(
    ((0.0, -6.0), (0.10, 0.0), (0.19, 0.0), (0.40, -32.0), (0.56, -55.0), (0.79, -13.0), (0.92, 3.0))
)
_CHIBI_RUN_PITCH = _PeriodicCurve(
    ((0.0, -5.0), (0.09, 0.0), (0.16, 0.0), (0.38, -26.0), (0.48, -35.0),
     (0.62, -10.0), (0.74, 1.0), (0.89, 6.0))
)
# 每步一次压缩与回弹。触地时继续屈膝吸收冲击，离地后才到达最高点。
_STD_RUN_BOUNCE = _PeriodicCurve(
    ((0.0, 1.8), (0.38, 11.0), (0.80, -0.5), (0.90, -4.3))
)

Point = tuple[float, float]


@dataclass(frozen=True)
class _FootShape:
    """鞋底轮廓（贴图坐标），用于让鞋底最低点始终贴住地面线。"""

    ankle: Point
    toe: Point
    heel: Point
    sole: tuple[Point, ...]
    ground_y: float
    art_pitch: float = 0.0  # 原画中鞋子自带的俯仰角


def _rotate(x: float, y: float, deg: float) -> Point:
    a = math.radians(deg)
    c, s = math.cos(a), math.sin(a)
    return (x * c - y * s, x * s + y * c)


def _solve_ankle(shape: _FootShape, flat_x: float, pitch: float, lift: float) -> tuple[float, float, float]:
    """鞋子绕脚跟或脚尖滚动，返回 (踝 x, 踝 y, 鞋层旋转角)；鞋底最低点恒在地面线上方 lift 处。"""
    rot = pitch - shape.art_pitch
    flat_rot = -shape.art_pitch
    pivot = shape.heel if pitch > 0.0 else shape.toe
    rel = (pivot[0] - shape.ankle[0], pivot[1] - shape.ankle[1])
    flat_px, _ = _rotate(rel[0], rel[1], flat_rot)
    now_px, _ = _rotate(rel[0], rel[1], rot)
    ankle_x = flat_x + flat_px - now_px
    angle = math.radians(rot)
    sn, cs = math.sin(angle), math.cos(angle)
    lowest = max((px - shape.ankle[0]) * sn + (py - shape.ankle[1]) * cs for px, py in shape.sole)
    return (ankle_x, shape.ground_y - lowest - lift, rot)


# 标准立绘贴图 337x977，Q 版贴图 555x640
STD_ART_SIZE = (337.0, 977.0)
CHIBI_ART_SIZE = (555.0, 640.0)
_STD_UNIT = 977.0 / 300.0  # 每基准像素对应的贴图像素
_CHIBI_UNIT = 640.0 / 240.0

STD_HIP: Point = (104.0, 545.0)
STD_KNEE: Point = (117.0, 686.0)
STD_ANKLE: Point = (102.0, 893.0)
_STD_THIGH_LEN = math.dist(STD_HIP, STD_KNEE)
_STD_SHIN_LEN = math.dist(STD_KNEE, STD_ANKLE)
_STD_MAX_REACH = _STD_THIGH_LEN + _STD_SHIN_LEN - 0.2
_STD_THIGH_REST = math.degrees(math.atan2(STD_HIP[0] - STD_KNEE[0], STD_KNEE[1] - STD_HIP[1]))
_STD_SHIN_REST = math.degrees(math.atan2(STD_KNEE[0] - STD_ANKLE[0], STD_ANKLE[1] - STD_KNEE[1]))
# 取 WalkRig 鞋层非透明像素下沿的凸包。后踢时最低点会越过原来的脚尖采样点。
_STD_FOOT = _FootShape(
    ankle=STD_ANKLE,
    toe=(45.0, 975.0),
    heel=(145.0, 967.0),
    sole=((25, 958), (26, 969), (28, 971), (33, 973), (41, 975), (47, 976), (57, 977),
          (76, 977), (87, 976), (129, 971), (137, 970), (143, 969), (145, 968), (146, 967)),
    ground_y=976.0,
)

CHIBI_HIP_L: Point = (196.4, 462.9)
CHIBI_HIP_R: Point = (287.0, 462.9)
CHIBI_PELVIS_X = (CHIBI_HIP_L[0] + CHIBI_HIP_R[0]) * 0.5
CHIBI_ANKLE_L: Point = (172.0, 581.0)
CHIBI_ANKLE_R: Point = (340.0, 566.0)
_CHIBI_FOOT_L = _FootShape(
    ankle=CHIBI_ANKLE_L,
    toe=(106.0, 611.0),
    heel=(183.0, 633.0),
    sole=((100, 609), (103, 612), (109, 616), (120, 621), (125, 623), (128, 624),
          (136, 626), (171, 634), (184, 634), (185, 633), (188, 628), (201, 604)),
    ground_y=636.0,
    art_pitch=16.5,
)
_CHIBI_FOOT_R = _FootShape(
    ankle=CHIBI_ANKLE_R,
    toe=(326.0, 638.0),
    heel=(380.0, 600.0),
    sole=((306, 616), (309, 625), (310, 627), (314, 633), (320, 639), (322, 640), (333, 640),
          (337, 639), (340, 638), (352, 632), (357, 628), (365, 620), (383, 597), (385, 594), (387, 590)),
    ground_y=638.0,
    art_pitch=-35.5,
)
# 站定时脚踝的横坐标：略微收向身体中线，贴合 3/4 视角
_CHIBI_FLAT_L = 197.0
_CHIBI_FLAT_R = 281.0
CHIBI_STANCE_X = (_CHIBI_FLAT_L + _CHIBI_FLAT_R) * 0.5
_CHIBI_MAX_LEG_STRETCH = 1.28


def _std_ankle_target(foot: FootPose, run: float = 0.0) -> tuple[float, float, float]:
    pitch = _mix(_STD_FOOT_PITCH(foot.cycle), _STD_RUN_PITCH(foot.cycle), run) * foot.roll
    return _solve_ankle(
        _STD_FOOT, STD_ANKLE[0] - foot.offset * _STD_UNIT, pitch, foot.lift * _STD_UNIT
    )


def _solve_std_leg(ankle: tuple[float, float, float], hip: Point) -> tuple[float, float, float]:
    """两段骨骼反解，返回 (大腿, 小腿, 鞋) 逐级相对转角。膝盖始终朝前弯。"""
    ax, ay, foot_rot = ankle
    dx, dy = ax - hip[0], ay - hip[1]
    dist = _clamp(
        math.hypot(dx, dy), abs(_STD_THIGH_LEN - _STD_SHIN_LEN) + 1.0, _STD_MAX_REACH
    )
    toward = math.degrees(math.atan2(-dx, dy))
    cos_hip = (_STD_THIGH_LEN**2 + dist**2 - _STD_SHIN_LEN**2) / (2.0 * _STD_THIGH_LEN * dist)
    cos_ankle = (_STD_SHIN_LEN**2 + dist**2 - _STD_THIGH_LEN**2) / (2.0 * _STD_SHIN_LEN * dist)
    thigh_dir = toward + math.degrees(math.acos(_clamp(cos_hip, -1.0, 1.0)))
    shin_dir = toward - math.degrees(math.acos(_clamp(cos_ankle, -1.0, 1.0)))
    thigh_rot = thigh_dir - _STD_THIGH_REST
    shin_rot = shin_dir - _STD_SHIN_REST
    return (thigh_rot, shin_rot - thigh_rot, foot_rot - shin_rot)


def _chibi_ankle_target(
    foot: FootPose, shape: _FootShape, flat_x: float, run: float
) -> tuple[float, float, float]:
    pitch = _mix(_CHIBI_FOOT_PITCH(foot.cycle), _CHIBI_RUN_PITCH(foot.cycle), run) * foot.roll
    # 在标准版高抬腿的途中切换形象，短腿只能继承自身活动范围内的净空。
    lift = min(foot.lift, CHIBI_RUN_GAIT.clearance_px)
    return _solve_ankle(
        shape, flat_x - foot.offset * _CHIBI_UNIT, pitch, lift * _CHIBI_UNIT
    )


def _solve_chibi_leg(
    ankle: tuple[float, float, float], shape: _FootShape, hip: Point, hip_shift: Point
) -> tuple[float, float, float, float, float]:
    """Q 版单段腿：旋转加轻微伸缩对准脚踝，返回 (腿转角, 腿伸缩, 踝 x, 踝 y, 鞋转角)。"""
    ax, ay, foot_rot = ankle
    dx, dy = ax - hip[0] - hip_shift[0], ay - hip[1] - hip_shift[1]
    rx, ry = shape.ankle[0] - hip[0], shape.ankle[1] - hip[1]
    rest_length = math.hypot(rx, ry)
    rot = math.degrees(math.atan2(-dx, dy) - math.atan2(-rx, ry))
    return (rot, math.hypot(dx, dy) / rest_length, ax, ay, foot_rot)


def _mix(walk: float, run: float, amount: float) -> float:
    return walk + (run - walk) * amount


def wave_offset(t: float, base: float, amp: float, phase: float, lag: float = 1.5) -> float:
    """柔性图层在归一化长度 t 处的偏移：根部固定，越靠末端越大且越滞后，形成顺势传递的波。"""
    if t <= 0.0:
        return 0.0
    return (t**1.6) * (base + amp * math.sin(phase - lag * t))


def _gait_frame(
    phase: float,
    blend: float,
    feet: Optional[tuple[FootPose, FootPose]],
    standard: bool,
    gait_mode: WalkGaitMode,
    run_blend: Optional[float],
) -> tuple[FootPose, FootPose, float]:
    profile = gait_profile(standard, gait_mode)
    if feet is None:
        cycle = phase / TWO_PI
        feet = steady_foot(cycle, profile, blend), steady_foot(cycle + 0.5, profile, blend)
    run = float(gait_mode == WalkGaitMode.RUN) if run_blend is None else _clamp(run_blend, 0.0, 1.0)
    return feet[0], feet[1], run


def _arm_swing(phase: float, run: float) -> float:
    # 跑步在腾空时两腿分得最开，摆臂的极值也随之提前，过中线时稍快。
    angle = phase - _mix(0.24, -0.22, run)
    return 1.06 * math.cos(angle) - 0.06 * math.cos(3.0 * angle)


def compute_std_walk_kinematics(
    phase: float,
    scale: float,
    blend: float = 1.0,
    speed_ratio: float = 1.0,
    *,
    feet: Optional[tuple[FootPose, FootPose]] = None,
    drag: float = 0.0,
    lean: float = 0.0,
    torso_width: float = 1.0,
    gait_mode: WalkGaitMode = WalkGaitMode.WALK,
    run_blend: Optional[float] = None,
) -> dict[str, float]:
    """标准立绘单帧骨架。phase 为弧度；feet 缺省时用匀速闭式解；drag/lean 为惯性弹簧输出。"""
    b = _clamp(blend, 0.0, 1.0)
    spd = _clamp(speed_ratio, 0.0, 1.25)
    front_pose, back_pose, run = _gait_frame(phase, b, feet, True, gait_mode, run_blend)
    beat = 2.0 * phase
    # 走路双支撑最低，跑步则在单脚承重时压缩，腾空时伸展。
    pendulum = 2.95 + 2.55 * math.cos(beat - 0.53)
    hip_ty = _mix(pendulum, _STD_RUN_BOUNCE(phase / math.pi), run) * b
    hip_tx = _mix(1.05, 1.65, run) * math.sin(beat - 0.65) * b
    front, back = _std_ankle_target(front_pose, run), _std_ankle_target(back_pose, run)
    hip_x = STD_HIP[0] + hip_tx * _STD_UNIT
    # 先求两个踝点共同允许的最高髋位，再做双段 IK。只让骨盆让位，绝不截短锁脚行程。
    for ax, ay, _ in (front, back):
        vertical = math.sqrt(max(0.0, _STD_MAX_REACH**2 - (ax - hip_x) ** 2))
        hip_ty = max(hip_ty, (ay - vertical - STD_HIP[1]) / _STD_UNIT)
    hip = (hip_x, STD_HIP[1] + hip_ty * _STD_UNIT)
    f_hip, f_knee, f_ankle = _solve_std_leg(front, hip)
    b_hip, b_knee, b_ankle = _solve_std_leg(back, hip)

    swing = _arm_swing(phase, run)
    arm_amp = b * (0.55 + 0.45 * min(1.0, spd))
    # 前倾时肩膀也在旋转，给前摆留出补偿。袖口随手臂角速度反向滞后。
    bias = _mix(5.0, 11.0, run)
    arc = _mix(27.0, 41.0, run) * swing
    flow = _mix(6.0, 10.0, run) * math.sin(phase - 0.52 + 0.4 * run) * arm_amp
    wind = (_mix(1.0, 4.0, run) * spd + 2.8 * drag) * b
    pitch = -_mix(3.6, 10.6, run) * spd + _mix(1.1, 1.85, run) * math.sin(beat - 0.65)
    tail = -5.0 - 17.0 * run + (10.5 + 3.0 * run) * math.sin(phase - 0.9)
    return {
        "torso_width": torso_width,
        "front_hip": f_hip, "front_knee": f_knee, "front_ankle": f_ankle,
        "back_hip": b_hip, "back_knee": b_knee, "back_ankle": b_ankle,
        "front_arm_rot": (bias - arc) * arm_amp - 4.0 * drag * b,
        "back_arm_rot": (bias + arc) * arm_amp - 4.0 * drag * b,
        "front_arm_flow": (wind + flow) * scale,
        "back_arm_flow": (wind - flow) * scale,
        "hip_tx": hip_tx * scale, "hip_ty": hip_ty * scale,
        "body_ty": (hip_ty + (0.75 + 0.55 * run) * math.cos(beat - 1.4) * b) * scale,
        "body_rot": (pitch - 2.2 * lean) * b,
        "tail_rot": (tail + (3.0 + 2.0 * run) * math.sin(beat - 1.5) - 5.0 * drag) * b,
        "tail_base": (4.0 * run + 6.0 * drag) * b * scale,
        "tail_wave": (13.0 + 5.0 * run) * b * scale, "tail_phase": phase - 1.35,
        "hair_base": ((6.0 + 12.0 * run) * spd + 2.1 * math.sin(beat - 1.6) + 6.0 * drag) * b * scale,
        "hair_wave": (7.0 + 3.5 * run) * b * scale, "hair_phase": phase - 0.6,
        "hem_base": ((2.0 + 4.5 * run) * spd + 3.2 * drag) * b * scale,
        "hem_wave": (4.0 + 2.0 * run) * b * scale, "hem_phase": beat - 0.9,
    }


def compute_chibi_walk_kinematics(
    phase: float,
    scale: float,
    blend: float = 1.0,
    speed_ratio: float = 1.0,
    *,
    feet: Optional[tuple[FootPose, FootPose]] = None,
    drag: float = 0.0,
    lean: float = 0.0,
    torso_width: float = 1.0,
    gait_mode: WalkGaitMode = WalkGaitMode.WALK,
    run_blend: Optional[float] = None,
) -> dict[str, float]:
    """Q 版单帧骨架：单段腿锁踝，裙下的两个髋点跟随躯干轻摆。"""
    b = _clamp(blend, 0.0, 1.0)
    spd = _clamp(speed_ratio, 0.0, 1.25)
    left, right, run = _gait_frame(phase, b, feet, False, gait_mode, run_blend)
    beat = 2.0 * phase
    bounce = 5.9 * math.cos(beat - TWO_PI * CHIBI_RUN_GAIT.duty)
    body_ty = _mix(0.8 + 3.1 * math.cos(beat - 0.43), bounce, run) * b
    body_tx = (1.15 + 0.35 * run) * math.sin(beat - 0.4) * b
    sway = (2.35 - run) * math.sin(phase - 0.35) + 0.95 * math.sin(beat - 0.6)
    body_rot = (-_mix(2.8, 9.1, run) * spd + sway - 2.4 * lean) * b

    # 绕裙下骨盆中心旋转。髋点与躯干使用同一变换，踝点不跟随转身投影缩窄。
    half = CHIBI_PELVIS_X - CHIBI_HIP_L[0]
    inset = half * (1.0 - torso_width * math.cos(math.radians(body_rot)))
    drop = -half * math.sin(math.radians(body_rot))
    l_target = _chibi_ankle_target(left, _CHIBI_FOOT_L, _CHIBI_FLAT_L, run)
    r_target = _chibi_ankle_target(right, _CHIBI_FOOT_R, _CHIBI_FLAT_R, run)
    tx, ty = body_tx * _CHIBI_UNIT, body_ty * _CHIBI_UNIT
    # 大步途中换成短腿时，先求出不必深蹲就能兼顾两个落点的横移区间。
    # 正常步态保持原有摆动；接近极限才让骨盆靠向远脚，绝不从踝端缩回。
    legs = (
        (l_target[0] - CHIBI_HIP_L[0] - inset, l_target[1] - CHIBI_HIP_L[1] - drop,
         math.dist(CHIBI_ANKLE_L, CHIBI_HIP_L) * _CHIBI_MAX_LEG_STRETCH),
        (r_target[0] - CHIBI_HIP_R[0] + inset, r_target[1] - CHIBI_HIP_R[1] + drop,
         math.dist(CHIBI_ANKLE_R, CHIBI_HIP_R) * _CHIBI_MAX_LEG_STRETCH),
    )
    low, high = -math.inf, math.inf
    for x, y, reach in legs:
        span = math.sqrt(max(0.0, reach**2 - (y - 8.0 * _CHIBI_UNIT) ** 2))
        low, high = max(low, x - span), min(high, x + span)
    tx = _clamp(tx, low, high) if low <= high else (low + high) * 0.5
    for x, y, reach in legs:
        ty = max(ty, y - math.sqrt(max(0.0, reach**2 - (x - tx) ** 2)))
    l_rot, l_len, lx, ly, lf = _solve_chibi_leg(
        l_target, _CHIBI_FOOT_L, CHIBI_HIP_L, (tx + inset, ty + drop)
    )
    r_rot, r_len, rx, ry, rf = _solve_chibi_leg(
        r_target, _CHIBI_FOOT_R, CHIBI_HIP_R, (tx - inset, ty - drop)
    )
    arc = _mix(29.0, 41.0, run) * _arm_swing(phase, run)
    arm_amp = b * (0.55 + 0.45 * min(1.0, spd))
    tail = -3.5 - 15.0 * run + (13.0 + 3.0 * run) * math.sin(phase - 0.75)
    return {
        "torso_width": torso_width, "hip_inset": inset, "hip_drop": drop,
        "leg_l_rot": l_rot, "leg_l_len": l_len, "ankle_l_x": lx, "ankle_l_y": ly, "foot_l_rot": lf,
        "leg_r_rot": r_rot, "leg_r_len": r_len, "ankle_r_x": rx, "ankle_r_y": ry, "foot_r_rot": rf,
        "arm_l_rot": (-8.0 - arc) * arm_amp - 5.0 * drag * b,
        "arm_l_inset": 26.0 * b,
        "arm_r_rot": (11.0 + 7.0 * run + arc) * arm_amp - 5.0 * drag * b,
        "body_tx": tx / _CHIBI_UNIT * scale, "body_ty": ty / _CHIBI_UNIT * scale, "body_rot": body_rot,
        "tail_rot": (tail + (3.5 + run) * math.cos(beat - 1.1) - 4.0 * drag) * b,
        "tail_base": (-3.0 * run - 4.0 * drag) * b * scale,
        "tail_wave": (8.0 + 3.0 * run) * b * scale, "tail_phase": phase - 1.2,
        "hair_base": ((4.0 + 5.0 * run) * spd + 1.9 * math.sin(beat - 1.5) + 4.0 * drag) * b * scale,
        "hair_wave": (5.5 + 2.0 * run) * b * scale, "hair_phase": phase - 0.5,
        "hem_base": ((1.4 + 1.8 * run) * spd + 2.0 * drag) * b * scale,
        "hem_wave": (2.8 + 1.1 * run) * b * scale, "hem_phase": beat - 0.8,
    }
