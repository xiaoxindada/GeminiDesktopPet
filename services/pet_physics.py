"""桌宠纯物理与平滑运动曲线引擎（无 Qt 窗口依赖，便于独立测试）。

参考 dsh-pet 的过阻尼弹簧、Q 弹挤压曲线与子步抛掷积分，以及 bailong 的
三次缓动贴边过渡，为渲染与窗口移动提供统一、帧率无关的运动学数值。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from enum import Enum
import math
import random
from typing import Optional

from models.pet_settings import DockSide
from models.pet_state import PetState
from services.walk_gait import (
    CHIBI_GAIT as CHIBI_GAIT,
    STD_GAIT as STD_GAIT,
    FootPlanner,
    WalkGaitMode,
    compute_chibi_walk_kinematics,
    compute_std_walk_kinematics,
    gait_profile,
)


# 过阻尼弹簧参数：ζ = c / (2 * sqrt(k)) ≈ 1.06，无过冲回弹
DRAG_SPRING_K = 220.0
DRAG_SPRING_C = 31.5

# 拖拽轨迹速度与甩动幅度估算参数（渐进式档位：轻推柔和收敛，大摆臂大力甩出才有强弹性）
TRAIL_KEEP_SEC = 0.28
RELEASE_WINDOW_SEC = 0.12
RELEASE_STALE_SEC = 0.115
MIN_SPAN_SEC = 0.018
SEG_MIN_DT_SEC = 0.008
THROW_DEAD_ZONE_SPEED = 450.0
THROW_TERMINAL_MIN_SPEED = 280.0
THROW_MIN_AMPLITUDE_PX = 32.0
THROW_AMPLITUDE_REF_PX = 240.0
THROW_LINEAR_KNEE_SPEED = 880.0
MAX_THROW_SPEED = 1950.0
PEAK_SPEED_WEIGHT = 0.28

# 重力、力度联动弹性与地面惯性滑行参数（克制柔和的弹跳上限，避免小幅发力过弹）
DEFAULT_GRAVITY = 1560.0
AIR_DRAG = 0.16
WALL_RESTITUTION = 0.46
FLOOR_RESTITUTION = 0.38
FLOOR_BOUNCE_MIN_VY = 380.0
GENTLE_DROP_BOUNCE_MIN_VY = 1280.0
FLOOR_BOUNCE_TANGENT_KEEP = 0.78
GROUND_FRICTION = 5.4
REST_TANGENT_SPEED = 20.0
SUBSTEP_MAX_PX = 14.0
SUBSTEP_LIMIT = 18

# Q 弹挤压参数（按冲击力度渐进放大，轻落柔和、重砸有弹性）
SQUASH_DURATION_SEC = 0.36
POKE_SQUASH_DURATION_SEC = 0.32
SQUASH_SOFT_SPEED = 300.0
SQUASH_HARD_SPEED = 1750.0
SQUASH_MIN_DEPTH = 0.06
SQUASH_MAX_DEPTH = 0.21
SQUASH_SPRING_OMEGA = 17.5
SQUASH_SPRING_ZETA = 0.46
# 欠阻尼弹簧单位初速的峰值偏移系数 exp(-ζ / sqrt(1 - ζ²) * arccos(ζ))，用于把深度精准映射为初速冲量
_SQUASH_PEAK_FACTOR = math.exp(
    -SQUASH_SPRING_ZETA / math.sqrt(1.0 - SQUASH_SPRING_ZETA * SQUASH_SPRING_ZETA) * math.acos(SQUASH_SPRING_ZETA)
)

# 贴边缓动时长
DOCK_SLIDE_DURATION_SEC = 0.34


def clamp(value: float, low: float, high: float) -> float:
    return low if value < low else high if value > high else value


def damp_exp(current: float, target: float, speed: float, dt: float) -> float:
    """帧率无关的指数阻尼逼近，用于在状态切换时平滑过渡变换参数。"""
    if dt <= 0.0 or speed <= 0.0:
        return current
    factor = 1.0 - math.exp(-speed * dt)
    return current + (target - current) * factor


def ease_out_cubic(progress: float) -> float:
    u = clamp(progress, 0.0, 1.0)
    return 1.0 - (1.0 - u) ** 3


def smoothstep(progress: float) -> float:
    u = clamp(progress, 0.0, 1.0)
    return u * u * (3.0 - 2.0 * u)


def soft_clamp_speed(speed: float, max_speed: float = MAX_THROW_SPEED) -> float:
    """线性跟手区 + C1 渐近软限速：轻中力度忠实还原手速，大力甩动单调放大并平滑收敛至上限。"""
    if speed <= 0.0 or max_speed <= 0.0:
        return 0.0
    knee = min(THROW_LINEAR_KNEE_SPEED, max_speed * 0.45)
    if speed <= knee:
        return speed
    span = max_speed - knee
    return knee + span * (1.0 - math.exp(-(speed - knee) / span))


def throw_intensity_from_velocity(
    vx: float,
    vy: float,
    amplitude_px: float = 0.0,
) -> float:
    """根据初速度与甩动行程幅度映射归一化力度（0.0~1.0），用于联动弹性、形变与音效。"""
    spd = math.hypot(vx, vy)
    if spd <= 1.0:
        return 0.0
    spd_norm = clamp(spd / MAX_THROW_SPEED, 0.0, 1.0)
    if amplitude_px > 0.0:
        amp_norm = clamp(
            (amplitude_px - THROW_MIN_AMPLITUDE_PX) / (THROW_AMPLITUDE_REF_PX * 1.85),
            0.0,
            1.0,
        )
        return clamp(spd_norm * 0.72 + amp_norm * 0.28, 0.0, 1.0)
    return spd_norm


def landing_squash_depth(impact_vy: float) -> float:
    """将竖直落地冲击速度（px/s）映射为下压深度（0.07~0.25）。"""
    t = clamp(
        (abs(impact_vy) - SQUASH_SOFT_SPEED) / (SQUASH_HARD_SPEED - SQUASH_SOFT_SPEED),
        0.0,
        1.0,
    )
    return SQUASH_MIN_DEPTH + t * (SQUASH_MAX_DEPTH - SQUASH_MIN_DEPTH)


def squash_scale_xy(progress: float, depth: float = 0.20) -> tuple[float, float]:
    """全程 C1 连续的三段余弦 Q 弹挤压曲线（锚定脚底）：吸能下压 → 柔弹过冲 → 稳态归位。

    在谷底（compress_split）与过冲峰值（overshoot_peak）处一阶导数均为 0，
    彻底消除旧版 ease-in 接 easeOutBack 在回弹拐点处的速度断层与跳帧感。
    """
    u = clamp(progress, 0.0, 1.0)
    d = clamp(depth, 0.0, 0.42)
    if d <= 1e-4 or u <= 0.0 or u >= 1.0:
        return (1.0, 1.0)

    compress_split = 0.38
    overshoot_peak = 0.74
    overshoot_amp = d * 0.24

    if u < compress_split:
        p = u / compress_split
        # 触地瞬间初速最大、向谷底平滑减速至 0，自然吸收冲击动量
        sy = 1.0 - d * math.sin(p * (math.pi * 0.5))
    elif u < overshoot_peak:
        p = (u - compress_split) / (overshoot_peak - compress_split)
        ease = 0.5 - 0.5 * math.cos(math.pi * p)
        sy = (1.0 - d) + (d + overshoot_amp) * ease
    else:
        p = (u - overshoot_peak) / (1.0 - overshoot_peak)
        ease = 0.5 - 0.5 * math.cos(math.pi * p)
        sy = (1.0 + overshoot_amp) - overshoot_amp * ease

    # 近似面积守恒：纵向压扁时横向舒展，纵向过冲拉长时横向略收窄
    sx = clamp(1.0 + (1.0 - sy) * 0.72, 0.82, 1.28)
    return (sx, sy)


class SquashSpring:
    """二阶欠阻尼果冻缩放弹簧：连续吸收落地、弹跳、撞墙与戳击冲量，杜绝二次触地硬重置闪跳。"""

    def __init__(
        self,
        omega: float = SQUASH_SPRING_OMEGA,
        zeta: float = SQUASH_SPRING_ZETA,
    ) -> None:
        self.omega = float(omega)
        self.zeta = float(zeta)
        self.offset = 0.0  # sy - 1.0（负值为纵向压扁，正值为纵向拉长）
        self.vel = 0.0

    @property
    def is_active(self) -> bool:
        return abs(self.offset) > 0.0008 or abs(self.vel) > 0.008

    def reset(self) -> None:
        self.offset = 0.0
        self.vel = 0.0

    def trigger_squash(self, depth: float) -> None:
        """注入向下压扁速度冲量；若当前仍在形变中，在现有状态上平滑叠加而不硬重置。"""
        d = clamp(depth, 0.0, 0.30)
        if d <= 1e-4:
            return
        target_vel = -(d * self.omega) / _SQUASH_PEAK_FACTOR
        # 已有同向压缩速度时温和增强，避免二次触地叠出过大变形
        if self.vel < 0.0:
            self.vel = max(target_vel * 1.15, self.vel + target_vel * 0.65)
        else:
            self.vel = target_vel

    def trigger_stretch(self, amount: float) -> None:
        """注入轻微纵向拉伸/横向收窄冲量（用于撞侧墙或起飞瞬间，配合运动方向不打架）。"""
        a = clamp(amount, 0.0, 0.19)
        if a <= 1e-4:
            return
        target_vel = (a * self.omega) / _SQUASH_PEAK_FACTOR
        if self.vel > 0.0:
            self.vel = min(target_vel * 1.15, self.vel + target_vel * 0.6)
        else:
            self.vel = target_vel

    def trigger_bounce_rebound(self, impact_depth: float) -> None:
        """触地弹跳瞬间先瞬时吸能压扁，再沿上升方向回弹拉伸，契合真实弹性起跳节奏。"""
        d = clamp(impact_depth, 0.0, 0.28)
        if d <= 1e-4:
            return
        # 触地瞬间顺势压扁，随后注入向上回弹速度，使离地前几帧自然舒展拉长
        contact_dip = min(0.11, d * 0.52)
        self.offset = clamp(min(self.offset, -contact_dip), -0.28, 0.17)
        stretch_target = clamp(d * 0.58, 0.035, 0.16)
        self.vel = ((stretch_target + abs(self.offset) * 0.72) * self.omega) / _SQUASH_PEAK_FACTOR

    def step(self, dt: float) -> tuple[float, float]:
        """采用固定子步半隐式欧拉推进弹簧，返回面积近似守恒的 (scale_x, scale_y)。"""
        step_dt = min(max(dt, 0.0), 0.05)
        if step_dt > 0.0 and self.is_active:
            substeps = max(1, min(8, int(math.ceil(step_dt * 240.0))))
            sub_dt = step_dt / float(substeps)
            w2 = self.omega * self.omega
            damp = 2.0 * self.zeta * self.omega
            for _ in range(substeps):
                accel = -w2 * self.offset - damp * self.vel
                self.vel += accel * sub_dt
                self.offset += self.vel * sub_dt
                if self.offset < -0.30:
                    self.offset = -0.30
                    if self.vel < 0.0:
                        self.vel *= -0.25
                elif self.offset > 0.19:
                    self.offset = 0.19
                    if self.vel > 0.0:
                        self.vel *= -0.25
            if not self.is_active:
                self.offset = 0.0
                self.vel = 0.0

        sy = clamp(1.0 + self.offset, 0.70, 1.19)
        sx = clamp(1.0 + (1.0 - sy) * 0.74, 0.82, 1.28)
        return (sx, sy)


def spring_step_1d(
    vel: float,
    pos: float,
    target: float,
    dt: float,
    k: float = DRAG_SPRING_K,
    c: float = DRAG_SPRING_C,
) -> tuple[float, float]:
    """单轴过阻尼弹簧步进，返回更新后的 (pos, vel)。"""
    step_dt = min(max(dt, 0.0), 1.0 / 30.0)
    if step_dt <= 0.0:
        return (pos, vel)
    accel = (target - pos) * k - vel * c
    next_vel = vel + accel * step_dt
    next_pos = pos + next_vel * step_dt
    if abs(target - next_pos) < 0.35 and abs(next_vel) < 6.0:
        return (target, 0.0)
    return (next_pos, next_vel)


@dataclass(frozen=True)
class ThrowImpulse:
    """松手甩动估算结果：包含初速度、同向甩动行程幅度与归一化力度（0~1）。"""

    vx: float = 0.0
    vy: float = 0.0
    amplitude_px: float = 0.0
    raw_speed: float = 0.0
    intensity: float = 0.0

    @property
    def speed(self) -> float:
        return math.hypot(self.vx, self.vy)

    @property
    def is_throw(self) -> bool:
        return self.speed > 1.0


class DragTrailEstimator:
    """记录拖拽末段指针轨迹并综合末段速度与甩动行程幅度估算抛掷冲量，过滤高回报率鼠标微抖与慢放误触。"""

    def __init__(self) -> None:
        self._samples: deque[tuple[float, float, float]] = deque()

    def clear(self) -> None:
        self._samples.clear()

    def add_sample(self, x: float, y: float, now_mono: float) -> None:
        self._samples.append((x, y, now_mono))
        cutoff = now_mono - TRAIL_KEEP_SEC
        while len(self._samples) > 2 and self._samples[0][2] < cutoff:
            self._samples.popleft()

    def estimate_release_impulse(self, now_mono: float) -> ThrowImpulse:
        if len(self._samples) < 2:
            return ThrowImpulse()

        last_x, last_y, last_t = self._samples[-1]
        # 松手前短暂停顿视为温柔放下，不带残余甩出速度
        if (now_mono - last_t) > RELEASE_STALE_SEC:
            return ThrowImpulse()

        window_start = last_t - RELEASE_WINDOW_SEC
        window = [s for s in self._samples if s[2] >= window_start]
        if len(window) < 2:
            window = list(self._samples)[-2:]

        first_x, first_y, first_t = window[0]
        span = last_t - first_t
        if span < MIN_SPAN_SEC:
            return ThrowImpulse()

        avg_vx = (last_x - first_x) / span
        avg_vy = (last_y - first_y) / span
        avg_speed = math.hypot(avg_vx, avg_vy)

        # 按最小步长合并高回报率采样，计算指数近时加权速度（准确贴合甩手末段方向）与峰值速度
        w_vx_sum = 0.0
        w_vy_sum = 0.0
        w_total = 0.0
        peak_speed = avg_speed
        anchor_x, anchor_y, anchor_t = window[0]
        for sx, sy, st in window[1:]:
            seg_dt = st - anchor_t
            if seg_dt < SEG_MIN_DT_SEC:
                continue
            seg_vx = (sx - anchor_x) / seg_dt
            seg_vy = (sy - anchor_y) / seg_dt
            seg_spd = math.hypot(seg_vx, seg_vy)
            if seg_spd > peak_speed:
                peak_speed = seg_spd
            age = max(0.0, last_t - (anchor_t + st) * 0.5)
            weight = math.exp(-age / 0.055) * seg_dt
            w_vx_sum += seg_vx * weight
            w_vy_sum += seg_vy * weight
            w_total += weight
            anchor_x, anchor_y, anchor_t = sx, sy, st

        if w_total > 1e-6:
            dir_vx = w_vx_sum / w_total
            dir_vy = w_vy_sum / w_total
            weighted_speed = math.hypot(dir_vx, dir_vy)
        else:
            dir_vx, dir_vy = avg_vx, avg_vy
            weighted_speed = avg_speed

        if weighted_speed <= 1e-3:
            return ThrowImpulse()

        # 校验末段收手速度：拖动很快但松手前明显刹停时视为“平稳放下”，避免误甩出
        tail_cutoff = last_t - 0.044
        tail_anchor = window[0]
        for s in reversed(window[:-1]):
            tail_anchor = s
            if s[2] <= tail_cutoff:
                break
        tail_dt = last_t - tail_anchor[2]
        if tail_dt >= SEG_MIN_DT_SEC:
            terminal_speed = math.hypot(last_x - tail_anchor[0], last_y - tail_anchor[1]) / tail_dt
            if terminal_speed < THROW_TERMINAL_MIN_SPEED:
                return ThrowImpulse()

        ux = dir_vx / weighted_speed
        uy = dir_vy / weighted_speed

        # 沿松手方向逆向累计连续同向甩动行程幅度（遇到反向蓄力或长停顿即截止）
        samples = list(self._samples)
        amplitude_px = 0.0
        for idx in range(len(samples) - 1, 0, -1):
            x1, y1, t1 = samples[idx]
            x0, y0, t0 = samples[idx - 1]
            if (t1 - t0) > 0.075:
                break
            proj = (x1 - x0) * ux + (y1 - y0) * uy
            if proj < -4.0:
                break
            if proj > 0.0:
                amplitude_px += proj

        if amplitude_px < THROW_MIN_AMPLITUDE_PX:
            return ThrowImpulse()

        # 限制单段尖峰权重防传感器毛刺，再按甩动幅度动态放大（短抖轻弹、大摆臂强力甩飞）
        capped_peak = min(peak_speed, max(weighted_speed * 1.9, avg_speed * 1.9))
        base_speed = weighted_speed * (1.0 - PEAK_SPEED_WEIGHT) + capped_peak * PEAK_SPEED_WEIGHT
        if base_speed < THROW_DEAD_ZONE_SPEED:
            return ThrowImpulse()

        # 渐进式起势与幅度缩放：小幅轻甩压低输出不炸飞，大幅大力甩动才释放完整速度
        dead_ramp = 0.24 + 0.76 * smoothstep((base_speed - THROW_DEAD_ZONE_SPEED) / 480.0)
        amp_norm = clamp(
            (amplitude_px - THROW_MIN_AMPLITUDE_PX) / (THROW_AMPLITUDE_REF_PX * 1.85),
            0.0,
            1.0,
        )
        amp_gain = 0.50 + 0.50 * (amp_norm ** 1.2)
        effective_raw = base_speed * dead_ramp * amp_gain
        clamped_speed = soft_clamp_speed(effective_raw, MAX_THROW_SPEED)
        vx = ux * clamped_speed
        vy = uy * clamped_speed
        intensity = throw_intensity_from_velocity(vx, vy, amplitude_px)
        return ThrowImpulse(
            vx=vx,
            vy=vy,
            amplitude_px=amplitude_px,
            raw_speed=effective_raw,
            intensity=intensity,
        )

    def estimate_release_velocity(self, now_mono: float) -> tuple[float, float]:
        imp = self.estimate_release_impulse(now_mono)
        return (imp.vx, imp.vy)


@dataclass
class ThrowBodyState:
    x: float
    y: float
    vx: float
    vy: float


@dataclass(frozen=True)
class ThrowStepResult:
    x: float
    y: float
    vx: float
    vy: float
    landed_impact_vy: float
    bounced_wall: bool
    at_rest: bool
    bounced_floor: bool = False
    bounced_wall_side: int = 0  # -1=左壁, 1=右壁, 2=顶边, 0=未碰壁
    wall_impact_speed: float = 0.0
    is_sliding_on_floor: bool = False


def step_throw_physics(
    state: ThrowBodyState,
    dt: float,
    *,
    min_x: float,
    max_x: float,
    min_y: float,
    floor_y: float,
    gravity: float = DEFAULT_GRAVITY,
    wall_restitution: float = WALL_RESTITUTION,
    floor_restitution: float = FLOOR_RESTITUTION,
    ground_friction: float = GROUND_FRICTION,
    bounce_energy: float = 1.0,
    air_drag: float = AIR_DRAG,
) -> ThrowStepResult:
    """带子步积分的 2D 重力抛掷、力度联动多段弹性反弹与地面惯性滑行步进。"""
    step_dt = min(max(dt, 0.001), 0.05)
    est_disp = max(abs(state.vx) * step_dt, abs(state.vy) * step_dt + 0.5 * gravity * step_dt * step_dt)
    substeps = max(1, min(SUBSTEP_LIMIT, int(math.ceil(est_disp / SUBSTEP_MAX_PX))))
    sub_dt = step_dt / float(substeps)
    energy = clamp(float(bounce_energy), 0.0, 1.20)
    min_bounce_vy = FLOOR_BOUNCE_MIN_VY if energy >= 0.42 else GENTLE_DROP_BOUNCE_MIN_VY

    x = state.x
    y = state.y
    vx = state.vx
    vy = state.vy
    landed_impact_vy = 0.0
    bounced_wall = False
    bounced_floor = False
    bounced_wall_side = 0
    wall_impact_speed = 0.0
    # 撞壁/触地弹跳发生在本帧中段子步时，保留当帧贴边/触地接触态（反弹速度已生效、下一帧离壁起跳），
    # 防止高速下同帧反弹过远造成“未碰边就隔空回弹”的视觉失真。
    hold_contact_x = False
    hold_contact_y = False

    for _ in range(substeps):
        was_grounded = y >= floor_y - 0.5 and abs(vy) < 1.0
        if not was_grounded and not hold_contact_y:
            vy += gravity * sub_dt
            if air_drag > 0.0:
                drag_decay = math.exp(-air_drag * sub_dt)
                if not hold_contact_x:
                    vx *= drag_decay
                vy *= drag_decay

        if not hold_contact_x:
            x += vx * sub_dt
        if not hold_contact_y:
            y += vy * sub_dt

        # 左右边界反弹：弹性随撞壁速度与甩动力度克制联动，避免小幅发力弹成弹珠
        if not hold_contact_x and x < min_x:
            x = min_x
            if vx < 0.0:
                imp = abs(vx)
                eff_wall_e = clamp(
                    wall_restitution
                    * (0.78 + 0.24 * min(1.0, imp / 1350.0))
                    * clamp(energy, 0.55, 1.12),
                    0.0,
                    0.56,
                )
                vx = -vx * eff_wall_e
                bounced_wall = True
                bounced_wall_side = -1
                wall_impact_speed = max(wall_impact_speed, imp)
                hold_contact_x = True
        elif not hold_contact_x and x > max_x:
            x = max_x
            if vx > 0.0:
                imp = abs(vx)
                eff_wall_e = clamp(
                    wall_restitution
                    * (0.78 + 0.24 * min(1.0, imp / 1350.0))
                    * clamp(energy, 0.55, 1.12),
                    0.0,
                    0.56,
                )
                vx = -vx * eff_wall_e
                bounced_wall = True
                bounced_wall_side = 1
                wall_impact_speed = max(wall_impact_speed, imp)
                hold_contact_x = True

        # 顶边碰撞
        if not hold_contact_y and y < min_y:
            y = min_y
            if vy < 0.0:
                imp = abs(vy)
                eff_ceil_e = clamp(
                    wall_restitution
                    * (0.74 + 0.22 * min(1.0, imp / 1350.0))
                    * clamp(energy, 0.55, 1.08),
                    0.0,
                    0.52,
                )
                vy = -vy * eff_ceil_e
                bounced_wall = True
                wall_impact_speed = max(wall_impact_speed, imp)
                hold_contact_y = True
                if bounced_wall_side == 0:
                    bounced_wall_side = 2

        # 地面碰撞：按冲击速度与甩动力度渐进衰减弹跳，收尾转入短促惯性滑行
        if not hold_contact_y and y >= floor_y:
            y = floor_y
            if vy > 0.0:
                if not was_grounded:
                    landed_impact_vy = max(landed_impact_vy, vy)
                if vy >= min_bounce_vy and energy > 0.05:
                    eff_floor_e = clamp(
                        floor_restitution
                        * (0.72 + 0.34 * min(1.0, vy / 1350.0))
                        * energy,
                        0.0,
                        0.50,
                    )
                    rebound_vy = vy * eff_floor_e
                    if rebound_vy >= 135.0:
                        vy = -rebound_vy
                        vx *= FLOOR_BOUNCE_TANGENT_KEEP
                        bounced_floor = True
                        hold_contact_y = True
                    else:
                        vy = 0.0
                else:
                    vy = 0.0
            # 触地切向摩擦指数衰减（仅在贴地滑行时生效，保留弹跳间水平惯性）
            if not hold_contact_x and abs(vy) < 1.0 and abs(vx) > 0.0:
                vx *= math.exp(-ground_friction * sub_dt)
                if abs(vx) < REST_TANGENT_SPEED:
                    vx = 0.0

    at_rest = y >= floor_y - 0.5 and abs(vy) < 1.0 and abs(vx) < REST_TANGENT_SPEED
    if at_rest:
        y = floor_y
        vx = 0.0
        vy = 0.0
    is_sliding_on_floor = (not at_rest) and y >= floor_y - 0.5 and abs(vy) < 1.0 and abs(vx) >= REST_TANGENT_SPEED

    return ThrowStepResult(
        x=x,
        y=y,
        vx=vx,
        vy=vy,
        landed_impact_vy=landed_impact_vy,
        bounced_wall=bounced_wall,
        at_rest=at_rest,
        bounced_floor=bounced_floor,
        bounced_wall_side=bounced_wall_side,
        wall_impact_speed=wall_impact_speed,
        is_sliding_on_floor=is_sliding_on_floor,
    )


@dataclass
class TransformSnapshot:
    """渲染层使用的单帧完整 2D 变换快照（将水平朝向与缩放幅度分离）。"""

    facing_sign: float = 1.0
    scale_x: float = 1.0
    scale_y: float = 1.0
    angle: float = 0.0
    trans_x: float = 0.0
    trans_y: float = 0.0


class TransformDamper:
    """平滑阻尼状态容器：消除状态切换时的角度/位移/缩放跳变，并驱动贴边缓动。"""

    def __init__(self) -> None:
        self.current = TransformSnapshot()
        self.initialized = False
        self.dock_progress = 1.0
        self._dock_elapsed = DOCK_SLIDE_DURATION_SEC

    def reset_dock_slide(self) -> None:
        """重新触发一次贴边三次缓动滑入动画。"""
        self._dock_elapsed = 0.0
        self.dock_progress = 0.0

    def step_dock_slide(self, dt: float, *, active: bool) -> float:
        if not active:
            self._dock_elapsed = DOCK_SLIDE_DURATION_SEC
            self.dock_progress = 1.0
            return 1.0
        if self._dock_elapsed < DOCK_SLIDE_DURATION_SEC:
            self._dock_elapsed = min(DOCK_SLIDE_DURATION_SEC, self._dock_elapsed + max(0.0, dt))
            self.dock_progress = ease_out_cubic(self._dock_elapsed / DOCK_SLIDE_DURATION_SEC)
        else:
            self.dock_progress = 1.0
        return self.dock_progress

    def step(
        self,
        *,
        facing_sign: float,
        scale_x: float,
        scale_y: float,
        angle: float,
        trans_x: float,
        trans_y: float,
        dt: float,
        speed: float = 7.5,
        snap: bool = False,
    ) -> TransformSnapshot:
        """将当前变换阻尼逼近到目标值；dt<=0 时保留现有阻尼态，仅 snap 或首帧才直接对齐。"""
        sign = -1.0 if facing_sign < 0.0 else 1.0
        mag_sx = abs(scale_x)
        if snap or not self.initialized:
            self.current = TransformSnapshot(
                facing_sign=sign,
                scale_x=mag_sx,
                scale_y=scale_y,
                angle=angle,
                trans_x=trans_x,
                trans_y=trans_y,
            )
            self.initialized = True
            return self.current

        cur = self.current
        cur.facing_sign = sign
        if dt <= 0.0:
            return cur
        cur.scale_x = damp_exp(cur.scale_x, mag_sx, speed, dt)
        cur.scale_y = damp_exp(cur.scale_y, scale_y, speed, dt)
        cur.angle = damp_exp(cur.angle, angle, speed, dt)
        cur.trans_x = damp_exp(cur.trans_x, trans_x, speed, dt)
        cur.trans_y = damp_exp(cur.trans_y, trans_y, speed, dt)
        return cur


# ==================== Walk Locomotion & Grounded Gait Kinematics ====================

# 行走加减速与转身参数（1.0x 缩放基准值；巡航速度与步幅见 walk_gait.GaitProfile）
WALK_ACCEL_PX_S2 = 295.0
WALK_DECEL_PX_S2 = 340.0
WALK_TURN_DECEL_PX_S2 = 465.0
RUN_ACCEL_PX_S2 = 510.0
RUN_DECEL_PX_S2 = 600.0
RUN_TURN_DECEL_PX_S2 = 790.0
WALK_START_SPEED = 12.0
WALK_EDGE_LOOKAHEAD_PX = 14.0
RUN_EDGE_LOOKAHEAD_PX = 29.0
# 转身：减速到该速度即开始转体，剩余并脚动作与转体前半程重叠，中途不停顿
WALK_TURN_FLIP_SPEED = 46.0
RUN_TURN_FLIP_SPEED = 76.0
WALK_TURN_FLIP_SEC = 0.26
WALK_TURN_MIN_WIDTH = 0.10
WALK_TURN_SETTLE_CADENCE = 2.4
# 侧面步行骨架与正面待机立绘互换时，用一次短促侧转衔接，避免硬切
WALK_POSE_SWAP_SEC = 0.12
WALK_POSE_SWAP_WIDTH = 0.55


class WalkLocomotionState(str, Enum):
    """桌面漫步状态机：支持平滑加速、巡航、触边减速转身与优雅收步落地。"""

    IDLE = "idle"
    WALKING = "walking"
    TURNING = "turning"
    STOPPING = "stopping"


@dataclass(frozen=True)
class WalkStepResult:
    """行走状态机单帧推进结果（供窗口位移与骨架运动学共享）。"""

    x: float
    velocity_x: float
    direction: int
    stride_phase: float
    finished_stop: bool


class WalkLocomotionController:
    """速度-步态耦合行走状态机。

    窗口位移是唯一的真实来源：每帧把实际前进量交给 FootPlanner 锁定支撑脚，
    因此起步、变速、触边转身与收步全程脚底都钉在桌面上。
    """

    def __init__(self) -> None:
        self.state = WalkLocomotionState.IDLE
        self.gait_mode = WalkGaitMode.WALK
        self.run_blend = 0.0
        self._is_standard = True
        self.direction = 1
        self.velocity_x = 0.0
        self.gait_blend = 0.0
        self.speed_ratio = 0.0
        self.accel_ratio = 0.0
        self.pace_factor = 1.0
        self.feet = FootPlanner()
        self._pending_turn_dir = 1
        self._settle_decel: Optional[float] = None
        self._flip_elapsed: Optional[float] = None
        self._exit_elapsed: Optional[float] = None
        self.finished_gracefully = False

    @property
    def is_active(self) -> bool:
        return self.state != WalkLocomotionState.IDLE

    @property
    def stride_phase(self) -> float:
        """步态相位（弧度），0 为前侧脚着地。"""
        return self.feet.phase * 2.0 * math.pi

    @property
    def turn_width(self) -> float:
        """水平投影宽度：1 为正侧面；转身中点最窄并在此刻切换朝向，收步末尾略收窄以衔接待机。"""
        if self._exit_elapsed is not None:
            progress = smoothstep(self._exit_elapsed / WALK_POSE_SWAP_SEC)
            return 1.0 - (1.0 - WALK_POSE_SWAP_WIDTH) * progress
        if self._flip_elapsed is None:
            return 1.0
        progress = clamp(self._flip_elapsed / WALK_TURN_FLIP_SEC, 0.0, 1.0)
        return max(WALK_TURN_MIN_WIDTH, abs(math.cos(math.pi * progress)))

    def set_style(self, is_standard: bool) -> None:
        """物理帧与菜单切换画风时的即时重绘共用同一套步态。"""
        self._is_standard = is_standard
        self.feet.switch_profile(gait_profile(is_standard, self.gait_mode))

    def start(
        self,
        direction: Optional[int] = None,
        *,
        x: float = 0.0,
        min_x: float = 0.0,
        max_x: float = 1000.0,
        scale: float = 1.0,
        pace_factor: Optional[float] = None,
        gait_mode: Optional[WalkGaitMode] = None,
    ) -> int:
        """进入行走态：靠近屏幕边缘时优先朝开阔方向迈步；行走中改变方向则先转身。"""
        s = max(0.4, float(scale))
        self.gait_mode = WalkGaitMode.WALK if gait_mode is None else WalkGaitMode(gait_mode)
        self.set_style(self._is_standard)
        edge_margin = 95.0 * s
        if direction in (-1, 1):
            chosen_dir = int(direction)
        else:
            near_left = (x - min_x) < edge_margin
            near_right = (max_x - x) < edge_margin
            if near_left and not near_right:
                chosen_dir = 1
            elif near_right and not near_left:
                chosen_dir = -1
            else:
                chosen_dir = 1 if random.randint(0, 1) == 0 else -1

        self.pace_factor = (
            clamp(float(pace_factor), 0.85, 1.25)
            if pace_factor is not None
            else random.uniform(0.95, 1.06)
        )
        if self.state == WalkLocomotionState.IDLE:
            self.direction = chosen_dir
            self.run_blend = float(self.gait_mode == WalkGaitMode.RUN)
            self.gait_blend = 0.0
            self.finished_gracefully = False
            self._begin_stride(s)
        elif chosen_dir != self.direction:
            self._begin_turn(chosen_dir)
        else:
            self.state = WalkLocomotionState.WALKING
            self._exit_elapsed = None
        return self.direction

    def request_stop(self) -> None:
        """请求自然收步停下（用于自主漫步结束）：刹车并把后脚收拢后再切回待机。"""
        if self.state in (WalkLocomotionState.WALKING, WalkLocomotionState.TURNING):
            if self.state == WalkLocomotionState.WALKING:
                self._settle_decel = None
            self.state = WalkLocomotionState.STOPPING

    def cancel(self) -> None:
        """用户点击/拖拽/切换动作时立刻终止行走并清零速度。"""
        self.state = WalkLocomotionState.IDLE
        self.velocity_x = 0.0
        self.gait_blend = 0.0
        self.speed_ratio = 0.0
        self.accel_ratio = 0.0
        self.feet.plant_home()
        self._flip_elapsed = None
        self._exit_elapsed = None
        self.finished_gracefully = False

    def _begin_stride(self, scale: float) -> None:
        turning = self.state == WalkLocomotionState.TURNING
        self.state = WalkLocomotionState.WALKING
        self.velocity_x = float(self.direction) * WALK_START_SPEED * scale
        self.feet.begin(self.feet.profile, turning=turning)

    def _begin_turn(self, new_direction: int) -> None:
        self.state = WalkLocomotionState.TURNING
        self._pending_turn_dir = new_direction
        self._exit_elapsed = None
        self._flip_elapsed = None
        self._settle_decel = None

    def _brake(self, base_decel: float, scale: float, room: float, dt: float) -> float:
        """收步刹车并返回实际减速度：让身体恰好停在已落地的前脚上方，避免停下后再把脚缩回。"""
        if self._settle_decel is None:
            decel = base_decel
            ahead = self.feet.committed_ahead
            if ahead is not None:
                decel = clamp(self.velocity_x**2 / (2.0 * ahead * scale), base_decel * 0.70, base_decel * 1.30)
            self._settle_decel = decel
        # 窗口缩放或工作区收窄时，制动终点仍须位于可用区内。
        self._settle_decel = max(self._settle_decel, self.velocity_x**2 / (2.0 * max(0.01, room)))
        decel = self._settle_decel
        drop = decel * dt
        if abs(self.velocity_x) <= drop:
            self.velocity_x = 0.0
        else:
            self.velocity_x -= math.copysign(drop, self.velocity_x)
        return decel

    def step(
        self,
        dt: float,
        *,
        x: float,
        min_x: float,
        max_x: float,
        scale: float,
        is_standard: bool,
        move_window_scale: float = 1.0,
    ) -> WalkStepResult:
        """推进一帧行走位移、锁脚步态与转身进度。"""
        step_dt = min(max(float(dt), 0.0), 0.05)
        s = max(0.4, float(scale))
        if self.state == WalkLocomotionState.IDLE:
            self.cancel()
            return WalkStepResult(x, 0.0, self.direction, self.stride_phase, False)

        self.set_style(is_standard)
        profile = self.feet.profile
        running = self.gait_mode == WalkGaitMode.RUN
        self.run_blend = damp_exp(self.run_blend, float(running), 13.0, step_dt)
        base_speed = profile.cruise_speed * s * self.pace_factor
        accel = (RUN_ACCEL_PX_S2 if running else WALK_ACCEL_PX_S2) * s
        decel = (RUN_DECEL_PX_S2 if running else WALK_DECEL_PX_S2) * s
        turn_decel = (RUN_TURN_DECEL_PX_S2 if running else WALK_TURN_DECEL_PX_S2) * s
        lookahead = (RUN_EDGE_LOOKAHEAD_PX if running else WALK_EDGE_LOOKAHEAD_PX) * s
        flip_speed = (RUN_TURN_FLIP_SPEED if running else WALK_TURN_FLIP_SPEED) * s
        # 换画风或工作区缩小时，窗口被夹回屏内的位移不属于这一步的行程。
        start_x = next_x = clamp(float(x), min_x, max_x)
        room = (max_x - next_x) if self.direction > 0 else (next_x - min_x)
        start_vx = self.velocity_x
        stop_decel: Optional[float] = None
        settle_cadence: Optional[float] = None
        finished_stop = False

        if self._flip_elapsed is not None:
            self._flip_elapsed += step_dt
            if self._flip_elapsed >= WALK_TURN_FLIP_SEC:
                self._flip_elapsed = None

        if self.state == WalkLocomotionState.WALKING:
            target_vx = float(self.direction) * base_speed * clamp(move_window_scale, 0.0, 1.0)
            speeding_up = abs(target_vx) >= abs(self.velocity_x)
            max_dv = (accel if speeding_up else decel) * step_dt
            proposed = self.velocity_x + clamp(target_vx - self.velocity_x, -max_dv, max_dv)
            # 预判下一帧的剩余距离，触边帧不能同时加速和制动。
            brake_dist = proposed**2 / (2.0 * turn_decel) + lookahead
            if room <= brake_dist + abs(proposed) * step_dt:
                self._begin_turn(-self.direction)
            else:
                self.velocity_x = proposed

        if self.state == WalkLocomotionState.TURNING:
            stop_decel = self._brake(turn_decel, s, room, step_dt)
            settle_cadence = WALK_TURN_SETTLE_CADENCE
            if self._flip_elapsed is None:
                if abs(self.velocity_x) <= flip_speed:
                    self._flip_elapsed = 0.0
            elif self._flip_elapsed >= WALK_TURN_FLIP_SEC * 0.5:
                # 腾空时不强制落脚。等支撑建立再交换左右落点，后半程与重新加速重叠。
                self._flip_elapsed = WALK_TURN_FLIP_SEC * 0.5
                if start_vx == 0.0 and not (self.feet.front.swinging or self.feet.back.swinging):
                    self.direction = self._pending_turn_dir
                    self._begin_stride(s)
                    start_vx = self.velocity_x
                    stop_decel = None
        elif self.state == WalkLocomotionState.STOPPING:
            stop_decel = self._brake(decel, s, room, step_dt)

        # 使用制动距离差做积分，最后一个不足整帧的子步也能精确停在规划落点。
        travel = self.velocity_x * step_dt
        if stop_decel is not None:
            travel = self.direction * (start_vx**2 - self.velocity_x**2) / (2.0 * stop_decel)
        next_x = clamp(next_x + travel, min_x, max_x)
        if next_x in (min_x, max_x) and (next_x == max_x) == (self.velocity_x > 0.0):
            self.velocity_x = 0.0

        # 步态按窗口真实位移推进（含边界截断），支撑脚与地面严格零相对滑动
        facing = float(self.direction)
        speed_mag = abs(self.velocity_x)
        self.feet.step(
            step_dt,
            (next_x - start_x) * facing / s,
            speed_mag / s,
            stop_distance=None if stop_decel is None else speed_mag**2 / (2.0 * stop_decel) / s,
            settle_cadence=settle_cadence,
            turning=self.state == WalkLocomotionState.TURNING,
        )

        self.speed_ratio = clamp(speed_mag / max(1.0, base_speed), 0.0, 1.25)
        if step_dt > 0.0:
            self.accel_ratio = clamp((self.velocity_x - start_vx) * facing / (step_dt * accel), -1.6, 1.6)
        if self.state == WalkLocomotionState.WALKING:
            target_blend = clamp(0.40 + 0.60 * self.speed_ratio, 0.0, 1.0)
        else:
            target_blend = self.speed_ratio * 0.9
        self.gait_blend = damp_exp(self.gait_blend, target_blend, 9.0, step_dt)

        if self.state == WalkLocomotionState.STOPPING and self.velocity_x == 0.0:
            if self._exit_elapsed is not None:
                self._exit_elapsed += step_dt
            elif self.feet.settled:
                self._exit_elapsed = 0.0
            if self._exit_elapsed is not None and self._exit_elapsed >= WALK_POSE_SWAP_SEC:
                self.cancel()
                self.finished_gracefully = True
                finished_stop = True

        return WalkStepResult(
            x=next_x,
            velocity_x=self.velocity_x,
            direction=self.direction,
            stride_phase=self.stride_phase,
            finished_stop=finished_stop,
        )


# ==================== Secondary Springs & Unified Motion Engine ====================


class PokeTiltSpring:
    """二阶欠阻尼戳击歪头弹簧：连戳身体时平滑叠加摆角，消除旧进度条硬重置跳变。"""

    def __init__(self, omega: float = 19.0, zeta: float = 0.50) -> None:
        self.omega = float(omega)
        self.zeta = float(zeta)
        self.angle = 0.0
        self.vel = 0.0

    @property
    def is_active(self) -> bool:
        return abs(self.angle) > 0.03 or abs(self.vel) > 0.3

    def reset(self) -> None:
        self.angle = 0.0
        self.vel = 0.0

    def trigger(self, direction: float, peak_deg: float = 3.2) -> None:
        sign = -1.0 if direction < 0.0 else 1.0
        target_vel = sign * (abs(peak_deg) * self.omega) / _SQUASH_PEAK_FACTOR
        self.vel = clamp(self.vel * 0.35 + target_vel, -180.0, 180.0)

    def step(self, dt: float) -> float:
        step_dt = min(max(dt, 0.0), 0.05)
        if step_dt > 0.0 and self.is_active:
            substeps = max(1, min(6, int(math.ceil(step_dt * 240.0))))
            sub_dt = step_dt / float(substeps)
            w2 = self.omega * self.omega
            damp = 2.0 * self.zeta * self.omega
            for _ in range(substeps):
                accel = -w2 * self.angle - damp * self.vel
                self.vel += accel * sub_dt
                self.angle += self.vel * sub_dt
            self.angle = clamp(self.angle, -9.0, 9.0)
            if not self.is_active:
                self.angle = 0.0
                self.vel = 0.0
        return self.angle


class BristleBurstController:
    """统一管理鼓嘴/炸毛瞬间的弹跳与弹性膨胀曲线，消除拖拽与站立两套重复计算。"""

    def __init__(self, decay_rate: float = 1.8) -> None:
        self.decay_rate = float(decay_rate)
        self.remaining = 0.0

    def trigger(self, strength: float = 1.0, *, keep_higher: bool = False) -> None:
        val = clamp(strength, 0.0, 1.0)
        self.remaining = max(self.remaining, val) if keep_higher else val

    def reset(self) -> None:
        self.remaining = 0.0

    def advance(self, dt: float) -> None:
        if self.remaining > 0.001 and dt > 0.0:
            self.remaining = max(0.0, self.remaining - dt * self.decay_rate)
        elif self.remaining <= 0.001:
            self.remaining = 0.0

    def sample(
        self,
        *,
        scale: float,
        is_redhot: bool,
        is_dragging: bool,
    ) -> tuple[float, float, float, float]:
        """返回叠加增量 (delta_ty, mul_sx, mul_sy, delta_angle)。"""
        if self.remaining <= 0.001:
            return (0.0, 1.0, 1.0, 0.0)
        p = 1.0 - self.remaining
        hop = math.sin(p * math.pi) * (1.0 - 0.3 * p)
        expand = math.sin(p * math.pi * 1.5) * math.exp(-2.6 * p)
        burst_amp = 1.0 if is_redhot else 0.55
        hop_px = 18.0 if is_dragging else 22.0
        return (
            -hop_px * scale * hop * burst_amp,
            1.0 + 0.11 * expand * burst_amp,
            1.0 + 0.12 * expand * burst_amp,
            math.sin(p * math.pi * 4.0) * 5.0 * self.remaining * burst_amp,
        )


class InertialTiltSpring:
    """二阶欠阻尼惯性倾角弹簧：承接撞壁反弹甩头、落地弹跳力矩与刹停点头惯性。"""

    def __init__(self, omega: float = 14.5, zeta: float = 0.44, max_angle: float = 24.0) -> None:
        self.omega = float(omega)
        self.zeta = float(zeta)
        self.max_angle = float(max_angle)
        self.angle = 0.0
        self.vel = 0.0

    @property
    def is_active(self) -> bool:
        return abs(self.angle) > 0.04 or abs(self.vel) > 0.4

    def reset(self) -> None:
        self.angle = 0.0
        self.vel = 0.0

    def trigger(self, direction: float, peak_deg: float) -> None:
        mag = clamp(abs(peak_deg), 0.0, self.max_angle)
        if mag <= 0.05:
            return
        sign = -1.0 if direction < 0.0 else 1.0
        # 复用欠阻尼峰值系数估算所需角速度冲量，保证不同阻尼下峰值直观可控
        z = clamp(self.zeta, 0.1, 0.95)
        peak_factor = math.exp(-z / math.sqrt(1.0 - z * z) * math.acos(z))
        target_vel = sign * (mag * self.omega) / peak_factor
        self.vel = clamp(self.vel * 0.40 + target_vel, -420.0, 420.0)

    def step(self, dt: float) -> float:
        step_dt = min(max(dt, 0.0), 0.05)
        if step_dt > 0.0 and self.is_active:
            substeps = max(1, min(8, int(math.ceil(step_dt * 240.0))))
            sub_dt = step_dt / float(substeps)
            w2 = self.omega * self.omega
            damp = 2.0 * self.zeta * self.omega
            for _ in range(substeps):
                accel = -w2 * self.angle - damp * self.vel
                self.vel += accel * sub_dt
                self.angle += self.vel * sub_dt
            self.angle = clamp(self.angle, -self.max_angle, self.max_angle)
            if not self.is_active:
                self.angle = 0.0
                self.vel = 0.0
        return self.angle


class FollowSpring:
    """欠阻尼跟随弹簧：把行走加减速转成头发、衣摆与躯干的惯性拖曳和回摆。"""

    def __init__(self, omega: float, zeta: float) -> None:
        self.omega = float(omega)
        self.zeta = float(zeta)
        self.value = 0.0
        self.vel = 0.0

    def reset(self) -> None:
        self.value = 0.0
        self.vel = 0.0

    def step(self, target: float, dt: float) -> float:
        step_dt = min(max(dt, 0.0), 0.05)
        if step_dt > 0.0:
            substeps = max(1, int(math.ceil(step_dt * 240.0)))
            sub_dt = step_dt / float(substeps)
            for _ in range(substeps):
                accel = self.omega**2 * (target - self.value) - 2.0 * self.zeta * self.omega * self.vel
                self.vel += accel * sub_dt
                self.value += self.vel * sub_dt
        return self.value


@dataclass(frozen=True)
class PoseMotionInput:
    """单帧姿态运动学计算所需的纯状态快照（无 Qt 窗口依赖）。"""

    anim_time: float
    dt: float
    scale: float
    docked_side: DockSide
    current_state: PetState
    override_pose: Optional[PetState]
    is_dragging: bool
    is_sync_working_locked: bool
    is_walking: bool
    walk_dir: int
    mouse_down: bool
    is_falling: bool
    throw_vx: float
    is_sleeping: bool
    is_dozing: bool
    anti_gravity_mode: bool
    is_animated_clip: bool
    clip_source_facing: int = 1
    use_std_walk_rig: bool = False
    use_chibi_walk_rig: bool = False
    throw_vy: float = 0.0
    is_ground_sliding: bool = False
    snap: bool = False


class PetMotionEngine:
    """桌宠统一运动学与次级物理引擎。

    整合姿态指数阻尼、二阶果冻缩放弹簧、连戳歪头弹簧、抛掷惯性倾角弹簧、炸毛突发曲线、
    帧率无关拖拽倾角衰减、速度锁定行走状态机、步行骨架运动学与亚像素位移残差，输出单帧 TransformSnapshot。
    """

    def __init__(self) -> None:
        self.damper = TransformDamper()
        self.walk = WalkLocomotionController()
        self.squash_spring = SquashSpring()
        self.poke_tilt_spring = PokeTiltSpring()
        self.throw_tilt_spring = InertialTiltSpring()
        self.bristle_burst = BristleBurstController()
        self.drag_tilt_vx = 0.0
        self.drag_vel_y = 0.0
        self.subpixel_x = 0.0
        self.subpixel_y = 0.0
        self.walk_drag_spring = FollowSpring(omega=9.0, zeta=0.36)
        self.walk_lean_spring = FollowSpring(omega=11.0, zeta=0.72)
        self.chibi_kinematics = compute_chibi_walk_kinematics(0.0, 1.0, 0.0, 0.0)
        self.std_kinematics = compute_std_walk_kinematics(0.0, 1.0, 0.0, 0.0)
        self.snapshot = TransformSnapshot()
        self._rig_walking = False
        self._pose_swap_elapsed = WALK_POSE_SWAP_SEC

    def set_subpixel_offset(self, ox: float, oy: float) -> None:
        self.subpixel_x = clamp(ox, -0.75, 0.75)
        self.subpixel_y = clamp(oy, -0.75, 0.75)

    def clear_subpixel_offset(self) -> None:
        self.subpixel_x = 0.0
        self.subpixel_y = 0.0

    def push_drag_velocity(self, vx: float, vy: float) -> None:
        """拖拽二维速度低通平滑，驱动角色横向甩倾与纵向牵拉惯性形变。"""
        self.drag_tilt_vx = self.drag_tilt_vx * 0.72 + vx * 0.28
        self.drag_vel_y = self.drag_vel_y * 0.72 + vy * 0.28

    def push_drag_velocity_x(self, vx: float) -> None:
        """拖拽横向速度低通平滑（兼容旧调用），驱动角色随手势微倾。"""
        self.drag_tilt_vx = self.drag_tilt_vx * 0.72 + vx * 0.28

    def decay_drag_tilt(self, dt: float) -> None:
        """使用帧率无关指数阻尼衰减拖拽惯性速度，替代旧版线性 (1 - dt * 12)。"""
        if self.drag_tilt_vx != 0.0:
            self.drag_tilt_vx = damp_exp(self.drag_tilt_vx, 0.0, 12.0, dt)
            if abs(self.drag_tilt_vx) <= 1.0:
                self.drag_tilt_vx = 0.0
        if self.drag_vel_y != 0.0:
            self.drag_vel_y = damp_exp(self.drag_vel_y, 0.0, 12.0, dt)
            if abs(self.drag_vel_y) <= 1.0:
                self.drag_vel_y = 0.0

    def trigger_poke(self, depth: float, direction: float) -> None:
        """连戳反馈：向缩放与歪头双弹簧注入连续冲量，连续点击零闪跳。"""
        self.squash_spring.trigger_squash(depth)
        self.poke_tilt_spring.trigger(direction, peak_deg=3.2)

    def trigger_throw_launch(self, vx: float, vy: float, intensity: float) -> None:
        """松手甩出瞬间按渐进力度注入离手拉伸与角动量，小幅轻甩保持柔和。"""
        lvl = clamp(intensity, 0.0, 1.0)
        if lvl <= 0.04:
            return
        lvl_p = lvl ** 1.35
        self.squash_spring.trigger_stretch(0.015 + 0.085 * lvl_p)
        if abs(vx) > 90.0:
            self.throw_tilt_spring.trigger(1.0 if vx > 0.0 else -1.0, 1.2 + 6.8 * lvl_p)

    def trigger_wall_rebound(self, side: int, impact_speed: float) -> None:
        """撞击左右侧壁或顶边时按法向速度渐进缩放挤压形变与反向甩头回弹力矩。"""
        lvl = clamp((abs(impact_speed) - 220.0) / 1500.0, 0.0, 1.0)
        lvl_p = lvl ** 1.25
        if side in (-1, 1):
            # 侧壁水平受压在面积守恒下表现为纵向拉伸，并向反弹方向给出惯性摆角
            self.squash_spring.trigger_stretch(0.022 + 0.095 * lvl_p)
            self.throw_tilt_spring.trigger(-float(side), 2.0 + 10.0 * lvl_p)
        elif side == 2:
            self.squash_spring.trigger_squash(0.030 + 0.105 * lvl_p)
            self.throw_tilt_spring.trigger(1.0 if self.drag_tilt_vx >= 0.0 else -1.0, 1.5 + 4.8 * lvl_p)

    def trigger_floor_impact(
        self,
        impact_vy: float,
        vx: float,
        *,
        bounced: bool,
        intensity: float = 0.0,
    ) -> float:
        """触地弹跳或落稳瞬间按竖直冲击速度与甩动力度施加果冻形变与切向惯性倾角，返回下压深度。"""
        base_depth = landing_squash_depth(impact_vy)
        boost = 1.0 + 0.16 * clamp(intensity, 0.0, 1.0)
        depth = clamp(base_depth * boost, SQUASH_MIN_DEPTH, 0.28)
        if bounced:
            self.squash_spring.trigger_bounce_rebound(depth)
            if abs(vx) > 60.0:
                torque_deg = clamp((abs(vx) / 1100.0) * (3.5 + 10.0 * (depth / 0.25)), 1.8, 12.0)
                self.throw_tilt_spring.trigger(1.0 if vx > 0.0 else -1.0, torque_deg)
        else:
            self.squash_spring.trigger_squash(depth)
            if abs(vx) > 120.0:
                # 高速落地转入滑行时叠加轻微向后制动仰角
                self.throw_tilt_spring.trigger(-1.0 if vx > 0.0 else 1.0, clamp(abs(vx) / 220.0, 1.5, 8.0))
        return depth

    def trigger_skid_brake_nod(self, last_vx: float) -> None:
        """高速滑行完全刹停时补一个顺惯性方向的小幅前倾点头回正。"""
        if abs(last_vx) > 55.0:
            self.throw_tilt_spring.trigger(
                1.0 if last_vx > 0.0 else -1.0,
                clamp(abs(last_vx) / 240.0, 1.2, 6.5),
            )

    def reset_transient_effects(self, *, clear_drag_tilt: bool = False) -> None:
        self.squash_spring.reset()
        self.poke_tilt_spring.reset()
        self.throw_tilt_spring.reset()
        self.clear_subpixel_offset()
        if clear_drag_tilt:
            self.drag_tilt_vx = 0.0
            self.drag_vel_y = 0.0

    def _step_walk_presentation(self, state: PoseMotionInput) -> float:
        """推进行走惯性弹簧与立绘互换侧转，返回本帧水平投影宽度。"""
        walking = state.is_walking and self.walk.is_active
        accel = self.walk.accel_ratio if walking else 0.0
        if walking:
            self.walk_drag_spring.step(accel, state.dt)
            self.walk_lean_spring.step(accel, state.dt)
        else:
            self.walk_drag_spring.reset()
            self.walk_lean_spring.reset()

        rig_walking = walking and (state.use_std_walk_rig or state.use_chibi_walk_rig)
        if rig_walking != self._rig_walking:
            # 起步或自然收步触发侧转展开；被点击、拖拽打断时直接恢复，保证交互即时响应
            if rig_walking or self.walk.finished_gracefully:
                self._pose_swap_elapsed = 0.0
            self._rig_walking = rig_walking
        if state.is_dragging or state.mouse_down or state.is_falling:
            self._pose_swap_elapsed = WALK_POSE_SWAP_SEC
        width = self.walk.turn_width if walking else 1.0
        if self._pose_swap_elapsed < WALK_POSE_SWAP_SEC:
            opened = ease_out_cubic(self._pose_swap_elapsed / WALK_POSE_SWAP_SEC)
            width *= WALK_POSE_SWAP_WIDTH + (1.0 - WALK_POSE_SWAP_WIDTH) * opened
            self._pose_swap_elapsed += max(0.0, state.dt)
        return width

    def _update_walk_rig(self, state: PoseMotionInput, width: float) -> None:
        """由行走状态机的锁脚结果与惯性弹簧反解当前画风的骨架关节。"""
        walk = self.walk
        # 菜单切换形象会先以 dt=0 重绘，不能等下一次物理步进才更新步态。
        walk.set_style(state.use_std_walk_rig)
        pose = (walk.stride_phase, state.scale, walk.gait_blend, walk.speed_ratio)
        feet = walk.feet.poses()
        drag, lean = self.walk_drag_spring.value, self.walk_lean_spring.value
        # 骨架只收窄上身，保留髋部宽度以免双腿脱节。脚底始终在未缩放的地面坐标系内。
        torso_width = max(0.5, width)
        compute = compute_std_walk_kinematics if state.use_std_walk_rig else compute_chibi_walk_kinematics
        frame = compute(
            *pose, feet=feet, drag=drag, lean=lean, torso_width=torso_width,
            gait_mode=walk.gait_mode, run_blend=walk.run_blend,
        )
        if state.use_std_walk_rig:
            self.std_kinematics = frame
        else:
            self.chibi_kinematics = frame

    def evaluate(self, state: PoseMotionInput) -> TransformSnapshot:
        """根据当前业务姿态快照推进所有阻尼/弹簧/骨骼状态并返回最终渲染变换。"""
        self.bristle_burst.advance(state.dt)
        facing_sign = 1.0
        sx = 1.0
        sy = 1.0
        angle = 0.0
        tx = 0.0
        ty = 0.0
        # 高频震颤与突发弹跳叠加项（不经低通阻尼以免糊掉炸毛冲击感）
        impulse_tx = 0.0
        impulse_ty = 0.0
        impulse_angle = 0.0
        impulse_sx = 1.0
        impulse_sy = 1.0
        s = state.scale
        t = state.anim_time
        walk_width = self._step_walk_presentation(state)
        uses_rig = state.use_std_walk_rig or state.use_chibi_walk_rig

        if state.docked_side != DockSide.NONE:
            if not state.is_animated_clip:
                sy = 1.0 + 0.011 * math.sin(t * 2.5)
            side_sign = 1.0 if state.docked_side == DockSide.LEFT else -1.0
            angle = side_sign * 0.8 * math.sin(t * 2.1)
            dock_rem = 1.0 - self.damper.dock_progress
            if dock_rem > 0.001:
                angle += side_sign * 8.0 * dock_rem
        elif state.is_dragging:
            # 同步工作屏蔽期仍保留跟手拖倾与纵向提拉形变，仅屏蔽炸毛/眩晕震颤表现
            angle = clamp(self.drag_tilt_vx * 0.0095, -14.0, 14.0)
            drag_stretch = clamp(-self.drag_vel_y * 0.000032, -0.040, 0.055)
            sy = 1.02 + drag_stretch
            sx = clamp(1.0 - drag_stretch * 0.58, 0.95, 1.04)
            if not state.is_sync_working_locked:
                if state.override_pose in (PetState.ANNOYED, PetState.PUFFED, PetState.REDHOT):
                    if state.override_pose == PetState.REDHOT:
                        impulse_tx = (math.sin(t * 64.0) * 0.7 + math.cos(t * 98.0) * 0.3) * (5.6 * s)
                        impulse_ty = math.sin(t * 74.0) * (1.4 * s)
                        impulse_angle = math.cos(t * 52.0) * 4.8
                        sx = 1.06
                        sy = 1.06
                    elif state.override_pose == PetState.PUFFED:
                        impulse_tx = math.sin(t * 48.0) * (3.8 * s)
                        impulse_angle = math.cos(t * 38.0) * 3.2
                        sx = 1.035
                        sy = 1.035
                    else:
                        impulse_tx = math.sin(t * 36.0) * (2.4 * s)
                        impulse_angle = math.cos(t * 28.0) * 2.0

                    b_ty, b_sx, b_sy, b_ang = self.bristle_burst.sample(
                        scale=s,
                        is_redhot=(state.override_pose == PetState.REDHOT),
                        is_dragging=True,
                    )
                    impulse_ty += b_ty
                    impulse_sx *= b_sx
                    impulse_sy *= b_sy
                    impulse_angle += b_ang
                elif state.override_pose == PetState.DIZZY:
                    tx = math.cos(t * 7.2) * 5.0 * s
                    ty = math.sin(t * 7.2) * 2.5 * s
                    angle += math.sin(t * 7.2) * 8.0
        elif state.is_walking:
            if state.is_animated_clip:
                facing_sign = 1.0 if (state.walk_dir * state.clip_source_facing) >= 0 else -1.0
            else:
                facing_sign = -1.0 if state.walk_dir > 0 else 1.0
            if not (state.mouse_down or uses_rig or state.is_animated_clip):
                # 缺少骨架与动态素材时，静态立绘按同一步频做简单颠步
                phase = self.walk.stride_phase
                ty = -abs(math.sin(phase)) * 6.5 * s * self.walk.gait_blend
                angle = math.sin(phase) * 2.8 * state.walk_dir * self.walk.gait_blend
        elif state.override_pose in (PetState.ANNOYED, PetState.PUFFED, PetState.REDHOT):
            if state.override_pose == PetState.REDHOT:
                impulse_tx = (math.sin(t * 62.0) * 0.7 + math.cos(t * 97.0) * 0.3) * (4.2 * s)
                impulse_ty = math.sin(t * 74.0) * (1.2 * s)
                impulse_angle = math.sin(t * 52.0) * 3.8
                sx = 1.055
                sy = 1.055
            elif state.override_pose == PetState.PUFFED:
                impulse_tx = math.sin(t * 46.0) * (2.6 * s)
                impulse_angle = math.sin(t * 36.0) * 2.4
                sx = 1.03
                sy = 1.03
            else:
                impulse_tx = math.sin(t * 34.0) * (1.5 * s)
                impulse_angle = math.sin(t * 24.0) * 1.3
                sy = 1.0 + 0.012 * math.sin(t * 8.0)

            b_ty, b_sx, b_sy, b_ang = self.bristle_burst.sample(
                scale=s,
                is_redhot=(state.override_pose == PetState.REDHOT),
                is_dragging=False,
            )
            impulse_ty += b_ty
            impulse_sx *= b_sx
            impulse_sy *= b_sy
            impulse_angle += b_ang

            if state.anti_gravity_mode:
                ty += -12.0 * s + 5.0 * s * math.sin(t * 2.1)
        elif state.override_pose == PetState.DIZZY:
            sway = math.sin(t * 4.6)
            angle = 9.0 * sway + 2.4 * math.sin(t * 9.2)
            tx = 6.5 * s * math.cos(t * 4.6)
            ty = 2.5 * s * abs(sway)
            sy = 1.0 - 0.022 * abs(sway)
            sx = 1.0 + 0.018 * abs(sway)
            if state.anti_gravity_mode:
                ty += -14.0 * s + 6.0 * s * math.sin(t * 2.1)
        elif state.override_pose == PetState.THINKING:
            if not state.is_animated_clip:
                sy = 1.0 + 0.014 * math.sin(t * 2.2)
                angle = 1.6 * math.sin(t * 1.4)
        elif (
            state.anti_gravity_mode
            or state.current_state == PetState.FLOAT
            or state.override_pose == PetState.FLOAT
        ):
            ty = -14.0 + 7.5 * math.sin(t * 1.7)
            angle = 2.6 * math.sin(t * 1.2)
            if not state.is_animated_clip:
                sy = 1.0 + 0.013 * math.sin(t * 1.7 + 0.8)
        elif state.is_sleeping or (state.is_dozing and state.override_pose is None):
            if not state.is_animated_clip:
                sy = 1.0 + 0.020 * math.sin(t * 1.2)
        else:
            if not state.is_animated_clip:
                sy = 1.0 + 0.012 * math.sin(t * 1.9)
                sx = 1.0 - 0.005 * math.sin(t * 1.9)

        if uses_rig:
            # 骨架朝向始终跟随行走方向，避免打断瞬间在换回立绘前突然镜像
            facing_sign = -1.0 if state.walk_dir > 0 else 1.0
            # 按住鼠标时定格当前步态；行走被打断但骨架尚未换下时，状态机已归零，自然呈现并脚站姿
            if not (state.is_walking and state.mouse_down):
                self._update_walk_rig(state, walk_width)
        if state.is_dozing:
            if not state.is_animated_clip:
                sy = 1.0 + 0.016 * math.sin(t * 1.2)
            if state.docked_side != DockSide.NONE:
                side_sign = 1.0 if state.docked_side == DockSide.LEFT else -1.0
                angle = side_sign * 1.2 * math.sin(t * 1.2)

        # 抛掷飞行与接地滑行惯性反馈：空中随速度俯仰拉伸，落地滑行时向后蹬地抗制动
        if state.is_falling:
            if state.is_ground_sliding:
                angle += clamp(-state.throw_vx * 0.011, -11.0, 11.0)
                skid_crouch = clamp(abs(state.throw_vx) / 4200.0, 0.0, 0.036)
                sy *= 1.0 - skid_crouch
                sx *= 1.0 + skid_crouch * 0.72
            else:
                if abs(state.throw_vx) > 30.0:
                    vx_tilt = clamp(state.throw_vx * 0.010, -16.0, 16.0)
                    arc_pitch = clamp(state.throw_vx * state.throw_vy * 1.6e-6, -4.5, 4.5)
                    angle += clamp(vx_tilt + arc_pitch, -18.0, 18.0)
                if abs(state.throw_vy) > 280.0:
                    air_stretch = clamp((abs(state.throw_vy) - 280.0) / 2600.0 * 0.055, 0.0, 0.055)
                    sy *= 1.0 + air_stretch
                    sx *= 1.0 - air_stretch * 0.65

        # 基础姿态走帧率无关指数阻尼，抛掷飞行期提高收敛速度让撞墙倾角反转更干脆
        damp_speed = 16.0 if state.is_falling else 7.5
        damped = self.damper.step(
            facing_sign=facing_sign,
            scale_x=sx,
            scale_y=sy,
            angle=angle,
            trans_x=tx,
            trans_y=ty,
            dt=state.dt,
            speed=damp_speed,
            # 锁脚已在骨架中求解，不能再叠加上一张立绘残留的呼吸缩放或倾斜。
            snap=state.snap or uses_rig,
        )

        final_sx = damped.scale_x * impulse_sx * (1.0 if uses_rig else walk_width)
        final_sy = damped.scale_y * impulse_sy
        final_angle = damped.angle + impulse_angle
        final_tx = damped.trans_x + impulse_tx + self.subpixel_x
        final_ty = damped.trans_y + impulse_ty + self.subpixel_y

        # 落地/弹跳/撞墙/戳击统一经由二阶果冻缩放弹簧与惯性倾角弹簧叠加，全程 C1 连续无闪跳
        if self.squash_spring.is_active:
            ssx, ssy = self.squash_spring.step(state.dt)
            final_sx *= ssx
            final_sy *= ssy
        if self.poke_tilt_spring.is_active:
            final_angle += self.poke_tilt_spring.step(state.dt)
        if self.throw_tilt_spring.is_active:
            final_angle += self.throw_tilt_spring.step(state.dt)

        self.snapshot = TransformSnapshot(
            facing_sign=damped.facing_sign,
            scale_x=final_sx,
            scale_y=final_sy,
            angle=final_angle,
            trans_x=final_tx,
            trans_y=final_ty,
        )
        return self.snapshot


# ==================== Pure Particle Physics System ====================


@dataclass
class StageParticle:
    """无 Qt 依赖的舞台特效粒子状态（由 PetStageRenderer 统一渲染）。"""

    glyph: str
    color_hex: str
    x: float
    y: float
    vx: float
    vy: float
    life: float
    max_life: float
    spin: float
    angle: float = 0.0
    font_size: int = 16


class ParticleSystem:
    """管理舞台漂浮文字/符号粒子的生成、容量上限与帧率无关欧拉积分。"""

    def __init__(self, max_particles: int = 36) -> None:
        self._max_particles = max(1, int(max_particles))
        self.particles: list[StageParticle] = []

    def clear(self) -> None:
        self.particles.clear()

    def spawn(
        self,
        glyph: str,
        color_hex: str,
        x: float,
        y: float,
        vx: float,
        vy: float,
        max_life: float,
        *,
        font_size: Optional[int] = None,
    ) -> None:
        if len(self.particles) >= self._max_particles:
            return
        self.particles.append(
            StageParticle(
                glyph=glyph,
                color_hex=color_hex,
                x=x,
                y=y,
                vx=vx,
                vy=vy,
                life=0.0,
                max_life=max(0.05, float(max_life)),
                spin=(random.random() - 0.5) * 90.0,
                font_size=font_size or (13 if glyph == "Zzz" else 16),
            )
        )

    def spawn_star_burst(
        self, center_x: float, center_y: float, count: int, palette: tuple[str, ...] = (),
    ) -> None:
        if count <= 0:
            return
        palette = palette or ("#A78BFA", "#38BDF8", "#F472B6", "#FBBF24")
        for i in range(count):
            ang = (2.0 * math.pi * i) / count + random.random() * 0.4
            spd = 35.0 + random.random() * 55.0
            self.spawn(
                "✦",
                palette[i % len(palette)],
                center_x,
                center_y,
                math.cos(ang) * spd,
                math.sin(ang) * spd - 20.0,
                1.15,
            )

    def spawn_bristle(self, cx: float, cy: float, head_rx: float, intensity: int) -> None:
        """按怒气强度在头顶耳尖上方与两侧爆发怒气/火花粒子，避免遮挡面部表情。"""
        if intensity <= 0:
            return
        top_y = cy - 22.0
        if intensity == 1:
            self.spawn("💢", "#F87171", cx + head_rx * 0.85, top_y, 18.0, -36.0, 0.85)
            return
        if intensity == 2:
            self.spawn("💢", "#F87171", cx + head_rx * 0.90, top_y - 2.0, 26.0, -42.0, 0.90)
            self.spawn("⚡", "#FB923C", cx - head_rx * 1.05, top_y + 2.0, -28.0, -38.0, 0.85)
            return

        burst_specs = (
            ("💢", "#F87171"),
            ("⚡", "#FACC15"),
            ("✦", "#FB923C"),
            ("✧", "#FDE047"),
            ("⚡", "#FACC15"),
            ("💢", "#F43F5E"),
        )
        for idx, (glyph, color) in enumerate(burst_specs):
            ang = -math.pi * 0.95 + (math.pi * 0.90 * idx) / max(1, len(burst_specs) - 1)
            spd = 58.0 + (idx % 2) * 24.0
            sx = cx - 8.0 + math.cos(ang) * (head_rx * 1.05)
            sy = top_y + math.sin(ang) * 16.0
            self.spawn(glyph, color, sx, sy, math.cos(ang) * spd, math.sin(ang) * spd - 30.0, 0.95)

    def spawn_dizzy(self, cx: float, cy: float, head_rx: float, count: int) -> None:
        """生成头顶飘散的晕眩星光粒子。"""
        if count <= 0:
            return
        palette = (
            ("★", "#FDE047"),
            ("✦", "#C4B5FD"),
            ("✧", "#38BDF8"),
            ("✦", "#F9A8D4"),
        )
        for i in range(count):
            glyph, color = palette[i % len(palette)]
            ang = (2.0 * math.pi * i) / max(1, count) + random.random() * 0.4
            spd = 26.0 + random.random() * 28.0
            self.spawn(
                glyph,
                color,
                cx - 6.0 + math.cos(ang) * (head_rx * 0.85),
                cy - 18.0 + math.sin(ang) * 8.0,
                math.cos(ang) * spd,
                -24.0 - random.random() * 18.0,
                1.05,
            )

    def spawn_impact_burst(
        self,
        x: float,
        y: float,
        nx: float,
        ny: float,
        intensity: float,
    ) -> None:
        """按撞墙/落地冲击力度沿法向扇面迸发轻盈星尘粒子，强化力度手感。"""
        lvl = clamp(intensity, 0.0, 1.0)
        count = 2 if lvl < 0.55 else (3 if lvl < 0.85 else 4)
        base_ang = math.atan2(ny, nx)
        palette = ("#FDE047", "#38BDF8", "#C4B5FD", "#F9A8D4")
        glyphs = ("✦", "✧", "⋆", "✦")
        spread = 1.35
        for i in range(count):
            frac = (i / max(1, count - 1) - 0.5) if count > 1 else 0.0
            ang = base_ang + frac * spread + (random.random() - 0.5) * 0.25
            spd = (45.0 + 75.0 * lvl) * (0.78 + 0.42 * random.random())
            self.spawn(
                glyphs[i % len(glyphs)],
                palette[i % len(palette)],
                x,
                y,
                math.cos(ang) * spd,
                math.sin(ang) * spd,
                0.42 + 0.26 * lvl,
            )

    def step(self, dt: float) -> None:
        if not self.particles or dt <= 0.0:
            return
        alive: list[StageParticle] = []
        for pt in self.particles:
            pt.life += dt
            if pt.life >= pt.max_life:
                continue
            pt.x += pt.vx * dt
            pt.y += pt.vy * dt
            pt.angle += pt.spin * dt
            alive.append(pt)
        self.particles = alive
