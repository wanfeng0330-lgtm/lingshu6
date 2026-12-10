# 灵枢智护（Lingshu Care · V5.3）
### 面向居家康养的无感感知桌面陪伴机器人（全栈软件 · ESP32 固件 · 3D 结构 CAD · 免焊硬件接线）

> **双芯片极简免焊桌面终端** × **ESP32-C3 独立 QRing 指环蓝牙微网关** × **21 套极光萌眼动画** × **RASC 2.0 确定性安全护栏** × **仿 `xiaozhi.me` 全私有化本地智控台**

<p align="center">
  <img src="hardware_desktop_robot_sw/DFM_6View_Inspection_V5_1.png" width="48%" alt="V5.1 桌面机器人 SolidWorks 结构六视图"/>
  <img src="hardware_desktop_robot_sw/wiring_schematic_V5_1_solderless.png" width="48%" alt="V5.1 纯免焊面包板与双芯片接线全图"/>
</p>

---

## 一、核心亮点（V5.3 全栈闭环）

- **双芯片极简免焊桌面终端（零摄像头隐私保护）**
  - **主控对话与视觉屏显终端（`ESP32-S3-DevKitC-1 N16R8`）**：2.8 寸 IPS SPI 横屏（`320×240` ST7789）、**21 套黑曜石赛博光韵动态眼「Lingshu Aura Eyes」GIF**、自研中文唤醒词 **「小灵小灵」**（MultiNet7）、**6 线 Simplex 音频**（ICS43434 硅麦 + MAX98357A 功放）、**HLK-LD2410C 24GHz 毫米波存在雷达**、底座 360° **18 颗 WS2812B** 柔和氛围光环。
  - **独立指环蓝牙微网关（`ESP32-C3 SuperMini`）**：内置于鹅卵石底座，彻底摆脱电脑系统蓝牙（杜绝鼠标准星漂移与标签页误触），支持 HTTP `:80` 与三通道 BLE 采集。
- **QRing (`R08` / Colmi R02 协议) 全功能健康与纯电容触控**
  - **上电自动校时与离线自记**：联网 NTP 校准北京时间并下发 `0x01` 校准指环 RTC，自动开启 `0x16`（每 30 分钟离线心率）与 `0x2C`（离线血氧），关闭 `0x02 0x06` 出厂摇一摇拍照误触。
  - **Flash 历史缓存全量拉取与 24h 看板**：完整解析 `0x15`（24h 心率）、`0x43`（24h 步数/热量/距离）、`DE5BF728` BigData `BC 27`（睡眠分期）与 `BC 2A`（49 字节血氧历史），在智控台渲染**仿 QRing App 24 小时全天健康看板**。
  - **三态蓝牙共存切换**：支持 **`Stay`**（居家常连秒级响应触控报警）、**`Burst`**（每 30 分钟短连 15 秒同步后释放，手机 QRing App 随时秒连）、**`Release 60s`**（一键让渡 60 秒给手机查看）。
  - **纯电容触控闭环**：解析 `0x1812` BLE HID Mouse Report 并吞掉 `Col02` 摇手腕多媒体键，实现 **5.5 秒连击三下紧急呼救**、**上滑调高热敷目标温度**、**下滑降温或消警**。
- **待命态毫秒级 UDP `9002` 唤醒播报闭环**
  - 即使 `ESP32-S3` 处于 `idle` 待命熄屏状态（WebSocket 已断开），当指环三击呼救、RASC 红警或推门归家迎宾触发时，`:8002` 中枢向主控发送 **UDP `9002`** 唤醒包，主控瞬间亮屏、切换 `shocked` 动态眼并闪烁红色光环、鸣响警示音并主动拉起 WebSocket；后端 `:8003/api/lingshu/speak` 自动轮询等待 TTS 就绪后语音播报实况，彻底告别待命失声。
- **RASC 2.0 确定性安全护栏**
  - 独立于大模型的纯 Python 确定性规则引擎：血氧 `<90%`、静息心率 `>125` 或 `<45 bpm`、24GHz 雷达 `<80cm` 安全区侵入均触发 **RED** 级联响应（HTTP `409` 硬拦截高危热敷请求，并预留了可选的外部理疗机械臂 `/api/robot/estop` 急停联动接口，本仓库不包含机械臂本体工程）。
- **对标并超越 `xiaozhi.me` 的全私有化本地智控台（`:8002`）**
  - **零重启热更新**：在网页端一键切换 **18 款声线**（15 款 `Qwen3-TTS-Flash` 超拟人普通话/京腔/川渝/沪语/粤语/津腔 + 3 款 `EdgeTTS` 免费声线）、LLM 模型（`QwenFlash` / `Qwen3.8-Flash`）与结构化人设提示词，在线设备免重启秒生效。
  - **本地 5 大开源中医养生知识库 RAG**：BM25 毫秒检索穴位保健、九种体质、耳穴本草与慢病禁忌，支持网页在线上传/编辑。
  - **本地离线 3D-Speaker 声纹识别**：基于 `CAM++` ONNX，支持直接从历史对话录音列表**一键录入声纹**（未知说话人礼貌提示未录入身份）。
  - **自然对话自动记忆抽取 & 确定性直通点歌**：后台异步从对话中提炼过敏史、用药、体质与偏好实时推送智控台；本地曲库支持模糊匹配、防连播重复与意图直通通道，消除小模型口头答应不放歌的幻觉。

---

## 二、系统架构与端口总览

```mermaid
flowchart LR
    subgraph Hardware["硬件感知与交互层"]
        Ring["QRing 智能指环 (R08 / Colmi 协议)"]
        C3["ESP32-C3 SuperMini 微网关 (HTTP :80)"]
        S3["ESP32-S3 桌面终端 (2.8寸屏 / 雷达 / 音频 / 光环)"]
    end

    subgraph Edge["私有化边缘大脑 (本机 LAN)"]
        Hub["灵枢边缘安全中枢 & 本地智控台 (FastAPI :8002)"]
        XZ["深度定制小智语音后端 (WS :8001 / HTTP :8003)"]
    end

    Web["浏览器本地智控台 & 24h 健康看板"]

    Ring -- "BLE 三通道 (HID / UART / BigData)" --> C3
    C3 -- "POST /api/qring/ingest & history_sync" --> Hub
    S3 <-- "Opus 实时语音流 + 表情/光环帧 (WS :8001)" --> XZ
    S3 -- "LD2410C 雷达定时上报 (:8002)" --> Hub
    Hub -- "待命瞬时唤醒 (UDP 9002)" --> S3
    XZ <-- "Context Providers & 声纹/记忆热同步" --> Hub
    Hub -- "TTS 主动播报推流 (:8003/api/lingshu/speak)" --> XZ
    Web <-- "REST API & SSE 实时流" --> Hub
```

| 服务 / 硬件节点 | 目录 | 端口 / 协议 | 核心职责 |
|---|---|---|---|
| **开源小智语音后端** | [`xiaozhi-esp32-server/`](xiaozhi-esp32-server/) | WS `8001` / HTTP `8003` | SileroVAD + SherpaASR + 千问 LLM + Qwen3-TTS / EdgeTTS、直通点歌、7 个原生工具与主动播报 |
| **灵枢边缘中枢与智控台** | [`desktop_robot_edge/lingshu_edge_hub/`](desktop_robot_edge/lingshu_edge_hub/) | HTTP `8002`<br>SSE `/api/events/stream` | RASC 2.0 护栏、QRing SQLite 看板、RAG 知识库、3D-Speaker 声纹、长期记忆、热更新智控台 |
| **桌面机器人主控固件** | [`desktop_robot_edge/firmware_lingshu_v5/`](desktop_robot_edge/firmware_lingshu_v5/) | WS `8001` / UDP `9002` | ST7789 2.8" 屏幕与 21 套 Aura GIF、6 线音频、LD2410C 雷达、WS2812B 底座光环 |
| **指环蓝牙微网关固件** | [`desktop_robot_edge/firmware_qring_c3_gateway/`](desktop_robot_edge/firmware_qring_c3_gateway/) | BLE 4.2 / HTTP `80` | 独立接管 QRing（触控/实时体征/Flash 缓存同步），支持 `Stay` / `Burst` 切换 |
| **3D 结构 CAD 与接线图纸** | [`hardware_desktop_robot_sw/`](hardware_desktop_robot_sw/) | SolidWorks / STEP / STL | 5 件套免焊外壳 3D 模型、DFM 检查图、高清面包板接线图与 BOM 采购清单 |

---

## 三、硬件 BOM、接线规范与供电防坑

完整硬件采购清单、SolidWorks 五件套加工图纸与免焊面包板装配图见 [`hardware_desktop_robot_sw/`](hardware_desktop_robot_sw/)：

- 终极采购与装配手册：[`V5终极封板_硬件清单接线与组装手册.md`](hardware_desktop_robot_sw/V5终极封板_硬件清单接线与组装手册.md)
- 引脚设计与防坑规范：[`V5_详细接线设计与防坑规范.md`](hardware_desktop_robot_sw/V5_详细接线设计与防坑规范.md)
- 3D 加工零件（STEP / STL）：`01_Front_Shell`、`02_Rear_Shell`、`03_Base_Pebble`、`04_Front_Visor_Acrylic`、`05_Base_Bottom_Plate` 及总装 `Lingshu_Desktop_Robot_Assembly.step`

### 1. 主控 `ESP32-S3-DevKitC-1 N16R8` 黄金引脚表（0 冲突，已避开 Octal PSRAM GPIO35-37 与 Strapping）

| 外设模块 | 模块引脚 | ESP32-S3 GPIO | 关键防坑说明 |
|---|---|---|---|
| **2.8" IPS ST7789 横屏** | `CS / MOSI / SCLK / DC / RST / BLK` | `10 / 11 / 12 / 13 / 14 / 21` | `320×240` SPI 40MHz，PWM 背光支持雷达无人息屏 / 靠近渐亮 |
| **音频一体板 (`ICS43434 + MAX98357A`)** | `WS / SCK / SD`（麦）<br>`DIN / BCLK / LRCK`（放） | `4 / 5 / 6`（麦）<br>`7 / 15 / 16`（放） | **6 线 Simplex**；**`VCC` 接 S3 的 `3.3V`**，防止大音量功放过载导致回声啸叫/炸麦 |
| **HLK-LD2410C 24GHz 雷达** | `TX / RX / OUT` | `18 / 17 / 8`（交叉接） | UART `256000 bps`；**`VCC` 接 C3 提供的 `5V` 并两板共地**，防与音频抢电 |
| **WS2812B 氛围光环（18 颗）** | `DIN`（串 `330Ω` 电阻） | `9` | 软件限流 25% 亮度（`<180mA`），防板载稳压器掉电重启 |
| **板载 BOOT 键** | 内置按键 | `0` | 短按唤醒 / 打断对话，长按重新进入配网模式 |

### 2. 底座隐藏网关 `ESP32-C3 SuperMini`

- 仅需 USB 5V 供电接入同一局域网 Wi-Fi，**全程免焊**；板载 `5V / GND` 排针引出独立 5V 电源并与 `ESP32-S3` 共地，稳定驱动 `LD2410C` 雷达与独立 BLE 采集。

---

## 四、快速上手指南

### 第 1 步：复制配置模板（切勿提交含真实密钥的文件）

```powershell
# 1. 边缘中枢环境变量
copy desktop_robot_edge\.env.example desktop_robot_edge\.env

# 2. 私有小智后端配置（复制后填入你的千问平台 API_KEY）
copy xiaozhi-esp32-server\data\.config.yaml.example xiaozhi-esp32-server\data\.config.yaml

# 3. ESP32-C3 指环网关 Wi-Fi 与目标 MAC 配置
copy desktop_robot_edge\firmware_qring_c3_gateway\wifi_secrets.h.example desktop_robot_edge\firmware_qring_c3_gateway\wifi_secrets.h
```

### 第 2 步：准备离线模型与本地曲库

- **语音/声纹模型**：将 `SileroVAD` 与 `sherpa-onnx-sense-voice` 放入 `xiaozhi-esp32-server/models/`；将 `3dspeaker_campplus_zh.onnx` 放入 `desktop_robot_edge/models/voiceprint/`。
- **本地曲库**：将 `.mp3 / .flac / .wav` 歌曲放入 `xiaozhi-esp32-server/music/`（或启动服务后在智控台网页直接上传）。

### 第 3 步：安装依赖并启动双后端

```powershell
# 1. 安装边缘安全中枢依赖
cd desktop_robot_edge
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt

# 2. 安装小智语音后端依赖
cd ..\xiaozhi-esp32-server
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
```

- **Windows 一键启动全套服务**：管理员身份运行一次 `desktop_robot_edge/一键放行8001-8003防火墙端口(右键管理员运行).bat`，随后双击 **`desktop_robot_edge/双击启动_灵枢桌面机器人全套后端.bat`**，自动启动 `:8002` + `:8001/:8003` 并打开本地智控台 `http://127.0.0.1:8002/`。

### 第 4 步：烧录双芯片固件

- **ESP32-S3 主控**：将 [`desktop_robot_edge/firmware_lingshu_v5/`](desktop_robot_edge/firmware_lingshu_v5/) 复制至开源 `78/xiaozhi-esp32` 工程的 `main/boards/lingshu-v5/`，在 `config.h` 中将 `LINGSHU_EDGE_HUB_RADAR_URL` 改为本机局域网 IP，开启 `MultiNet7` 中文唤醒词 **「小灵小灵」** 后 `idf.py build flash`。
- **ESP32-C3 微网关**：在 `wifi_secrets.h` 中填写相同 Wi-Fi、本机 `:8002` 地址与指环 MAC，用 PlatformIO（`desktop_robot_edge/firmware_qring_c3_gateway/platformio.ini`）一键编译烧录。

### 第 5 步：运行全栈自动化验收测试

```powershell
cd desktop_robot_edge
.\.venv\Scripts\python.exe scripts\test_edge_e2e.py
```

---

## 五、目录导航

```text
├── desktop_robot_edge/                # 边缘安全中枢(:8002)、本地智控台、固件源码与 Overlay
│   ├── lingshu_edge_hub/              # FastAPI 中枢（QRing 看板/RASC/RAG/声纹/记忆/UDP唤醒）
│   ├── firmware_lingshu_v5/           # ESP32-S3 板级固件 + 21 套 Aura Eyes GIF 生成器与素材
│   ├── firmware_qring_c3_gateway/     # ESP32-C3 指环 BLE 微网关固件与 wifi_secrets.h.example
│   ├── knowledge_base/                # 5 套开源中文中医养生与穴位食疗 Markdown 知识库
│   ├── xiaozhi_server_overlay/        # 小智后端定制补丁与原生插件包
│   └── scripts/                       # 全栈 E2E 自动化验收与指环调试工具
├── xiaozhi-esp32-server/              # 深度定制小智语音后端(:8001/:8003) + .config.yaml.example
└── hardware_desktop_robot_sw/         # SolidWorks 5 件套 CAD (STEP/STL)、接线全图与 V5 BOM 手册
```

---

## 六、安全与隐私说明

- **非临床诊断声明**：所有中医养生与康养提示仅供参考，遇胸痛、呼吸困难、晕厥等紧急情况请立即拨打 120。
- **零泄密规范**：桌面端无光学摄像头；声纹、记忆与健康历史全部本地存储；真实 `.env`、`wifi_secrets.h`、`.config.yaml`、本地音频及模型权重均已通过 `.gitignore` 严格排除。
