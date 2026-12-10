# 灵枢智护 V5.3 · 开源私有化桌面机器人边缘工程脚手架

本工程采用**「双芯片极简免焊 + 全栈纯 Python 私有化边缘架构」**，彻底摆脱官方云工作台限制，实现：

1. **ESP32-C3 独立指环微网关 + 仿 QRing App 24h 健康看板**：脱离电脑蓝牙彻底杜绝鼠标/标签页劫持；上电 NTP 校准北京时间并开启指环硬件 30 分钟离线自动心率/血氧缓存；完整拉取 `0x15` 24h 心率、`0x43` 步数/热量/距离、`DE5BF728` BigData `BC 27` 睡眠与 `BC 2A` 血氧；支持 `Stay`（常连守护）/ `Burst`（30分短连共享）/ `Release 60s`（临时让渡手机 App）三态共存；纯电容三击报警 + 上滑/下滑控温与消警。
2. **21 套「灵枢极光萌眼」GIF + 待命态 UDP 9002 瞬时唤醒播报**：`ESP32-S3 N16R8` 2.8" IPS ST7789 黑曜石深色主题流畅播放 21 款全彩光韵动态眼，自定义唤醒词「小灵小灵」；即便处于 `idle` 待命态（WebSocket 未建连），指环三击呼救/红警/归家迎宾通过 UDP 9002 毫秒级亮屏闪红、响警示音并主动建连播报。
3. **RASC 2.0 确定性医疗安全护栏**：红/黄/绿三级规则校验（血氧 <90%、静息心率 >125/<45 bpm、24G 雷达 <80cm 防侵入自动联动 `server/` `:8000/api/robot/estop` 急停 + HTTP 409 拦截高危热敷）。
4. **对标并超越 xiaozhi.me 的本地智控台 (`:8002`)**：零重启热切换 18 款方言/超拟人声线（15 款 Qwen3-TTS-Flash + 3 款 EdgeTTS）、结构化人设提示词热更新、5 大本地开源中医养生知识库 RAG、3D-Speaker 离线声纹识别（历史语音一键录入）、自然对话自动抽取长期记忆（SSE 实时推送）及本地音乐库确定性直通点歌。

---

## 一、端口与职责总览（零端口冲突）

| 服务 / 节点 | 目录 / 硬件 | 端口 / 协议 | 职责 |
|---|---|---|---|
| **既有灵枢理疗后端** | `../server/` | TCP `8000` | 患者档案、问诊、处方、越疆 CR5 机械臂控制与 `/api/robot/estop` 急停 |
| **开源小智语音后端** | `../xiaozhi-esp32-server/`（叠加 `xiaozhi_server_overlay/`） | WS `8001` / HTTP `8003` | Opus 音频流、SileroVAD + SherpaASR + 千问 LLM + Qwen3-TTS、直通点歌与主动播报 |
| **灵枢边缘感知与安全中枢** | `lingshu_edge_hub/` | HTTP `8002`（SSE `/api/events/stream`） | QRing 历史 SQLite 看板、RASC 2.0 护栏、`Context Providers`、RAG、离线声纹、长期记忆、智控台 |
| **桌面主控终端** | `firmware_lingshu_v5/` (`ESP32-S3 N16R8`) | WS `8001` / UDP `9002` | 2.8" ST7789、21 套 Aura GIF、6 线 ICS43434+MAX98357A、LD2410C 24GHz 雷达、WS2812B 光环 |
| **独立指环蓝牙微网关** | `firmware_qring_c3_gateway/` (`ESP32-C3 SuperMini`) | BLE 4.2 + HTTP `:80` | 直连 QRing `R08_1B01`（`0x1812` HID + `6E40FFF0` UART + `DE5BF728` BigData）并上报 `:8002` |

---

## 二、目录结构

```text
desktop_robot_edge/
├── .env.example                       # 边缘中枢环境变量模板（复制为 .env）
├── requirements.txt                   # FastAPI / Uvicorn / httpx / sherpa-onnx / edge-tts 等依赖
├── 双击启动_灵枢桌面机器人全套后端.bat    # Windows 一键启动 :8002 + :8001/:8003 并打开智控台
├── 双击打开_灵枢智控台.bat               # 快速打开 http://127.0.0.1:8002/
├── 一键放行8001-8003防火墙端口(右键管理员运行).bat
├── lingshu_edge_hub/                  # [8002] 纯 Python FastAPI 边缘中枢
│   ├── config.py                      # .env 自动加载、RASC 阈值与雷达/冷却参数
│   ├── main.py                        # 智控台、SSE、/api/context、QRing 看板、RAG、声纹、记忆、音乐库 API
│   ├── health_history_store.py        # 仿 QRing App SQLite 48半小时桶 + BC27 睡眠 + BC2A 血氧解析
│   ├── rasc_gate.py                   # RASC 2.0 绿/黄/红确定性安全护栏
│   ├── proactive_bridge.py            # 主动播报、UDP 9002 待命唤醒重试与 :8000 机械臂急停联动
│   ├── voice_config_manager.py        # 18 款声线目录、结构化人设编排与热同步
│   ├── voiceprint_engine.py           # 本地 3D-Speaker (CAM++) ONNX 离线声纹识别
│   ├── rag_kb.py                      # 本地中医知识库 BM25 毫秒检索引擎
│   ├── memory_bridge.py / memory_extractor.py  # 跨库长期记忆融合 + 对话异步抽取
│   ├── qring_service.py / ring_touch_service.py # （备用）本机 WinRT/Bleak 采集与 Raw HID 守护
│   └── static/console.html            # 仿 xiaozhi.me 智控台 + QRing 24h 健康看板单页应用
├── knowledge_base/                    # 5 套开源中文中医养生与穴位食疗 Markdown 知识库
├── xiaozhi_server_overlay/            # 叠加到 xiaozhi-esp32-server 的定制模块
│   ├── data/.config.lingshu.yaml      # 灵枢单模块配置模板
│   ├── plugins/lingshu_care_tools.py  # 7 个 @register_function 原生 Python 工具
│   ├── plugins/play_music.py          # 本地曲库模糊匹配与防连播重复插件
│   ├── qwen3_tts.py                   # Qwen3-TTS-Flash 流式合成 + EdgeTTS 兜底
│   ├── proactive_push_patch.py        # :8003/api/lingshu/speak 与热更新接口
│   └── agent-base-prompt.txt          # 去人机味对话提示词基座
├── firmware_lingshu_v5/               # ESP32-S3 板级源码（含 generate_lingshu_aura_gifs.py 与 21 个 GIF）
├── firmware_qring_c3_gateway/         # ESP32-C3 Arduino/PlatformIO 固件 + wifi_secrets.h.example
└── scripts/
    └── test_edge_e2e.py               # 全栈自动化审计与端到端闭环验收测试
```

---

## 三、快速部署与验证

### 1. 准备配置文件（切勿提交含真实密钥的文件）
```powershell
cd D:\Lingshu\desktop_robot_edge
copy .env.example .env
copy firmware_qring_c3_gateway\wifi_secrets.h.example firmware_qring_c3_gateway\wifi_secrets.h
```
另在 `..\xiaozhi-esp32-server\data\` 目录复制 `.config.yaml.example` 为 `.config.yaml`，填入千问平台 `API_KEY`。

### 2. 安装依赖并启动边缘中枢
```powershell
cd D:\Lingshu\desktop_robot_edge
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
.\.venv\Scripts\uvicorn.exe lingshu_edge_hub.main:app --host 0.0.0.0 --port 8002
```
打开浏览器访问 `http://127.0.0.1:8002/` 即可使用**灵枢本地智控台**与 **QRing 24h 健康看板**。

### 3. 运行全栈自动化验收测试
```powershell
.\.venv\Scripts\python.exe scripts\test_edge_e2e.py
```
该测试使用临时隔离 SQLite 数据库与 Mock 外发客户端，自动完成 CAD/手册/引脚交叉审计、21 套 GIF 与 C3 协议校验、`console_speak_test` 回归测试、BC2A 49B 血氧解析、409 安全拦截、65cm 雷达防侵入与户外 SOS 全链路验证。
