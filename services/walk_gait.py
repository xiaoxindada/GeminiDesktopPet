"""步行步态核心：世界锁脚规划、踝-膝-髋反解与柔性次级摆动（纯数学，无 Qt 依赖）。

约定：
- 相位以「周期」计时，相位 0 为前侧（左）脚着地；另一只脚恒差半个周期。
- 脚部偏移以「基准像素」表示（1.0x 缩放），朝行进方向为正。
- 骨架贴图统一朝左，因此贴图坐标系中的「向前」是 -x；角度沿用 QPainter 正方向（顺时针）。
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
import math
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


@dataclass(frozen=True)
class GaitProfile:
    """单种画风的步态参数（1.0x 缩放基准）。"""

    cruise_speed: float  # 巡航速度 px/s
    stride_px: float  # 一个完整步态周期（左右各一步）前进的距离
    duty: float  # 单脚支撑期占整周期的比例，>0.5 才有双脚支撑的「走」而非「跑」
    settle_cadence: float  # 收步并脚时的步频（周期/秒）
    clearance_px: float  # 摆动脚额外离地高度

    @property
    def cadence(self) -> float:
        return self.cruise_speed / self.stride_px

    @property
    def reach_px(self) -> float:
        """巡航时脚相对髋部的最大前伸 / 后蹬距离。"""
        return self.stride_px * self.duty * 0.5


STD_GAIT = GaitProfile(98.0, 92.0, 0.60, 1.35, 3.0)
CHIBI_GAIT = GaitProfile(84.0, 64.0, 0.58, 1.75, 3.6)


@dataclass(frozen=True)
class FootPose:
    """单脚在当前帧的步态状态（供运动学反解消费）。"""

    offset: float = 0.0  # 鞋底相对髋部的前向偏移（基准像素）
    cycle: float = 0.0  # 该脚自身的周期相位 [0, 1)，0 为着地
    roll: float = 0.0  # 脚跟着地 / 脚尖蹬离滚动幅度 [0, 1]
    lift: float = 0.0  # 摆动离地高度（基准像素）


def steady_foot(cycle: float, profile: GaitProfile, blend: float = 1.0) -> FootPose:
    """匀速巡航时的闭式解：支撑期偏移随身体前进线性后退，因而脚底相对地面零位移。"""
    u = cycle % 1.0
    reach = profile.reach_px
    if u < profile.duty:
        return FootPose((reach - profile.stride_px * u) * blend, u, blend, 0.0)
    span = 1.0 - profile.duty
    s = (u - profile.duty) / span
    offset = -reach + profile.stride_px * (_smoothstep(s) - span * s)
    lift = profile.clearance_px * math.sin(math.pi * s) ** 2
    return FootPose(offset * blend, u, blend, lift * blend)


# 摆动进度超过该比例后落点不再更改；收步时距目标多近即视为站定
_RETARGET_LIMIT = 0.62
_HOME_TOLERANCE_PX = 3.0
# 收步时身体停稳后的并脚步频上限（周期/秒）
_SETTLE_FAST_CADENCE = 3.0


@dataclass
class _Foot:
    phase_offset: float
    offset: float = 0.0
    cycle: float = 0.0
    swinging: bool = False
    lift_from: float = 0.0
    lift_roll: float = 0.0
    target: float = 0.0
    homed: bool = True

    def swing_progress(self, profile: GaitProfile) -> float:
        return _clamp((self.cycle - profile.duty) / (1.0 - profile.duty), 0.0, 1.0)

    def pose(self, profile: GaitProfile) -> FootPose:
        reach = profile.reach_px
        if not self.swinging:
            return FootPose(self.offset, self.cycle, _clamp(abs(self.offset) / reach, 0.0, 1.0), 0.0)
        s = self.swing_progress(profile)
        # 滚动幅度从离地瞬间平滑过渡到预计落点幅度，保证支撑 / 摆动切换时脚踝角度连续
        land_roll = _clamp(abs(self.target) / reach, 0.0, 1.0)
        roll = self.lift_roll + (land_roll - self.lift_roll) * _smoothstep(s)
        step = _clamp(abs(self.target - self.lift_from) / profile.stride_px, 0.35, 1.0)
        return FootPose(self.offset, self.cycle, roll, profile.clearance_px * step * math.sin(math.pi * s) ** 2)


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
        """最后一只脚已进入落地段，可以提前衔接后续动作。"""
        return all(
            foot.homed or (foot.swinging and foot.swing_progress(self.profile) >= _RETARGET_LIMIT)
            for foot in (self.front, self.back)
        )

    @property
    def committed_ahead(self) -> Optional[float]:
        """已落地（或即将落地、来不及改道）的前方脚相对髋部的前伸量；没有则返回 None。"""
        ahead = [
            foot.target if foot.swinging else foot.offset
            for foot in (self.front, self.back)
            if not foot.swinging or foot.swing_progress(self.profile) >= _RETARGET_LIMIT
        ]
        best = max(ahead, default=0.0)
        return best if best > _HOME_TOLERANCE_PX else None

    def plant_home(self) -> None:
        """双脚立即并拢到髋部正下方。"""
        for foot in (self.front, self.back):
            foot.offset = foot.lift_from = foot.target = foot.lift_roll = 0.0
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
        self.phase = profile.duty - first.phase_offset
        for foot in (self.front, self.back):
            foot.homed = False
            foot.cycle = (self.phase + foot.phase_offset) % 1.0
        first.swinging = True
        first.lift_from = first.offset

    def poses(self) -> tuple[FootPose, FootPose]:
        return (self.front.pose(self.profile), self.back.pose(self.profile))

    def switch_profile(self, profile: GaitProfile) -> None:
        """切换画风时保留双脚支撑/摆动状态，并将进度和落点映射到新步态。"""
        old = self.profile
        if old is profile:
            return
        # 每半周期先双脚支撑，再由一只脚摆动。直接换 duty 会跳过抬脚阈值。
        half = 0.5 if self.phase >= 0.5 else 0.0
        u = self.phase - half
        old_double, new_double = old.duty - 0.5, profile.duty - 0.5
        if u < old_double:
            self.phase = half + u * new_double / old_double
        else:
            progress = (u - old_double) / (1.0 - old.duty)
            self.phase = half + new_double + progress * (1.0 - profile.duty)
        ratio = profile.stride_px / old.stride_px
        self.profile = profile
        for foot in (self.front, self.back):
            foot.cycle = (self.phase + foot.phase_offset) % 1.0
            foot.offset *= ratio
            foot.lift_from *= ratio
            foot.target *= ratio

    def step(
        self,
        dt: float,
        travel: float,
        speed: float,
        *,
        stop_distance: Optional[float] = None,
        settle_cadence: Optional[float] = None,
    ) -> None:
        """推进一帧。travel 为本帧前进位移；stop_distance 非空表示正在收步，值为剩余刹车距离。"""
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
        # 落点前伸量 = 半个支撑期内身体将走过的距离，稳态下与 steady_foot 完全一致
        ahead = speed * profile.duty / (2.0 * rate)
        for foot in (self.front, self.back):
            self._step_foot(foot, dt, travel, speed, rate, ahead, stop_distance)

    def _step_foot(
        self,
        foot: _Foot,
        dt: float,
        travel: float,
        speed: float,
        rate: float,
        ahead: float,
        stop_distance: Optional[float],
    ) -> None:
        duty = self.profile.duty
        prev_cycle = foot.cycle
        foot.cycle = (self.phase + foot.phase_offset) % 1.0
        # 身体前移后，所有固定在世界坐标中的参考点都相对髋部后退
        foot.lift_from -= travel
        foot.target -= travel
        if not foot.swinging:
            foot.offset -= travel
            # 收步中切换形象或缩放后，旧画风下的并脚判定可能已不再有效。
            foot.homed = stop_distance is not None and abs(foot.offset - stop_distance) < _HOME_TOLERANCE_PX
            if prev_cycle < duty <= foot.cycle and not foot.homed:
                foot.swinging = True
                foot.lift_from = foot.offset
                foot.lift_roll = _clamp(abs(foot.offset) / self.profile.reach_px, 0.0, 1.0)
                foot.target = ahead + speed * (1.0 - foot.cycle) / rate if stop_distance is None else stop_distance
            else:
                return

        s = (foot.cycle - duty) / (1.0 - duty) if foot.cycle >= duty else 1.0
        if stop_distance is None:
            goal = ahead + speed * max(0.0, 1.0 - foot.cycle) / rate if s < 1.0 else ahead
        else:
            goal = stop_distance
        if s < _RETARGET_LIMIT:
            # 半途改变落点（例如中途收步）时柔和修正，避免摆动脚瞬移
            foot.target += (goal - foot.target) * (1.0 - math.exp(-24.0 * dt))
        if s >= 1.0:
            foot.offset = foot.target
            foot.swinging = False
            foot.homed = stop_distance is not None and abs(foot.target - stop_distance) < _HOME_TOLERANCE_PX
            return
        foot.offset = foot.lift_from + (foot.target - foot.lift_from) * _smoothstep(s)


# ==================== 骨架几何与反解 ====================

# 脚掌俯仰（度，正为脚尖上翘）：脚跟着地 → 踩平 → 脚跟抬起 → 脚尖蹬离 → 摆动中回勾
_STD_FOOT_PITCH = _PeriodicCurve(
    ((0.0, 12.0), (0.10, 0.0), (0.38, 0.0), (0.60, -17.0), (0.69, -27.0), (0.88, 4.0), (0.96, 12.0))
)
_CHIBI_FOOT_PITCH = _PeriodicCurve(
    ((0.0, 15.0), (0.10, 0.0), (0.34, 0.0), (0.58, -24.0), (0.67, -30.0), (0.86, 7.0), (0.95, 15.0))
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
    lowest = max(
        _rotate(px - shape.ankle[0], py - shape.ankle[1], rot)[1] for px, py in shape.sole
    )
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
_STD_FOOT = _FootShape(
    ankle=STD_ANKLE,
    toe=(45.0, 975.0),
    heel=(145.0, 967.0),
    sole=((30.0, 968.0), (45.0, 975.0), (95.0, 975.5), (122.0, 969.0), (145.0, 967.0)),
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
    sole=((101.0, 605.0), (106.0, 611.0), (148.0, 625.0), (160.0, 628.0), (183.0, 633.0)),
    ground_y=636.0,
    art_pitch=16.5,
)
_CHIBI_FOOT_R = _FootShape(
    ankle=CHIBI_ANKLE_R,
    toe=(326.0, 638.0),
    heel=(380.0, 600.0),
    sole=((316.0, 630.0), (326.0, 638.0), (345.0, 634.0), (366.0, 612.0), (380.0, 600.0)),
    ground_y=638.0,
    art_pitch=-35.5,
)
# 站定时脚踝的横坐标：略微收向身体中线，贴合 3/4 视角
_CHIBI_FLAT_L = 197.0
_CHIBI_FLAT_R = 281.0
CHIBI_STANCE_X = (_CHIBI_FLAT_L + _CHIBI_FLAT_R) * 0.5
_CHIBI_MAX_LEG_STRETCH = 1.30


def _std_ankle_target(foot: FootPose) -> tuple[float, float, float]:
    pitch = _STD_FOOT_PITCH(foot.cycle) * foot.roll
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


def _solve_chibi_leg(
    foot: FootPose, shape: _FootShape, hip: Point, hip_shift: Point, flat_x: float
) -> tuple[float, float, float, float, float]:
    """Q 版单段腿：旋转加轻微伸缩对准脚踝，返回 (腿转角, 腿伸缩, 踝 x, 踝 y, 鞋转角)。"""
    pitch = _CHIBI_FOOT_PITCH(foot.cycle) * foot.roll
    ax, ay, foot_rot = _solve_ankle(
        shape, flat_x - foot.offset * _CHIBI_UNIT, pitch, foot.lift * _CHIBI_UNIT
    )
    dx, dy = ax - hip[0] - hip_shift[0], ay - hip[1] - hip_shift[1]
    rx, ry = shape.ankle[0] - hip[0], shape.ankle[1] - hip[1]
    # 快速连切画风和缩放时，旧落点可能超出新腿的可达范围。只收回横向距离，
    # 同步修正踝点与鞋层，保持鞋底高度和接缝。
    rest_length = math.hypot(rx, ry)
    reach = rest_length * _CHIBI_MAX_LEG_STRETCH
    if dx * dx + dy * dy > reach * reach:
        dx = math.copysign(math.sqrt(max(0.0, reach * reach - dy * dy)), dx)
        ax = hip[0] + hip_shift[0] + dx
    rot = math.degrees(math.atan2(-dx, dy) - math.atan2(-rx, ry))
    return (rot, math.hypot(dx, dy) / rest_length, ax, ay, foot_rot)


def wave_offset(t: float, base: float, amp: float, phase: float, lag: float = 1.5) -> float:
    """柔性图层在归一化长度 t 处的偏移：根部固定，越靠末端越大且越滞后，形成顺势传递的波。"""
    if t <= 0.0:
        return 0.0
    return (t**1.6) * (base + amp * math.sin(phase - lag * t))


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
) -> dict[str, float]:
    """标准立绘单帧骨架。phase 为弧度；feet 缺省时用匀速闭式解；drag/lean 为惯性弹簧输出。"""
    b = _clamp(blend, 0.0, 1.0)
    spd = _clamp(speed_ratio, 0.0, 1.25)
    if feet is None:
        cyc = phase / TWO_PI
        feet = (steady_foot(cyc, STD_GAIT, b), steady_foot(cyc + 0.5, STD_GAIT, b))
    # 倒立摆质心：双脚支撑时最低、单脚过中点时最高；整体略沉以留出膝盖缓冲
    hip_ty = (1.75 + 1.20 * math.cos(2.0 * phase - 0.30)) * b
    hip_tx = 0.8 * math.sin(2.0 * phase - 0.4) * b
    front, back = _std_ankle_target(feet[0]), _std_ankle_target(feet[1])
    hip_x = STD_HIP[0] + hip_tx * _STD_UNIT
    # 大步刹车时踝点可能超出腿长。先压低骨盆再反解，避免截断腿长让支撑脚离地滑动。
    for ax, ay, _ in (front, back):
        vertical = math.sqrt(max(0.0, _STD_MAX_REACH**2 - (ax - hip_x) ** 2))
        hip_ty = max(hip_ty, (ay - vertical - STD_HIP[1]) / _STD_UNIT)
    hip = (hip_x, STD_HIP[1] + hip_ty * _STD_UNIT)
    f_hip, f_knee, f_ankle = _solve_std_leg(front, hip)
    b_hip, b_knee, b_ankle = _solve_std_leg(back, hip)
    # 对侧摆臂：前摆幅度大于后摆，袖口相对手臂再滞后一拍
    swing = math.cos(phase - 0.32)
    arm_amp = b * (0.55 + 0.45 * min(1.0, spd))
    return {
        "torso_width": torso_width,
        "front_hip": f_hip, "front_knee": f_knee, "front_ankle": f_ankle,
        "back_hip": b_hip, "back_knee": b_knee, "back_ankle": b_ankle,
        "front_arm_rot": (2.0 - 17.0 * swing) * arm_amp - 6.0 * drag,
        "back_arm_rot": (3.0 + 18.0 * swing) * arm_amp - 6.0 * drag,
        "front_arm_flow": (-3.2 * math.sin(phase - 0.75) * arm_amp + 2.2 * drag) * scale,
        "back_arm_flow": (3.2 * math.sin(phase - 0.75) * arm_amp + 2.2 * drag) * scale,
        "hip_tx": hip_tx * scale, "hip_ty": hip_ty * scale,
        "body_ty": (hip_ty + 0.5 * math.cos(2.0 * phase - 1.35) * b) * scale,
        "body_rot": (-1.7 * spd + 0.75 * math.sin(2.0 * phase - 0.7)) * b - 2.6 * lean,
        "tail_rot": (-2.0 + 7.5 * math.sin(phase - 0.85) + 1.6 * math.sin(2.0 * phase - 1.3)) * b - 5.0 * drag,
        "tail_base": 5.0 * drag * scale, "tail_wave": 9.0 * b * scale, "tail_phase": phase - 1.35,
        "hair_base": (2.6 * spd * b + 1.1 * math.sin(2.0 * phase - 1.6) * b + 7.0 * drag) * scale,
        "hair_wave": 4.2 * b * scale, "hair_phase": phase - 0.6,
        "hem_base": (1.0 * spd * b + 3.4 * drag) * scale,
        "hem_wave": 2.4 * b * scale, "hem_phase": 2.0 * phase - 0.9,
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
) -> dict[str, float]:
    """Q 版单帧骨架：踝点反解双腿，躯干随支撑脚左右轻摆，呈现软萌的小碎步。"""
    b = _clamp(blend, 0.0, 1.0)
    spd = _clamp(speed_ratio, 0.0, 1.25)
    if feet is None:
        cyc = phase / TWO_PI
        feet = (steady_foot(cyc, CHIBI_GAIT, b), steady_foot(cyc + 0.5, CHIBI_GAIT, b))
    body_ty = (1.1 + 1.9 * math.cos(2.0 * phase - 0.55)) * b
    body_tx = 0.7 * math.sin(2.0 * phase - 0.4) * b
    # 转身时左右髋点随躯干内收，踝点仍由原来的世界落点决定。
    inset = (CHIBI_PELVIS_X - CHIBI_HIP_L[0]) * (1.0 - torso_width)
    tx, ty = body_tx * _CHIBI_UNIT, body_ty * _CHIBI_UNIT
    l_rot, l_len, lx, ly, lf = _solve_chibi_leg(
        feet[0], _CHIBI_FOOT_L, CHIBI_HIP_L, (tx + inset, ty), _CHIBI_FLAT_L
    )
    r_rot, r_len, rx, ry, rf = _solve_chibi_leg(
        feet[1], _CHIBI_FOOT_R, CHIBI_HIP_R, (tx - inset, ty), _CHIBI_FLAT_R
    )
    swing = math.cos(phase - 0.30)
    arm_amp = b * (0.55 + 0.45 * min(1.0, spd))
    return {
        "torso_width": torso_width, "hip_inset": inset,
        "leg_l_rot": l_rot, "leg_l_len": l_len, "ankle_l_x": lx, "ankle_l_y": ly, "foot_l_rot": lf,
        "leg_r_rot": r_rot, "leg_r_len": r_len, "ankle_r_x": rx, "ankle_r_y": ry, "foot_r_rot": rf,
        "arm_l_rot": (-3.0 - 20.0 * swing) * arm_amp - 8.0 * drag,
        "arm_r_rot": (3.0 + 20.0 * swing) * arm_amp - 8.0 * drag,
        "body_tx": body_tx * scale, "body_ty": body_ty * scale,
        "body_rot": (-1.6 * spd + 1.7 * math.sin(phase - 0.35) + 0.6 * math.sin(2.0 * phase - 0.6)) * b - 3.0 * lean,
        "tail_rot": (2.0 + 9.0 * math.sin(phase - 0.75) + 2.2 * math.cos(2.0 * phase - 1.1)) * b + 5.0 * drag,
        "tail_base": -4.0 * drag * scale, "tail_wave": 5.0 * b * scale, "tail_phase": phase - 1.2,
        "hair_base": (2.0 * spd * b + 1.0 * math.sin(2.0 * phase - 1.5) * b + 6.0 * drag) * scale,
        "hair_wave": 3.2 * b * scale, "hair_phase": phase - 0.5,
        "hem_base": (0.6 * spd * b + 2.6 * drag) * scale,
        "hem_wave": 1.7 * b * scale, "hem_phase": 2.0 * phase - 0.8,
    }
