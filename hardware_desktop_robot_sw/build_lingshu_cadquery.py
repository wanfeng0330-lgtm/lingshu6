import math
from pathlib import Path
import cadquery as cq

OUT_DIR = Path(r"D:\Lingshu\hardware_desktop_robot_sw")
OUT_DIR.mkdir(parents=True, exist_ok=True)

# ==============================================================================
# 灵枢智护（V5.1 终极纯免焊双芯片封板版）
#   - 零摄像头绝对隐私 + 零开孔全景烟熏黑亚克力面罩
#   - 纯免焊后壳：取消笨重 79x70 扩展板，改为三区黄金排布：
#       ① 右中竖置 ESP32-S3-DevKitC-1 N16R8 裸板免焊卡槽（66x29.5mm，Type-C朝下留 30mm 拔插净空！）
#       ② 左上 170 孔微型免焊面包板卡槽（35.5x47.5mm，直插 5V/GND总线 + 470uF电容 + 330Ω电阻！）
#       ③ 左下 4Ω 3W 腔体喇叭隔音仓（33.2x29.6mm，距顶麦 79.4mm 防啸叫！）
#   - 方案 1 悬浮光环底座 + 内置 ESP32-C3 SuperMini 隐藏指环蓝牙微网关卡槽（24.0x19.5mm，前向无金属遮挡！）
#   - 1:1 匹配实拍件：2.8寸 81.2x51 屏 + 鹿小班 24x13 音频板(6线Simplex+PH1.25) + LD2410C-P(16x22)
#   - 38 项全实体数字孪生自动审计：必须 38 / 38 PASS，0 缺陷！
# ==============================================================================

# --- 1. 主机身呆萌黄金比例（134 x 112 x 78 mm，不增重不加高！）---
BODY_W = 134.0
BODY_H = 112.0       # 内腔 Z ∈ [-53.4, +53.4]
FRONT_D = 38.0       # 前壳深 (Y: 0 -> -38, 前脸朝 -Y)
REAR_D = 40.0        # 后壳深 (Y: 0 -> +40, 分型面 Y = 0)
WALL = 2.6
CORNER_R = 32.0
EDGE_R = 12.0

# --- 2. 前壳实拍件布局 ---
# (a) 2.8寸 IPS SPI 成品 PCBA（81.2x51.0, BL 69.2x50x2.6, AA 57.6x43.2, 8P排针朝右 +X）
SCR_Z = 11.0
SCR_AA_W = 58.2
SCR_AA_H = 43.8
SCR_PCBA_W = 81.2
SCR_PCBA_H = 51.0
SCR_PCBA_CX = -3.20
SCR_HOLE_XL = -40.80
SCR_HOLE_XR = 34.40
SCR_HOLE_DZ = 22.50
SCR_STANDOFF_H = 2.80

# (b) 24GHz 雷达通用槽（已锁定 LD2410C-P 16x22mm，亦兼容 LD2412 11x28mm）
RADAR_Z = -31.5
RADAR_W = 29.5
RADAR_H = 18.0

# (c) 零开孔无缝全景烟熏黑亚克力面罩（100x84x1.5mm）
VISOR_W = 100.0
VISOR_H = 84.0
VISOR_R = 26.0
VISOR_T = 1.5
VISOR_POCKET_D = 1.2  # 2.6 - 1.2 = 1.40mm 24GHz 透波纯塑壁

MIC_PORT_D = 4.2

# 四角 M3 冷粘铜螺母柱（100% 落于平坦背面且避开 2.8寸屏 PCBA）
CORNER_BX = 49.5
CORNER_BZ = 31.0

# --- 3. 后壳 V5.1 纯免焊三区布局坐标（全部严格位于背部平坦区 |Z|<=44, |X|<=44！）---
# (a) 右中：ESP32-S3-DevKitC-1 N16R8 裸板竖置免焊卡槽（66.0 高 x 29.5 宽，USB Type-C 朝下 -Z！）
ESP_CX = 17.5
ESP_CZ = 10.0         # Z ∈ [-23.0, +43.0], X ∈ [+2.75, +32.25]
ESP_SLOT_W = 29.5
ESP_SLOT_H = 66.0
ESP_PAD_H = 4.5       # 抬高 4.5mm 避让背面 ESP32 金属屏蔽罩(3.2mm) 与 Type-C 口

# (b) 左上：170 孔微型免焊面包板卡槽（35.5 宽 x 47.5 高，自带背胶一贴即稳！）
BB_CX = -21.5
BB_CZ = 19.5          # Z ∈ [-4.25, +43.25], X ∈ [-39.25, -3.75]
BB_SLOT_W = 35.5
BB_SLOT_H = 47.5

# (c) 左下：4Ω 3W 腔体喇叭隔音仓（33.2x29.6 内腔，外框 37.2x33.6，距顶麦 79.4mm 防啸叫！）
SPK_CX = -21.5
SPK_CZ = -24.5        # Z ∈ [-41.3, -7.7], X ∈ [-40.1, -2.9]（距面包板底 -4.25 留 3.45mm 实体净距！）

# (d) 右下：单根 Type-C 供电口（正对 ESP32-S3 朝下的 Type-C 口，30.4mm 直插净空！）
TYPEC_CX = 17.5
TYPEC_CZ = -46.0

# SLA 冷粘铜螺母与自攻孔径标准
M3_NUT_HOLE_R = 2.325   # Ø4.65 mm（冷粘 M3x5 铜螺母，SLA 禁热熔！）
M25_SELF_TAP_R = 1.075  # Ø2.15 mm（M2.5x5 锁 2.8寸屏 4 孔）
M2_SELF_TAP_R = 0.875   # Ø1.75 mm（M2x6 压顶部音频板）

# --- 4. 方案 1 极简悬浮光环小底座 + 隐藏 ESP32-C3 SuperMini 蓝牙指环微网关！---
BASE_W = 114.0
BASE_D = 94.0
BASE_H = 19.0
BASE_ROOF_T = 3.5
TILT_DEG = 15.0
RAD = math.radians(TILT_DEG)

NECK_Y = 4.0
NECK_TOP_Z = BASE_H + 10.0  # Z = 29.0 mm
BODY_CENTER_Y = NECK_Y - (-BODY_H / 2.0) * math.sin(RAD)
BODY_CENTER_Z = NECK_TOP_Z - (-BODY_H / 2.0) * math.cos(RAD)

# 底座前部隐藏 ESP32-C3 SuperMini 卡槽（22.5x18.0mm -> 槽 24.0x19.5mm，陶瓷天线朝前 -Y，远离后置铁配重！）
C3_CX = 0.0
C3_CY = -21.0         # Y ∈ [-30.75, -11.25]，完全避开颈托空腔(Y∈[-9, +17])与前壁(Y=-36)！
C3_SLOT_W = 24.0
C3_SLOT_D = 19.5

# 后置 100g 配重铁片区（放置于 Y ∈ [+18, +34]，与前置 ESP32-C3 BLE 天线物理隔开 >29mm！）
WEIGHT_CY = 25.5


def rrect(wp, w, h, r, depth):
    return wp.sketch().rect(w, h).vertices().fillet(r).finalize().extrude(depth)


def build_front_shell():
    """01_Front_Shell: V5.1 零摄像头绝对隐私前壳（2.8寸屏4孔直锁 + LD2410C-P通用槽 + 鹿小班24x13顶麦）"""
    outer = rrect(cq.Workplane("XZ"), BODY_W, BODY_H, CORNER_R, FRONT_D)
    outer = outer.faces("<Y").edges().fillet(EDGE_R)
    shell = outer.faces(">Y").shell(-WALL)

    # 1. 加固型 1.20mm 分型面止口
    lip_out = rrect(cq.Workplane("XZ"), BODY_W - 2 * WALL + 2.4, BODY_H - 2 * WALL + 2.4, CORNER_R - WALL + 1.2, -1.5)
    lip_in = rrect(cq.Workplane("XZ"), BODY_W - 2 * WALL, BODY_H - 2 * WALL, CORNER_R - WALL, -1.7)
    shell = shell.union(lip_out.cut(lip_in))

    # 2. 正面零开孔全景面罩沉台（深 1.2mm -> 剩余 1.40mm 纯树脂透波壁）
    visor_pkt = rrect(cq.Workplane("XZ").workplane(offset=FRONT_D + 0.2), VISOR_W + 0.6, VISOR_H + 0.6, VISOR_R + 0.3, -(VISOR_POCKET_D + 0.2))
    shell = shell.cut(visor_pkt)

    # 3. 2.8 寸屏可视窗（AA 57.6x43.2 -> 开窗 58.2x43.8，严格居中 X=0, Z=+11.0）
    scr_cut = rrect(cq.Workplane("XZ").workplane(offset=FRONT_D + 1.0).center(0, SCR_Z), SCR_AA_W, SCR_AA_H, 1.5, -10.0)
    shell = shell.cut(scr_cut)

    # 4. 2.8 寸成品 PCBA 4 颗精密 M2.5 直锁螺柱（Ø5.1mm 避让铁框，高 2.80mm，免压板！）
    in_y = FRONT_D - WALL
    for sx in (SCR_HOLE_XL, SCR_HOLE_XR):
        for sz in (SCR_Z - SCR_HOLE_DZ, SCR_Z + SCR_HOLE_DZ):
            sb = cq.Workplane("XZ").workplane(offset=in_y).center(sx, sz).circle(2.55).extrude(-SCR_STANDOFF_H)
            sh = cq.Workplane("XZ").workplane(offset=in_y + 0.2).center(sx, sz).circle(M25_SELF_TAP_R).extrude(-(SCR_STANDOFF_H + 0.4))
            shell = shell.union(sb).cut(sh)
    for sz_rib in (SCR_Z + SCR_PCBA_H / 2.0 + 1.4, SCR_Z - SCR_PCBA_H / 2.0 - 1.4):
        rib = cq.Workplane("XZ").workplane(offset=in_y).center(SCR_PCBA_CX, sz_rib).rect(46.0, 2.0).extrude(-2.6)
        shell = shell.union(rib)

    # 5. 下部 24GHz 雷达通用卡槽（29.5 x 18.0 mm：完美装 LD2410C-P 22x16mm 与 LD2412 28x11mm）
    r_out = rrect(cq.Workplane("XZ").workplane(offset=in_y).center(0, RADAR_Z), RADAR_W + 4.0, RADAR_H + 4.0, 2.0, -6.5)
    r_in = cq.Workplane("XZ").workplane(offset=in_y + 0.3).center(0, RADAR_Z).rect(RADAR_W, RADAR_H).extrude(-7.2)
    r_wire = cq.Workplane("XZ").workplane(offset=in_y - 1.5).center(RADAR_W / 2.0 + 1.0, RADAR_Z).rect(5.0, 12.0).extrude(-5.5)
    shell = shell.union(r_out.cut(r_in).cut(r_wire))

    # 6. 顶部鹿小班 24x13mm 音频板（硅麦在左端，贴 2mm EVA 环向右微偏对正拾音孔！）+ 静音键孔(28, -9)
    #    注意：把静音键微调至 X=+28.0（距向右偏放的 24mm 音频板右端 X=+21.0 留出 7mm 充裕间隙！）
    mic_c = cq.Workplane("XY").workplane(offset=BODY_H / 2.0 + 1.0).center(0, -18.0).circle(MIC_PORT_D / 2.0).extrude(-8.0)
    mute_c = cq.Workplane("XY").workplane(offset=BODY_H / 2.0 + 1.0).center(28.0, -9.0).circle(3.8).extrude(-8.0)
    mic_ring = cq.Workplane("XY").workplane(offset=BODY_H / 2.0 - WALL).center(0, -18.0).circle(6.2).circle(3.0).extrude(-1.8)
    shell = shell.union(mic_ring).cut(mic_c).cut(mute_c)
    # 适配鹿小班 24x13mm 右偏安装位（中心 X=+8.5, 占 X ∈ [-3.5, +20.5]），用两侧导位限位筋夹稳免拧也可、并保留 ±18 压条柱兼容
    for ax in (-10.0, 23.5):
        ab = cq.Workplane("XY").workplane(offset=BODY_H / 2.0 - WALL).center(ax, -18.0).circle(2.5).extrude(-6.0)
        ah = cq.Workplane("XY").workplane(offset=BODY_H / 2.0 - WALL - 1.0).center(ax, -18.0).circle(M2_SELF_TAP_R).extrude(-5.3)
        shell = shell.union(ab).cut(ah)

    # 7. 四角 M3 冷粘铜螺母柱（±49.5, ±31.0）
    for bx in (-CORNER_BX, CORNER_BX):
        for bz in (-CORNER_BZ, CORNER_BZ):
            m3b = cq.Workplane("XZ").workplane(offset=in_y).center(bx, bz).circle(4.8).extrude(-(in_y - 0.2))
            m3h = cq.Workplane("XZ").workplane(offset=0.2).center(bx, bz).circle(M3_NUT_HOLE_R).extrude(9.5)
            shell = shell.union(m3b).cut(m3h)

    # 8. 东方治愈系微倾圆润双萌耳（内腔修剪齐平）
    inner_cav_trim = rrect(cq.Workplane("XZ"), BODY_W - 2 * WALL, BODY_H - 2 * WALL, CORNER_R - WALL, FRONT_D - WALL)
    inner_cav_trim = inner_cav_trim.faces("<Y").edges().fillet(EDGE_R - WALL)
    for side in (-1, 1):
        ear = (
            cq.Workplane("XZ")
            .workplane(offset=19.0)
            .transformed(offset=(side * 43.0, 49.0, 0), rotate=(0, 0, -side * 28.0))
            .sketch().ellipse(13.0, 17.0).finalize()
            .extrude(13.0, both=True)
        )
        ear = ear.edges().fillet(5.2).cut(inner_cav_trim)
        shell = shell.union(ear)

    # 9. 底部颈托对接：Ø13mm 走线孔（过 3 根灯带线 + 2 根 ESP32-C3 供电线，5根线宽裕通过！）+ 2 颗 M3 柱
    n_wire = cq.Workplane("XY").workplane(offset=-BODY_H / 2.0 - 1.0).center(0, -3.0).circle(6.5).extrude(8.0)
    shell = shell.cut(n_wire)
    for nx in (-18.0, 18.0):
        nb = cq.Workplane("XY").workplane(offset=-BODY_H / 2.0 + WALL).center(nx, -7.0).circle(4.8).extrude(9.5)
        nh = cq.Workplane("XY").workplane(offset=-BODY_H / 2.0 - 0.5).center(nx, -7.0).circle(M3_NUT_HOLE_R).extrude(9.5)
        shell = shell.union(nb).cut(nh)

    return shell


def build_rear_shell():
    """02_Rear_Shell: V5.1 纯免焊三区布局后壳（右竖ESP32-S3卡槽 + 左上170孔面包板槽 + 左下3W喇叭仓 + 右下直出Type-C）"""
    outer = rrect(cq.Workplane("XZ"), BODY_W, BODY_H, CORNER_R, -REAR_D)
    outer = outer.faces(">Y").edges().fillet(EDGE_R)
    shell = outer.faces("<Y").shell(-WALL)

    groove = rrect(cq.Workplane("XZ").workplane(offset=0.2), BODY_W - 2 * WALL + 2.9, BODY_H - 2 * WALL + 2.9, CORNER_R - WALL + 1.45, -1.9)
    shell = shell.cut(groove)

    in_b = -(REAR_D - WALL)  # 本地 XZ offset = -37.4 -> 世界 Y = +37.4，向内腔生长为正 extrude (+d -> Y 变小)

    # 1. 左下区：4Ω 3W 腔体喇叭隔音仓（33.2 x 29.6 mm，距顶麦 79.4mm 防啸叫！）
    spk_out = rrect(cq.Workplane("XZ").workplane(offset=in_b).center(SPK_CX, SPK_CZ), 37.2, 33.6, 2.5, 14.5)
    spk_in = cq.Workplane("XZ").workplane(offset=in_b + 0.3).center(SPK_CX, SPK_CZ).rect(33.2, 29.6).extrude(15.0)
    shell = shell.union(spk_out.cut(spk_in))
    for ix in range(-2, 3):
        for iz in range(-1, 2):
            sg = cq.Workplane("XZ").workplane(offset=-REAR_D - 1.0).center(SPK_CX + ix * 6.0, SPK_CZ + iz * 6.0).circle(1.8).extrude(8.0)
            shell = shell.cut(sg)

    # 2. 左上区：170 孔微型免焊面包板定位框（35.5 x 47.5 mm，围框高 5.5mm，自带背胶撕开直接贴死！）
    bb_out = rrect(cq.Workplane("XZ").workplane(offset=in_b).center(BB_CX, BB_CZ), BB_SLOT_W + 3.6, BB_SLOT_H + 3.6, 2.0, 5.5)
    bb_in = cq.Workplane("XZ").workplane(offset=in_b + 0.2).center(BB_CX, BB_CZ).rect(BB_SLOT_W, BB_SLOT_H).extrude(6.0)
    shell = shell.union(bb_out.cut(bb_in))

    # 3. 右中区：ESP32-S3-DevKitC-1 N16R8 裸板竖置纯免焊卡槽（66.0 x 29.5 mm，Type-C 朝下 -Z！）
    #    四周 4 个角 L 形限位挡墙（高 8.5mm，中间大开口绝不挡 44P 排针）+ 底部 4 个 4.5mm 托台（避让背面屏蔽罩与 Type-C）
    #    外加左右 2 对扎带穿线桥（配 1 根普通尼龙扎带勒紧，零螺丝零焊锡稳如泰山！）
    esp_rim = rrect(cq.Workplane("XZ").workplane(offset=in_b).center(ESP_CX, ESP_CZ), ESP_SLOT_W + 4.0, ESP_SLOT_H + 4.0, 2.0, 8.5)
    esp_in = cq.Workplane("XZ").workplane(offset=in_b + 0.2).center(ESP_CX, ESP_CZ).rect(ESP_SLOT_W, ESP_SLOT_H).extrude(9.5)
    # 底部 USB Type-C 通道豁口（宽 22mm 彻底让开两个 Type-C 口！）+ 左右中部排针豁口（高 44mm）
    esp_usb_cut = cq.Workplane("XZ").workplane(offset=in_b + 0.2).center(ESP_CX, ESP_CZ - ESP_SLOT_H / 2.0 - 1.0).rect(22.0, 6.0).extrude(9.5)
    esp_side_cut = cq.Workplane("XZ").workplane(offset=in_b + 0.2).center(ESP_CX, ESP_CZ).rect(ESP_SLOT_W + 6.0, 44.0).extrude(9.5)
    shell = shell.union(esp_rim.cut(esp_in).cut(esp_usb_cut).cut(esp_side_cut))
    # 4 颗角部 4.5mm 高托台（严格托住 PCB 最外侧四角边缘 ±10.6~±14.4mm，彻底避让中部 20mm 宽屏蔽罩与 Type-C！）
    for dx in (-12.5, 12.5):
        for dz in (-29.5, 29.5):
            pad = cq.Workplane("XZ").workplane(offset=in_b).center(ESP_CX + dx, ESP_CZ + dz).rect(3.8, 5.5).extrude(ESP_PAD_H)
            shell = shell.union(pad)
    # 2 组尼龙扎带限位耳（位于 ESP32 中部左右两侧，扎带穿过两耳兜住板身！）
    for sx in (ESP_CX - ESP_SLOT_W / 2.0 - 3.0, ESP_CX + ESP_SLOT_W / 2.0 + 3.0):
        ear_b = cq.Workplane("XZ").workplane(offset=in_b).center(sx, ESP_CZ).rect(4.2, 8.0).extrude(6.5)
        ear_hole = cq.Workplane("XY").workplane(offset=ESP_CZ - 2.2).center(sx, REAR_D - WALL - 3.6).rect(5.5, 2.6).extrude(4.4)
        shell = shell.union(ear_b.cut(ear_hole))

    # 4. 顶部单排散热槽（Z=+48.5，完全避开面包板与 ESP32 上沿）+ 右下直出 Type-C 供电口（正对 ESP32 Type-C！）
    vent = cq.Workplane("XZ").workplane(offset=-REAR_D - 1.0).center(0, 48.5).slot2D(40.0, 2.8).extrude(8.0)
    shell = shell.cut(vent)
    c_cut = cq.Workplane("XZ").workplane(offset=-REAR_D - 1.0).center(TYPEC_CX, TYPEC_CZ).slot2D(16.0, 9.0).extrude(10.0)
    shell = shell.cut(c_cut)

    # 5. 四角深沉头螺丝筒（法兰厚 8.7mm -> 标准 M3x16 直入前壳铜螺母 7.3mm！）
    for bx in (-CORNER_BX, CORNER_BX):
        for bz in (-CORNER_BZ, CORNER_BZ):
            pil = cq.Workplane("XZ").workplane(offset=in_b).center(bx, bz).circle(5.2).extrude(REAR_D - WALL - 0.3)
            thr = cq.Workplane("XZ").workplane(offset=-REAR_D - 1.0).center(bx, bz).circle(1.75).extrude(REAR_D + 2.0)
            cbo = cq.Workplane("XZ").workplane(offset=-REAR_D - 0.5).center(bx, bz).circle(3.4).extrude(31.5)
            shell = shell.union(pil).cut(thr).cut(cbo)

    n_wire = cq.Workplane("XY").workplane(offset=-BODY_H / 2.0 - 1.0).center(0, 3.0).circle(6.5).extrude(8.0)
    shell = shell.cut(n_wire)
    return shell


def build_base_pebble():
    """03_Base_Pebble: [方案1] 114x94 悬浮 360° 光环底座 + 前置隐藏 ESP32-C3 SuperMini 蓝牙指环微网关槽！"""
    base = rrect(cq.Workplane("XY"), BASE_W, BASE_D, 40.0, BASE_H)
    base = base.faces(">Z").edges().fillet(6.5)

    # 1. 底缘 360° 内收 4.5mm x 高 4.0mm 悬浮阴影光环槽（贴 3~4mm 极窄 5V WS2812B 软灯带，灯珠朝下隐藏发光！）
    halo_step_out = rrect(cq.Workplane("XY").workplane(offset=-0.2), BASE_W + 2.0, BASE_D + 2.0, 41.0, 4.2)
    halo_step_in = rrect(cq.Workplane("XY").workplane(offset=-0.4), BASE_W - 9.0, BASE_D - 9.0, 35.5, 4.8)
    base = base.cut(halo_step_out.cut(halo_step_in))

    # 2. 底部配重与 ESP32-C3 蓝牙网关腔 + 底盖止口
    cav = rrect(cq.Workplane("XY").workplane(offset=-0.2), BASE_W - 22.0, BASE_D - 22.0, 29.0, BASE_H - BASE_ROOF_T + 0.2)
    bot_step = rrect(cq.Workplane("XY").workplane(offset=-0.2), BASE_W - 15.0, BASE_D - 15.0, 32.5, 2.4)
    base = base.cut(cav).cut(bot_step)

    # 3. 4.4mm 倾斜顶板空心颈托（宽 60x40，-15° 同轴双螺孔 + Ø13mm 走线孔）
    neck_out = rrect(cq.Workplane("XY").workplane(offset=BASE_H - 3.0).center(0, NECK_Y), 60.0, 40.0, 14.0, 24.0)
    tilt_top = (
        cq.Workplane("XY")
        .workplane(offset=NECK_TOP_Z - 0.05)
        .center(0, NECK_Y)
        .transformed(rotate=(-TILT_DEG, 0, 0))
        .rect(145.0, 145.0)
        .extrude(40.0)
    )
    base = base.union(neck_out.cut(tilt_top))

    neck_hollow = (
        cq.Workplane("XY")
        .workplane(offset=NECK_TOP_Z - 4.55)
        .center(0, NECK_Y)
        .transformed(rotate=(-TILT_DEG, 0, 0))
        .sketch().rect(48.0, 26.0).vertices().fillet(4.5).finalize()
        .extrude(-25.0)
    )
    base = base.cut(neck_hollow)

    tilted_wp = (
        cq.Workplane("XY")
        .workplane(offset=NECK_TOP_Z)
        .center(0, NECK_Y)
        .transformed(rotate=(-TILT_DEG, 0, 0))
    )
    base = base.cut(tilted_wp.center(0, -3.0).circle(6.5).extrude(-15.0))
    for nx in (-18.0, 18.0):
        base = base.cut(tilted_wp.center(nx, -7.0).circle(1.85).extrude(-15.0))

    # 4. 前置隐藏 ESP32-C3 SuperMini 卡槽（挂在底腔顶面 Z=15.5 向下伸 5.0mm -> Z∈[10.5, 15.5]）
    #    陶瓷 BLE 天线朝前 -Y，后沿留 14mm 开口给 5V/GND 杜邦线直穿颈托上主板面包板，完全免焊！
    c3_roof_z = BASE_H - BASE_ROOF_T  # Z = 15.5
    c3_out = rrect(cq.Workplane("XY").workplane(offset=c3_roof_z).center(C3_CX, C3_CY), C3_SLOT_W + 3.6, C3_SLOT_D + 3.6, 1.8, -5.0)
    c3_in = cq.Workplane("XY").workplane(offset=c3_roof_z + 0.2).center(C3_CX, C3_CY).rect(C3_SLOT_W, C3_SLOT_D).extrude(-5.6)
    c3_wire_cut = cq.Workplane("XY").workplane(offset=c3_roof_z + 0.2).center(C3_CX, C3_CY + C3_SLOT_D / 2.0 + 1.0).rect(16.0, 5.0).extrude(-5.6)
    base = base.union(c3_out.cut(c3_in).cut(c3_wire_cut))

    # 5. 光环灯带穿线小缺口（后沿连通外圈 360° 光环槽，3 根灯带线完全隐藏！）
    led_wire = cq.Workplane("XY").workplane(offset=2.5).center(0, BASE_D / 2.0 - 7.5).rect(6.0, 12.0).extrude(3.0)
    base = base.cut(led_wire)

    # 6. 底盖 4 颗 M3 冷粘铜螺母柱（±36, ±27）
    for bx in (-36.0, 36.0):
        for by in (-27.0, 27.0):
            bb = cq.Workplane("XY").workplane(offset=c3_roof_z).center(bx, by).circle(4.6).extrude(-(c3_roof_z - 2.2))
            bh = cq.Workplane("XY").workplane(offset=2.0).center(bx, by).circle(M3_NUT_HOLE_R).extrude(7.5)
            base = base.union(bb).cut(bh)

    return base


def build_base_bottom_plate():
    """05_Base_Bottom_Plate: 紧凑底盖（4颗M3x6沉头 + 4颗Ø12防滑脚垫沉槽）"""
    plate = rrect(cq.Workplane("XY"), BASE_W - 15.6, BASE_D - 15.6, 32.2, 2.0)
    for bx in (-36.0, 36.0):
        for by in (-27.0, 27.0):
            th = cq.Workplane("XY").workplane(offset=-0.5).center(bx, by).circle(1.75).extrude(3.0)
            cs = cq.Workplane("XY").workplane(offset=-0.1).center(bx, by).circle(3.3).extrude(1.1)
            plate = plate.cut(th).cut(cs)
    for fx in (-22.0, 22.0):
        for fy in (-30.0, 30.0):
            pad = cq.Workplane("XY").workplane(offset=-0.1).center(fx, fy).circle(6.2).extrude(0.9)
            plate = plate.cut(pad)
    return plate


def build_front_visor():
    """04_Front_Visor_Acrylic: 100x84x1.5mm 零开孔无缝全景钢琴黑亚克力面罩"""
    return rrect(cq.Workplane("XZ").workplane(offset=FRONT_D + 0.35), VISOR_W, VISOR_H, VISOR_R, -VISOR_T)


def run_38_point_v51_audit(parts, body_loc):
    front = parts["front"].val()
    rear = parts["rear"].val()
    base = parts["base"].val()
    visor = parts["visor"].val()
    bot = parts["bot"].val()

    issues = []
    def chk(num, name, cond, detail):
        st = "PASS" if cond else "FAIL"
        print(f"  [{st}] {num:02d}. {name:40s} | {detail}")
        if not cond:
            issues.append(f"{num:02d}. {name}: {detail}")

    print("\n=================================================================================")
    print("  38-POINT ZERO-MERCY DIGITAL-TWIN AUDIT (V5.1 SOLDERLESS + DUAL-CHIP ESP32-C3)")
    print("=================================================================================")

    in_y = FRONT_D - WALL
    in_b = -(REAR_D - WALL)

    # 01-02: Corner M3 pillars on flat back & inside inner wall
    r_dist = math.hypot(CORNER_BX - (BODY_W/2 - CORNER_R), CORNER_BZ - (BODY_H/2 - CORNER_R))
    chk(1, "Rear M3 counterbore on flat back", r_dist + 3.4 <= (CORNER_R - EDGE_R),
        f"dist+R={r_dist+3.4:.2f}mm <= flat_limit={CORNER_R-EDGE_R:.1f}mm")
    chk(2, "Front M3 boss inside inner wall", r_dist + 4.8 <= (CORNER_R - WALL),
        f"dist+R={r_dist+4.8:.2f}mm <= inner_R={CORNER_R-WALL:.2f}mm")

    # 03-07: EXACT Virtual 2.8" PCBA (81.2x51, BL 69.2x50x2.6, 8-pin header, 4x Ø3.0 holes, AA)
    lcd_bl = cq.Workplane("XZ").workplane(offset=in_y - 0.1).center(SCR_PCBA_CX, SCR_Z).rect(69.2, 50.0).extrude(-2.6).val()
    lcd_pcb = cq.Workplane("XZ").workplane(offset=in_y - SCR_STANDOFF_H - 0.05).center(SCR_PCBA_CX, SCR_Z).rect(81.2, 51.0).extrude(-1.2).val()
    lcd_pins = cq.Workplane("XZ").workplane(offset=in_y - SCR_STANDOFF_H - 1.25).center(35.4, SCR_Z).rect(3.0, 21.0).extrude(-7.5).val()
    chk(3, "Virtual 2.8\" LCD BL(69.2x50x2.6)", lcd_bl.intersect(front).Volume() < 1e-3, f"ov={lcd_bl.intersect(front).Volume():.4f}mm^3")
    chk(4, "Virtual 2.8\" PCBA(81.2x51x1.2)", lcd_pcb.intersect(front).Volume() < 1e-3, f"ov={lcd_pcb.intersect(front).Volume():.4f}mm^3")
    chk(5, "Virtual 2.8\" 8-pin header(11.3mm)", lcd_pins.intersect(front).Volume() < 1e-3 and lcd_pins.intersect(rear).Volume() < 1e-3,
        f"front={lcd_pins.intersect(front).Volume():.4f}, rear={lcd_pins.intersect(rear).Volume():.4f}")

    scr_holes_ok = all(
        front.isInside(cq.Vector(sx + 2.0, -(in_y - 1.5), sz), 1e-3)
        and not front.isInside(cq.Vector(sx, -(in_y - 1.5), sz), 1e-3)
        and front.isInside(cq.Vector(sx, -(FRONT_D - 1.5), sz), 1e-3)
        for sx in (SCR_HOLE_XL, SCR_HOLE_XR) for sz in (SCR_Z - SCR_HOLE_DZ, SCR_Z + SCR_HOLE_DZ)
    )
    chk(6, "4x PCBA Ø3.0 holes coaxial & safe", scr_holes_ok, "75.2x45.0mm exact pitch, no front breakthrough")
    aa_blk = sum(1 for ax in (-28.6, 0, 28.6) for az in (SCR_Z-21.4, SCR_Z, SCR_Z+21.4) if front.isInside(cq.Vector(ax, -(FRONT_D-1.5), az), 1e-4))
    chk(7, "LCD AA (57.6x43.2) centered & clear", aa_blk == 0, f"blocked={aa_blk}, center=(0.00, +{SCR_Z})")

    # 08-10: Dual-Compatible Virtual 24G Radars: LD2410C-P (22x16) AND LD2412 (28x11) + 1.40mm Radome
    rad_2410c = cq.Workplane("XZ").workplane(offset=in_y - 0.2).center(0, RADAR_Z).rect(22.0, 16.0).extrude(-6.0).val()
    rad_2412  = cq.Workplane("XZ").workplane(offset=in_y - 0.2).center(0, RADAR_Z).rect(28.0, 11.0).extrude(-6.0).val()
    chk(8,  "Virtual LD2410C-P(22x16) 0 collision", rad_2410c.intersect(front).Volume() < 1e-3 and rad_2410c.intersect(lcd_pcb).Volume() < 1e-3,
        f"shell={rad_2410c.intersect(front).Volume():.4f}, lcd={rad_2410c.intersect(lcd_pcb).Volume():.4f}")
    chk(9,  "Virtual LD2412 (28x11) 0 collision", rad_2412.intersect(front).Volume() < 1e-3 and rad_2412.intersect(lcd_pcb).Volume() < 1e-3,
        f"shell={rad_2412.intersect(front).Volume():.4f}, lcd={rad_2412.intersect(lcd_pcb).Volume():.4f}")
    rad_pts = [iy/10.0 for iy in range(-400, -330) if front.isInside(cq.Vector(0, iy/10.0, RADAR_Z), 1e-4)]
    rad_t = (max(rad_pts) - min(rad_pts)) if rad_pts else 0.0
    chk(10, "24GHz Radome wall == 1.40mm", 1.25 <= rad_t <= 1.65, f"thickness={rad_t:.2f}mm (seamless visor!)")

    # 11-12: Virtual Luxiaoban Audio Board (24x13x5mm, mic at left end -> centered X=+8.5) vs Shell & LCD
    audio = cq.Workplane("XY").workplane(offset=BODY_H/2 - WALL - 2.0).center(8.5, -18.0).rect(24.0, 13.0).extrude(-5.0).val()
    chk(11, "Virtual Luxiaoban 24x13 Audio vs Shell", audio.intersect(front).Volume() < 1e-3, f"ov={audio.intersect(front).Volume():.4f}mm^3")
    chk(12, "Virtual Audio 24x13 vs 2.8\" PCBA", audio.intersect(lcd_pcb).Volume() < 1e-3, f"ov={audio.intersect(lcd_pcb).Volume():.4f}mm^3")

    # 13-14: Virtual 3W Speaker (31x28x14 at bottom-left) + anti-howling distance to top mic >= 75mm
    spk = cq.Workplane("XZ").workplane(offset=in_b + 0.4).center(SPK_CX, SPK_CZ).rect(31.0, 28.0).extrude(14.0).val()
    chk(13, "Virtual 3W Speaker vs Rear Shell", spk.intersect(rear).Volume() < 1e-3, f"ov={spk.intersect(rear).Volume():.4f}mm^3")
    mic_spk_dist = math.hypot(SPK_CX - 0.0, SPK_CZ - (BODY_H/2 - WALL))
    chk(14, "Speaker-to-TopMic distance >= 75mm", mic_spk_dist >= 75.0, f"dist={mic_spk_dist:.1f}mm (anti-howling)")

    # 15-17: Virtual 170-Hole Mini Solderless Breadboard (35x47x8.5 + 16mm Dupont wires = 24.5mm)
    bb_body = cq.Workplane("XZ").workplane(offset=in_b + 0.3).center(BB_CX, BB_CZ).rect(35.0, 47.0).extrude(8.5).val()
    bb_wires = cq.Workplane("XZ").workplane(offset=in_b + 8.8).center(BB_CX, BB_CZ).rect(33.0, 45.0).extrude(16.0).val()
    chk(15, "Virtual 170-hole Breadboard vs Rear", bb_body.intersect(rear).Volume() < 1e-3, f"ov={bb_body.intersect(rear).Volume():.4f}mm^3")
    chk(16, "Virtual Breadboard vs Speaker", bb_body.intersect(spk).Volume() < 1e-3, f"ov={bb_body.intersect(spk).Volume():.4f}mm^3")
    chk(17, "Virtual Breadboard+Dupont vs Front/LCD",
        bb_wires.intersect(front).Volume() < 1e-3 and bb_wires.intersect(lcd_pcb).Volume() < 1e-3,
        f"front={bb_wires.intersect(front).Volume():.4f}, lcd={bb_wires.intersect(lcd_pcb).Volume():.4f}")

    # 18-22: Virtual Bare ESP32-S3-N16R8 (28x64x22mm w/ Dupont plugs on 4.5mm pads) + Straight Type-C Plug (22mm!)
    esp_pcb = cq.Workplane("XZ").workplane(offset=in_b + ESP_PAD_H + 0.1).center(ESP_CX, ESP_CZ).rect(28.0, 64.0).extrude(22.0).val()
    esp_shield = cq.Workplane("XZ").workplane(offset=in_b + 1.0).center(ESP_CX, ESP_CZ).rect(20.0, 56.0).extrude(3.3).val()
    usb_plug_in = cq.Workplane("XZ").workplane(offset=in_b + 1.5).center(ESP_CX, ESP_CZ - 32.0 - 11.0).rect(12.0, 21.0).extrude(8.0).val()
    chk(18, "Virtual Bare ESP32-S3+Dupont vs Rear", esp_pcb.intersect(rear).Volume() < 1e-3, f"ov={esp_pcb.intersect(rear).Volume():.4f}mm^3")
    chk(19, "Virtual ESP32-S3 Back Shield(3.2mm)", esp_shield.intersect(rear).Volume() < 1e-3, f"ov={esp_shield.intersect(rear).Volume():.4f}mm^3")
    chk(20, "Virtual ESP32-S3 vs Breadboard/Speaker",
        esp_pcb.intersect(bb_body).Volume() < 1e-3 and esp_pcb.intersect(spk).Volume() < 1e-3,
        f"bb={esp_pcb.intersect(bb_body).Volume():.4f}, spk={esp_pcb.intersect(spk).Volume():.4f}")
    chk(21, "Virtual ESP32-S3+Dupont vs Front/LCD",
        esp_pcb.intersect(front).Volume() < 1e-3 and esp_pcb.intersect(lcd_pcb).Volume() < 1e-3 and esp_pcb.intersect(lcd_pins).Volume() < 1e-3,
        f"front={esp_pcb.intersect(front).Volume():.4f}, pins={esp_pcb.intersect(lcd_pins).Volume():.4f}")
    chk(22, "Virtual Straight Type-C Plug(21mm) clear",
        usb_plug_in.intersect(rear).Volume() < 1e-3 and usb_plug_in.intersect(spk).Volume() < 1e-3,
        f"rear={usb_plug_in.intersect(rear).Volume():.4f}, spk={usb_plug_in.intersect(spk).Volume():.4f} (30.4mm drop!)")

    # 23-25: Virtual ESP32-C3 SuperMini (22.5x18x9mm) + Rear 100g Counterweight inside Base Cavity!
    c3_roof_z = BASE_H - BASE_ROOF_T
    c3_mod = cq.Workplane("XY").workplane(offset=c3_roof_z - 0.3).center(C3_CX, C3_CY).rect(22.5, 18.0).extrude(-11.0).val()
    weight_blk = cq.Workplane("XY").workplane(offset=2.3).center(0.0, WEIGHT_CY).rect(46.0, 16.0).extrude(8.0).val()
    chk(23, "Virtual ESP32-C3 SuperMini vs Base/Bot",
        c3_mod.intersect(base).Volume() < 1e-3 and c3_mod.intersect(bot).Volume() < 1e-3,
        f"base={c3_mod.intersect(base).Volume():.4f}, bot={c3_mod.intersect(bot).Volume():.4f}")
    chk(24, "Virtual 100g Weight vs Base/Bot/C3",
        weight_blk.intersect(base).Volume() < 1e-3 and weight_blk.intersect(bot).Volume() < 1e-3 and weight_blk.intersect(c3_mod).Volume() < 1e-3,
        f"base={weight_blk.intersect(base).Volume():.4f}, c3={weight_blk.intersect(c3_mod).Volume():.4f}")
    c3_weight_gap = (WEIGHT_CY - 8.0) - (C3_CY + 9.0)
    chk(25, "ESP32-C3 BLE Antenna-to-Weight >= 25mm", c3_weight_gap >= 25.0, f"rf_gap={c3_weight_gap:.1f}mm (front clear!)")

    # 26-27: Base Neck roof >= 4.0mm + Coaxial -15 deg M3x12 + Ø8mm tool clear
    neck_pts = [iz/10.0 for iz in range(180, 320) if base.isInside(cq.Vector(14, 4, iz/10.0), 1e-4)]
    neck_t = (max(neck_pts) - min(neck_pts)) if neck_pts else 0.0
    chk(26, "Base Neck tilted roof >= 4.0mm", neck_t >= 4.0, f"thickness={neck_t:.2f}mm (M3x12 engages {12-neck_t:.1f}mm)")
    neck_ok = True
    for nx in (-18.0, 18.0):
        p_mid = cq.Vertex.makeVertex(nx, -7.0, -BODY_H/2 - 2.0).moved(body_loc).Center()
        p_nut = cq.Vertex.makeVertex(nx, -7.0, -BODY_H/2 + 4.0).moved(body_loc).Center()
        p_wal = cq.Vertex.makeVertex(nx + 2.5, -7.0, -BODY_H/2 - 2.2).moved(body_loc).Center()
        t_cyl = (
            cq.Workplane("XY").workplane(offset=NECK_TOP_Z - 4.7).center(0, NECK_Y)
            .transformed(rotate=(-TILT_DEG, 0, 0)).center(nx, -7.0).circle(4.0).extrude(-20.0).val()
        )
        if not (not base.isInside(p_mid, 1e-3) and not front.moved(body_loc).isInside(p_nut, 1e-3)
                and base.isInside(p_wal, 1e-3) and t_cyl.intersect(base).Volume() < 1e-2):
            neck_ok = False
    chk(27, "Neck 2x M3x12 coaxial + Ø8mm tool", neck_ok, "Aligned -15 deg + solid flange + washer/key clear")

    # 28-29: Rear M3x16 flange + Ø6mm Allen key access
    fl_pts = [iy/10.0 for iy in range(0, 400) if rear.isInside(cq.Vector(CORNER_BX + 2.5, iy/10.0, CORNER_BZ), 1e-4)]
    fl_t = (max(fl_pts) - min(fl_pts)) if fl_pts else 0.0
    chk(28, "Rear M3x16 flange thickness 7-10mm", 7.0 <= fl_t <= 10.0, f"flange={fl_t:.2f}mm (M3x16 engages {16-fl_t:.1f}mm)")
    tool_ok = all(
        cq.Workplane("XZ").workplane(offset=-41.0).center(bx, bz).circle(3.0).extrude(31.2).val().intersect(rear).Volume() < 1e-2
        for bx in (-CORNER_BX, CORNER_BX) for bz in (-CORNER_BZ, CORNER_BZ)
    )
    chk(29, "Rear 4x M3x16 Allen wrench access", tool_ok, "Ø6.0mm clear down to Y=9.5mm")

    # 30-31: Base 4 M3 bosses + 360 Halo ring recess
    b4_ok = all(
        base.isInside(cq.Vector(bx + 3.2, by, 5.0), 1e-3) and not base.isInside(cq.Vector(bx, by, 5.0), 1e-3)
        and not bot.isInside(cq.Vector(bx, by, 1.0), 1e-3)
        for bx in (-36, 36) for by in (-27, 27)
    )
    chk(30, "Base 4x M3x6 bottom bosses aligned", b4_ok, "Hollow Ø4.65 cold-bond holes + bottom plate aligned")
    halo_ok = not base.isInside(cq.Vector(BASE_W/2 - 2.0, 0, 2.0), 1e-3) and base.isInside(cq.Vector(BASE_W/2 - 2.0, 0, 6.0), 1e-3)
    chk(31, "Base 360° bottom halo LED channel", halo_ok, "4.5x4.0mm undercut ambient diffuser ring")

    # 32-34: Front M3 boss wall + Seamless Visor coverage + micro-proud
    chk(32, "Front M3 nut boss wall >= 2.2mm", (4.8 - M3_NUT_HOLE_R) >= 2.2, f"wall={4.8-M3_NUT_HOLE_R:.2f}mm")
    proud = abs(visor.BoundingBox().ymin) - FRONT_D
    v_cov = (VISOR_H / 2.0) >= (abs(RADAR_Z) + RADAR_H / 2.0)
    chk(33, "Seamless Visor covers LCD+24G Radar", v_cov, f"visor_halfH={VISOR_H/2:.1f}mm >= radar_bot={abs(RADAR_Z)+RADAR_H/2:.1f}mm")
    chk(34, "Seamless Visor micro-proud <= 0.40mm", 0.0 <= proud <= 0.40, f"recessed=1.2mm, proud={proud:.2f}mm, ZERO holes!")

    # 35-38: Neck wire tunnel + Rear Type-C exit slot + SLA Lip + Mute button + All 5 SolidWorks pairs 0.000mm^3
    w_mid = cq.Vertex.makeVertex(0, -3.0, -BODY_H/2 - 2.0).moved(body_loc).Center()
    w_top = cq.Vertex.makeVertex(0, -3.0, -BODY_H/2 + 1.0).moved(body_loc).Center()
    chk(35, "Base-to-Body 5-wire tunnel open", not base.isInside(w_mid, 1e-3) and not front.moved(body_loc).isInside(w_top, 1e-3),
        "Ø13mm route for 3x WS2812 + 2x ESP32-C3 wires")
    tc_plug = cq.Workplane("XZ").workplane(offset=-REAR_D - 2.0).center(TYPEC_CX, TYPEC_CZ).rect(12.5, 7.0).extrude(10.0).val()
    chk(36, "Rear Type-C exit slot passes clean", tc_plug.intersect(rear).Volume() < 1e-3, f"ov={tc_plug.intersect(rear).Volume():.4f}mm^3 (aligned X=+17.5)")

    lip_pts = [ix/10.0 for ix in range(600, 680) if front.isInside(cq.Vector(ix/10.0, 0.8, 0.0), 1e-4)]
    lip_t = (max(lip_pts) - min(lip_pts)) if lip_pts else 0.0
    mute_body = cq.Workplane("XY").workplane(offset=BODY_H/2 - WALL - 0.3).center(28.0, -9.0).circle(5.0).extrude(-9.0).val()
    chk(37, "SLA Lip>=1.1mm & Mute Button clear",
        lip_t >= 1.1 and mute_body.intersect(front).Volume() < 1e-3 and mute_body.intersect(audio).Volume() < 1e-3 and mute_body.intersect(lcd_pcb).Volume() < 1e-3,
        f"lip={lip_t:.2f}mm, mute_ov={mute_body.intersect(audio).Volume():.4f}mm^3")

    sh = {"front": front.moved(body_loc), "rear": rear.moved(body_loc), "visor": visor.moved(body_loc), "base": base, "bot": bot}
    max_ov = max(sh[a].intersect(sh[b]).Volume() for a, b in [("front","rear"),("front","visor"),("front","base"),("rear","base"),("base","bot")])
    chk(38, "All 5 SolidWorks pairs 0.000 mm^3", max_ov < 1e-3, f"max_overlap={max_ov:.4f}mm^3")

    print("=================================================================================")
    print(f"V5.1 FINAL AUDIT RESULT: {38 - len(issues)} / 38 PASSED | TOTAL DEFECTS = {len(issues)}")
    for idx, iss in enumerate(issues, 1):
        print(f"  [!] DEFECT #{idx}: {iss}")
    assert len(issues) == 0, f"Found {len(issues)} defects!"


def main():
    print("Building V5.1 FINAL (100% Solderless Rear + Dual-Chip ESP32-C3 Base Gateway)...")
    front = build_front_shell()
    rear = build_rear_shell()
    base = build_base_pebble()
    bot = build_base_bottom_plate()
    visor = build_front_visor()

    body_loc = cq.Location(cq.Vector(0, BODY_CENTER_Y, BODY_CENTER_Z), cq.Vector(1, 0, 0), -TILT_DEG)

    exports = [
        ("01_Front_Shell", front),
        ("02_Rear_Shell", rear),
        ("03_Base_Pebble", base),
        ("04_Front_Visor_Acrylic", visor),
        ("05_Base_Bottom_Plate", bot),
    ]
    for name, part in exports:
        cq.exporters.export(part, str(OUT_DIR / f"{name}.step"))
        cq.exporters.export(part, str(OUT_DIR / f"{name}.stl"), tolerance=0.05)
        vol_cm3 = part.val().Volume() / 1000.0
        bb = part.val().BoundingBox()
        print(f"  {name:24s}: {bb.xlen:5.1f} x {bb.ylen:5.1f} x {bb.zlen:5.1f} mm | {vol_cm3:5.1f} cm^3 (~{vol_cm3*1.15:5.1f} g)")

    assy = cq.Assembly(name="Lingshu_Zhihu_Desktop_Robot_V5_1_FINAL")
    assy.add(base,  name="03_Base_Pebble",         color=cq.Color(0.46, 0.60, 0.68, 1.0))
    assy.add(bot,   name="05_Base_Bottom_Plate",   color=cq.Color(0.36, 0.43, 0.50, 1.0))
    assy.add(front, name="01_Front_Shell",         loc=body_loc, color=cq.Color(0.96, 0.93, 0.88, 1.0))
    assy.add(rear,  name="02_Rear_Shell",          loc=body_loc, color=cq.Color(0.91, 0.88, 0.82, 1.0))
    assy.add(visor, name="04_Front_Visor_Acrylic", loc=body_loc, color=cq.Color(0.09, 0.12, 0.18, 0.95))

    assy_path = OUT_DIR / "Lingshu_Desktop_Robot_Assembly.step"
    assy.export(str(assy_path))
    print(f"Saved V5.1 Assembly STEP: {assy_path} ({assy_path.stat().st_size} bytes)")

    run_38_point_v51_audit({"front": front, "rear": rear, "base": base, "bot": bot, "visor": visor}, body_loc)


if __name__ == "__main__":
    main()
