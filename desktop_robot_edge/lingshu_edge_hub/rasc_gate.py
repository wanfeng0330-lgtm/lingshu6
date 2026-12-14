"""RASC 2.0 确定性医疗安全护栏引擎（绿 / 黄 / 红三级判定与物理干预拦截）。

核心原则：
1. 生理红线（血氧/心率越界）与防侵入急停完全由确定性规则判定，不依赖大模型概率输出；
2. 任何涉及升温、理疗或机械臂运动的指令必须先通过 `check_action_allowed()` 校验。
"""

from __future__ import annotations

from dataclasses import dataclass
from time import monotonic

from .config import settings
from .state_store import QRingSnapshot, RadarSnapshot

HEATING_MIN_C = 38
HEATING_MAX_C = 46


@dataclass(frozen=True)
class RascAssessment:
    level: str                 # GREEN / YELLOW / RED
    code: str
    summary: str
    allow_physical_therapy: bool
    allow_heating_belt: bool
    recommended_halo: str      # warm_white / amber / red_flash
    requires_estop: bool = False


def evaluate_rasc(qring: QRingSnapshot, radar: RadarSnapshot, *, now: float | None = None) -> RascAssessment:
    """结合 QRing 体征与 24GHz 雷达状态进行确定性 RASC 2.0 风险评级。"""
    now = monotonic() if now is None else now
    if radar.cr5_workbench_active and (
        not radar.online or not radar.sensor_ok or radar.received_at is None
        or now - radar.received_at > settings.radar_max_age_sec
        or (radar.presence and not radar.distance_valid)
    ):
        return RascAssessment(
            level="RED", code="WORKBENCH_SENSOR_UNAVAILABLE",
            summary="理疗工位雷达离线或测距无效，需要急停并检查传感器",
            allow_physical_therapy=False, allow_heating_belt=False,
            recommended_halo="red_flash", requires_estop=True,
        )
    if radar.cr5_workbench_active and radar.presence and radar.distance_cm <= settings.radar_estop_cm:
        return RascAssessment(
            level="RED",
            code="WORKBENCH_INTRUSION",
            summary=f"检测到人员进入机械臂安全围栏内（{radar.distance_cm} cm），需要急停",
            allow_physical_therapy=False,
            allow_heating_belt=False,
            recommended_halo="red_flash",
            requires_estop=True,
        )

    # 2. 生理体征红线判定（血氧 / 静息心率）
    red_reasons: list[str] = []
    yellow_reasons: list[str] = []

    # 断网不能提前解除仍在有效期内的红警，也不能凭旧正常值放行。
    hr, spo2 = qring.alert_samples(now=now)
    if spo2 is not None:
        if spo2 < settings.spo2_red_threshold:
            red_reasons.append(f"血氧偏低（{spo2}% < {settings.spo2_red_threshold}%）")
        elif spo2 < settings.spo2_yellow_threshold:
            yellow_reasons.append(f"血氧处于观察区间（{spo2}%）")

    if hr is not None:
        if hr > settings.hr_high_red:
            red_reasons.append(f"心率显著过快（{hr} 次/分）")
        elif hr < settings.hr_low_red:
            red_reasons.append(f"心率显著偏慢（{hr} 次/分）")
        elif hr > settings.hr_high_yellow:
            yellow_reasons.append(f"心率轻度偏快（{hr} 次/分）")
        elif hr < settings.hr_low_yellow:
            yellow_reasons.append(f"心率轻度偏慢（{hr} 次/分）")

    if red_reasons:
        return RascAssessment(
            level="RED",
            code="VITALS_CRITICAL",
            summary="触发 RASC 红色预警：" + "、".join(red_reasons) + "，禁止继续热敷",
            allow_physical_therapy=False,
            allow_heating_belt=False,
            recommended_halo="red_flash",
            requires_estop=qring.source != "simulated",
        )

    if qring.source == "esp32_c3_gateway" and not qring.gateway_online(now=now):
        return RascAssessment(
            level="YELLOW", code="QRING_GATEWAY_OFFLINE",
            summary="指环网关心跳超时，暂停热敷和理疗控制，请在重连后复测心率和血氧",
            allow_physical_therapy=False, allow_heating_belt=False, recommended_halo="amber",
        )

    if None in qring.fresh_vitals(now=now):
        return RascAssessment(
            level="YELLOW", code="VITALS_UNAVAILABLE",
            summary="缺少有效的新鲜心率或血氧读数，暂停热敷和理疗控制",
            allow_physical_therapy=False, allow_heating_belt=False, recommended_halo="amber",
        )

    if yellow_reasons:
        return RascAssessment(
            level="YELLOW",
            code="VITALS_CAUTION",
            summary="触发 RASC 黄色关注：" + "、".join(yellow_reasons) + "，建议先静坐休息并复测，暂缓机械臂深层理疗",
            allow_physical_therapy=False,
            allow_heating_belt=True,
            recommended_halo="amber",
            requires_estop=False,
        )

    if radar.presence and radar.sedentary_minutes >= settings.sedentary_remind_min:
        return RascAssessment(
            level="YELLOW",
            code="SEDENTARY_ALERT",
            summary=f"已连续静坐 {radar.sedentary_minutes} 分钟，建议起身活动 3 分钟或喝一杯温水",
            allow_physical_therapy=True,
            allow_heating_belt=True,
            recommended_halo="amber",
            requires_estop=False,
        )

    return RascAssessment(
        level="GREEN",
        code="NORMAL",
        summary="生命体征与环境状态平稳（RASC 绿色安全态）",
        allow_physical_therapy=True,
        allow_heating_belt=True,
        recommended_halo="warm_white",
        requires_estop=False,
    )


def check_action_allowed(action: str, assessment: RascAssessment) -> tuple[bool, str]:
    """插件/大模型触发物理动作前的硬拦截校验。"""
    if action in ("start_cr5_therapy", "robot_enable"):
        if not assessment.allow_physical_therapy:
            return False, f"安全护栏拦截（{assessment.level}）：{assessment.summary}"
    if action in ("heating_belt_on", "heating_belt_set_temp"):
        if not assessment.allow_heating_belt:
            return False, f"安全护栏拦截（{assessment.level}）：{assessment.summary}"
    return True, "RASC 2.0 校验通过"
