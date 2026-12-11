/**
 * 灵枢智护 V5.3 · 底座隐藏 ESP32-C3 SuperMini 独立指环全功能蓝牙微网关固件
 *
 * 完整能力（脱离电脑蓝牙，仿 QRing App 级全天健康同步 + 离线 Flash 缓存拉取 + 纯电容三击报警）：
 *  1. 修复 BLE 绑定后扫描地址全零问题：始终兜底使用公钥静态地址 `32:30:44:37:1b:01` 直连，掉线秒级自愈；
 *  2. 联网 NTP 校准北京时间 + 上电自动下发 `0x01` 校准指环 RTC 时钟 + 开启指环自身离线自动监测：
 *     - `0x16` 开启每 30 分钟离线自动心率记录（断蓝牙也能在指环 Flash 里持续缓存！）；
 *     - `0x2C` 开启离线自动血氧监测；
 *     - `0x02 0x06` 关闭出厂摇一摇拍照；
 *  3. 三通道完整采集并推送至 `:8002` 边缘中枢：
 *     - 通道 A (`0x1812` BLE HID)：纯电容触控 Mouse Report -> 本地解码三击报警/上滑/下滑，吞掉 Col02 摇手腕多媒体键；
 *     - 通道 B (`6E40FFF0` Nordic UART)：拉取指环 Flash 历史缓存 `0x15`（24h 心率）+ `0x43`（24h 步数/热量/距离）+ 实测 `0x69` 心率/血氧/电量；
 *     - 通道 C (`DE5BF728` BigData V2)：拉取指环 Flash 历史缓存 `BC 27`（睡眠分期）+ `BC 2A`（血氧历史）转发中枢解析；
 *  4. 支持两种蓝牙共存模式（网页一键切换，解决指环单连接限制）：
 *     - `stay`（默认 · 居家常连守护态）：在家保持低功耗常连以支持毫秒级纯电容三击报警，出门超距自然断开由手机接管；
 *     - `burst`（短连省电共享态）：每 30 分钟短连 15 秒拉完离线缓存立即释放蓝牙，手机 QRing App 随时秒连！
 *     - `POST /release`：临时释放蓝牙 60 秒供手机 App 查看。
 */

#include <Arduino.h>
#include <WiFi.h>
#include <WiFiUdp.h>
#include <HTTPClient.h>
#include <NimBLEDevice.h>
#include <time.h>

// ======================= 用户配置（通过同目录 wifi_secrets.h 覆盖）=======================
#if __has_include("wifi_secrets.h")
#include "wifi_secrets.h"
#endif

#ifndef LINGSHU_WIFI_SSID
#define LINGSHU_WIFI_SSID       "你的客厅WiFi名称"
#endif
#ifndef LINGSHU_WIFI_PASSWORD
#define LINGSHU_WIFI_PASSWORD   "你的WiFi密码"
#endif
#ifndef LINGSHU_EDGE_INGEST_URL
#define LINGSHU_EDGE_INGEST_URL "http://192.168.1.100:8002/api/qring/ingest"
#endif
#ifndef LINGSHU_QRING_MAC
#define LINGSHU_QRING_MAC       "32:30:44:37:1b:01"
#endif

static const char* WIFI_SSID        = LINGSHU_WIFI_SSID;
static const char* WIFI_PASSWORD    = LINGSHU_WIFI_PASSWORD;
static const char* EDGE_INGEST_URL  = LINGSHU_EDGE_INGEST_URL;
static const char* QRING_TARGET_MAC = LINGSHU_QRING_MAC;

static const uint32_t POLL_INTERVAL_MS   = 1800000; // 30 分钟巡检与离线缓存同步
static const uint32_t AWAY_TIMEOUT_MS    = 3600000; // 连续 60 分钟失联判为离家 AWAY
static const uint32_t TAP_WINDOW_MS      = 5500;    // 5.5 秒内纯电容连击 3 下报警
static const int      C3_LED_PIN         = 8;
// =========================================================================

static const char* UUID_QRING_SVC = "6E40FFF0-B5A3-F393-E0A9-E50E24DCCA9E";
static const char* UUID_QRING_RX  = "6E400002-B5A3-F393-E0A9-E50E24DCCA9E";
static const char* UUID_QRING_TX  = "6E400003-B5A3-F393-E0A9-E50E24DCCA9E";

static const char* UUID_BD_SVC    = "DE5BF728-D711-4E47-AF26-65E3012A5DC7";
static const char* UUID_BD_TX     = "DE5BF729-D711-4E47-AF26-65E3012A5DC7";
static const char* UUID_BD_RX     = "DE5BF72A-D711-4E47-AF26-65E3012A5DC7";

WiFiServer g_http_server(80);
NimBLEClient* g_client = nullptr;
NimBLERemoteCharacteristic* g_qring_rx = nullptr;
NimBLERemoteCharacteristic* g_qring_tx = nullptr;
NimBLERemoteCharacteristic* g_bd_rx    = nullptr;
NimBLERemoteCharacteristic* g_bd_tx    = nullptr;

volatile bool g_ble_connected       = false;
volatile bool g_need_measure_now    = false;
volatile bool g_need_cache_sync_now = false;
volatile bool g_release_requested   = false;
volatile int  g_hr_bpm              = -1;
volatile int  g_spo2_pct            = -1;
volatile int  g_battery_pct         = -1;
int           g_last_rssi           = -65;

String   g_ble_mode       = "stay";    // "stay" (居家常连守护) | "burst" (每30分短连共享)
String   g_presence_state = "UNKNOWN"; // UNKNOWN / AWAY / HOME
uint32_t g_last_seen_ms   = 0;
uint32_t g_last_poll_ms   = 0;
uint32_t g_release_until  = 0;
bool     g_ntp_started    = false;

// 指环硬件离线自动采集状态（通过 0x16 / 0x2C 读取与配置）
volatile bool g_auto_hr_enabled      = false;
volatile int  g_auto_hr_interval_min = 30;
volatile bool g_auto_spo2_enabled    = false;

// HTTP 服务与 0x3B/0x02 触控寄存器诊断状态
bool          g_http_started    = false;
String        g_last_reg_3b     = "";
String        g_last_reg_02     = "";
String        g_hid_report_map_hex = "";
uint8_t       g_last_3b_raw[16] = {0};
bool          g_has_3b_raw      = false;
volatile bool g_need_query_3b   = false;
volatile bool g_need_set_3b     = false;
uint8_t       g_pending_3b_b2   = 0x00;
uint8_t       g_pending_3b_b3   = 0x00;
uint8_t       g_pending_3b_b4   = 0x00;
uint8_t       g_pending_3b_b5   = 0x00;

// 历史缓存接收缓冲（0x15 心率 288x5min / 0x43 步数 48x30min / BigData 睡眠与血氧）
static uint8_t  g_hr5m_raw[320];
static volatile int  g_hr5m_expected_pkts = 0;
static volatile int  g_hr5m_idx           = 0;
static volatile bool g_hr5m_done          = false;
static volatile bool g_hr5m_nodata        = false;

static uint32_t g_steps_48[48];
static uint32_t g_cals_48[48];
static uint32_t g_dist_48[48];
static volatile bool g_steps_new_cal_proto = false;
static volatile bool g_steps_done          = false;
static volatile bool g_steps_nodata        = false;
static volatile int  g_steps_pkt_seen      = 0;

static uint8_t  g_bd_buf[512];
static volatile size_t g_bd_len           = 0;
static volatile uint32_t g_bd_last_rx_ms  = 0;
static volatile uint8_t g_bd_expect_id    = 0;

// HID 纯电容触控状态
static uint16_t g_mouse_handles[4] = {0, 0, 0, 0};
static int      g_mouse_handle_cnt = 0;
static uint8_t  g_mouse_xy_bits    = 12;
static bool     g_touch_pressing   = false;
static int32_t  g_touch_sum_dy     = 0;
static uint32_t g_tap_times[8]     = {0};
static int      g_tap_count        = 0;

// 8 字节 0x0D/0x04 触摸屏 Digitizer 轨迹追踪状态（精确解码 0x2A4B 并过滤晃动宏）
static bool     g_ts_active   = false;
static uint16_t g_ts_start_x  = 0;
static uint16_t g_ts_start_y  = 0;
static uint16_t g_ts_last_x   = 0;
static uint16_t g_ts_last_y   = 0;
static int      g_ts_frames   = 0;

struct GestureEvent {
    char name[24];
    int  count;
};
static portMUX_TYPE g_gesture_mux = portMUX_INITIALIZER_UNLOCKED;
static GestureEvent g_gesture_q[8];
static volatile int g_gq_head = 0;
static volatile int g_gq_tail = 0;

static void enqueueGesture(const char* name, int count) {
    portENTER_CRITICAL(&g_gesture_mux);
    int next = (g_gq_head + 1) % 8;
    if (next != g_gq_tail) {
        strncpy(g_gesture_q[g_gq_head].name, name, sizeof(g_gesture_q[g_gq_head].name) - 1);
        g_gesture_q[g_gq_head].name[sizeof(g_gesture_q[g_gq_head].name) - 1] = '\0';
        g_gesture_q[g_gq_head].count = count;
        g_gq_head = next;
    }
    portEXIT_CRITICAL(&g_gesture_mux);
}

static bool dequeueGesture(GestureEvent& out) {
    bool ok = false;
    portENTER_CRITICAL(&g_gesture_mux);
    if (g_gq_tail != g_gq_head) {
        out = g_gesture_q[g_gq_tail];
        g_gq_tail = (g_gq_tail + 1) % 8;
        ok = true;
    }
    portEXIT_CRITICAL(&g_gesture_mux);
    return ok;
}

static String buildEdgeBaseUrlFromCompileMacro() {
    String url(EDGE_INGEST_URL);
    int idx = url.indexOf("/api/");
    if (idx > 0) return url.substring(0, idx);
    return "http://192.168.1.100:8002";
}

static String g_edge_base_url = "";

static String buildEdgeBaseUrl() {
    if (g_edge_base_url.length() > 0) return g_edge_base_url;
    return buildEdgeBaseUrlFromCompileMacro();
}

static bool discoverEdgeHubUdp() {
    if (WiFi.status() != WL_CONNECTED) return false;
    WiFiUDP udp;
    if (!udp.begin(0)) return false;
    IPAddress bcast(255, 255, 255, 255);
    udp.beginPacket(bcast, 9003);
    udp.print("WHO_IS_LINGSHU_HUB|c3|qring-c3");
    udp.endPacket();

    uint32_t t0 = millis();
    while (millis() - t0 < 800) {
        int pkt_len = udp.parsePacket();
        if (pkt_len > 0) {
            char buf[96] = {};
            int n = udp.read(buf, sizeof(buf) - 1);
            buf[n > 0 ? n : 0] = '\0';
            if (strncmp(buf, "LINGSHU_HUB|", 12) == 0) {
                int edge_port = 8002;
                sscanf(buf + 12, "%d", &edge_port);
                String new_base = "http://" + udp.remoteIP().toString() + ":" + String(edge_port);
                if (new_base != g_edge_base_url) {
                    g_edge_base_url = new_base;
                    Serial.printf("[UDP 9003] Auto-discovered Edge Hub -> %s\n", g_edge_base_url.c_str());
                }
                udp.stop();
                return true;
            }
        }
        delay(20);
    }
    udp.stop();
    return false;
}

static uint8_t toBcd(int v) {
    v = v % 100;
    return static_cast<uint8_t>(((v / 10) << 4) | (v % 10));
}

static void buildColmiPacket(uint8_t out[16], uint8_t cmd, const uint8_t* payload, size_t len) {
    memset(out, 0, 16);
    out[0] = cmd;
    if (payload && len > 0) {
        size_t copy_len = len > 14 ? 14 : len;
        memcpy(out + 1, payload, copy_len);
    }
    uint16_t sum = 0;
    for (int i = 0; i < 15; ++i) sum += out[i];
    out[15] = static_cast<uint8_t>(sum & 0xFF);
}

static uint16_t crc16Modbus(const uint8_t* data, size_t len) {
    uint16_t crc = 0xFFFF;
    for (size_t i = 0; i < len; ++i) {
        crc ^= data[i];
        for (int b = 0; b < 8; ++b) {
            if (crc & 1) crc = (crc >> 1) ^ 0xA001;
            else crc >>= 1;
        }
    }
    return crc;
}

static int16_t signExtend12(uint16_t v) {
    v &= 0x0FFF;
    return (v & 0x0800) ? static_cast<int16_t>(v | 0xF000) : static_cast<int16_t>(v);
}

static String bytesToHex(const uint8_t* buf, size_t len) {
    String out;
    out.reserve(len * 2);
    static const char* HEXC = "0123456789ABCDEF";
    for (size_t i = 0; i < len; ++i) {
        out += HEXC[(buf[i] >> 4) & 0x0F];
        out += HEXC[buf[i] & 0x0F];
    }
    return out;
}

static void recordTapAndMaybeSos(const char* tag, uint32_t now_ms) {
    int write_idx = 0;
    for (int i = 0; i < g_tap_count; ++i) {
        if (now_ms - g_tap_times[i] <= TAP_WINDOW_MS) {
            g_tap_times[write_idx++] = g_tap_times[i];
        }
    }
    if (write_idx < 8) g_tap_times[write_idx++] = now_ms;
    g_tap_count = write_idx;

    if (g_tap_count >= 3) {
        g_tap_count = 0;
        Serial.printf("[%s] >>> TRIPLE_TAP_SOS (3/3) <<<\n", tag);
        enqueueGesture("TRIPLE_TAP_SOS", 3);
    } else {
        Serial.printf("[%s] TAP (%d/3)\n", tag, g_tap_count);
        enqueueGesture("TAP", g_tap_count);
    }
}

static void feedMouseTouch(bool btn_down, int16_t dx, int16_t dy, uint32_t now_ms) {
    if (abs(dx) >= 500 || abs(dy) >= 500) return;

    if (btn_down && !g_touch_pressing) {
        g_touch_pressing = true;
        g_touch_sum_dy = 0;
    }
    if (g_touch_pressing) {
        g_touch_sum_dy += dy;
    }
    if (!btn_down && g_touch_pressing) {
        g_touch_pressing = false;
        int32_t total_dy = g_touch_sum_dy;
        g_touch_sum_dy = 0;

        if (total_dy <= -20) {
            g_tap_count = 0;
            Serial.printf("[HID-Touch] SWIPE_UP (sum_dy=%ld)\n", (long)total_dy);
            enqueueGesture("SWIPE_UP", 0);
            return;
        }
        if (total_dy >= 20) {
            g_tap_count = 0;
            Serial.printf("[HID-Touch] SWIPE_DOWN (sum_dy=%ld)\n", (long)total_dy);
            enqueueGesture("SWIPE_DOWN", 0);
            return;
        }
        recordTapAndMaybeSos("HID-Touch", now_ms);
    }
}

static void feedTouchScreenDigitizer(const uint8_t* data, size_t len, uint32_t now_ms) {
    if (len < 7) return;
    bool tip_down = (data[0] & 0x01) != 0;
    uint16_t abs_x = static_cast<uint16_t>(data[2] | (data[3] << 8));
    uint16_t abs_y = static_cast<uint16_t>(data[4] | (data[5] << 8));
    uint8_t contacts = data[6];

    if (tip_down && contacts > 0) {
        if (!g_ts_active) {
            g_ts_active = true;
            g_ts_start_x = g_ts_last_x = abs_x;
            g_ts_start_y = g_ts_last_y = abs_y;
            g_ts_frames = 1;
        } else {
            g_ts_last_x = abs_x;
            g_ts_last_y = abs_y;
            g_ts_frames++;
        }
        return;
    }

    if (!g_ts_active) return;
    g_ts_active = false;
    int32_t dx = static_cast<int32_t>(g_ts_last_x) - static_cast<int32_t>(g_ts_start_x);
    int32_t dy = static_cast<int32_t>(g_ts_last_y) - static_cast<int32_t>(g_ts_start_y);

    // 精准拦截 R08 固件由晃动/步数误触发的硬编码上滑宏 (X=2048, Y: 2872->112)
    if (g_ts_start_x == 2048 && g_ts_start_y == 2872 && g_ts_last_y == 112) {
        Serial.printf("[HID-TS] Ignored ring firmware shake-swipe macro (X=%u Y:%u->%u frames=%d)\n",
                      g_ts_start_x, g_ts_start_y, g_ts_last_y, g_ts_frames);
        return;
    }

    if (dy <= -200) {
        g_tap_count = 0;
        Serial.printf("[HID-TS] SWIPE_UP (Y:%u->%u dy=%ld)\n", g_ts_start_y, g_ts_last_y, (long)dy);
        enqueueGesture("SWIPE_UP", 0);
        return;
    }
    if (dy >= 200) {
        g_tap_count = 0;
        Serial.printf("[HID-TS] SWIPE_DOWN (Y:%u->%u dy=%ld)\n", g_ts_start_y, g_ts_last_y, (long)dy);
        enqueueGesture("SWIPE_DOWN", 0);
        return;
    }
    if (abs(dx) < 150 && abs(dy) < 150) {
        recordTapAndMaybeSos("HID-TS", now_ms);
    }
}

static void onHidNotify(NimBLERemoteCharacteristic* pChar, uint8_t* data, size_t len, bool /*isNotify*/) {
    if (!data || len == 0) return;
    uint16_t handle = pChar->getHandle();
    bool is_mouse = false;
    for (int i = 0; i < g_mouse_handle_cnt; ++i) {
        if (g_mouse_handles[i] == handle) {
            is_mouse = true;
            break;
        }
    }
    bool nonzero = false;
    for (size_t i = 0; i < len; ++i) {
        if (data[i] != 0) {
            nonzero = true;
            break;
        }
    }
    if (nonzero) {
        Serial.printf("[HID-RAW] h=0x%02X mouse=%d len=%u hex=%s\n",
                      handle, is_mouse ? 1 : 0, (unsigned)len, bytesToHex(data, len).c_str());
    }
    if (!is_mouse) return; // 吞掉 Col02 摇手腕多媒体劫持键

    if (len == 7 || len == 8) {
        feedTouchScreenDigitizer(data, len, millis());
        return;
    }

    bool btn_left = (data[0] & 0x01) != 0;
    int16_t dx = 0, dy = 0;
    if (len == 3) {
        dx = static_cast<int8_t>(data[1]);
        dy = static_cast<int8_t>(data[2]);
    } else if (len == 4 || len == 5) {
        if (g_mouse_xy_bits == 12) {
            uint16_t raw_x = static_cast<uint16_t>(data[1]) | (static_cast<uint16_t>(data[2] & 0x0F) << 8);
            uint16_t raw_y = (static_cast<uint16_t>(data[2]) >> 4) | (static_cast<uint16_t>(data[3]) << 4);
            dx = signExtend12(raw_x);
            dy = signExtend12(raw_y);
        } else {
            dx = static_cast<int8_t>(data[1]);
            dy = static_cast<int8_t>(data[2]);
        }
    } else if (len >= 6) {
        dx = static_cast<int16_t>(data[1] | (data[2] << 8));
        dy = static_cast<int16_t>(data[3] | (data[4] << 8));
    }
    feedMouseTouch(btn_left, dx, dy, millis());
}

static void onBigDataNotify(NimBLERemoteCharacteristic* /*pChar*/, uint8_t* data, size_t len, bool /*isNotify*/) {
    if (!data || len == 0) return;
    g_bd_last_rx_ms = millis();
    // 若收到新头 0xBC + expect_id，重置缓冲
    if (len >= 6 && data[0] == 0xBC && (g_bd_expect_id == 0 || data[1] == g_bd_expect_id)) {
        g_bd_len = 0;
    }
    size_t copy_n = len;
    if (g_bd_len + copy_n > sizeof(g_bd_buf)) {
        copy_n = sizeof(g_bd_buf) - g_bd_len;
    }
    if (copy_n > 0) {
        memcpy(g_bd_buf + g_bd_len, data, copy_n);
        g_bd_len += copy_n;
    }
}

static void onRingNotify(NimBLERemoteCharacteristic* /*pChar*/, uint8_t* data, size_t len, bool /*isNotify*/) {
    if (len < 16) return;
    uint16_t sum = 0;
    for (int i = 0; i < 15; ++i) sum += data[i];
    if ((sum & 0xFF) != data[15]) return;

    uint8_t cmd = data[0];
    if (cmd == 0x03 && data[1] <= 100) {
        g_battery_pct = data[1];
        Serial.printf("[QRing] Battery = %d%%\n", g_battery_pct);
    } else if (cmd == 0x3B) {
        g_last_reg_3b = bytesToHex(data, 16);
        memcpy(g_last_3b_raw, data, 16);
        g_has_3b_raw = true;
        Serial.printf("[QRing] Reg 0x3B -> %s (sub=%02X B2=%02X B3=%02X B4=%02X B5=%02X)\n",
                      g_last_reg_3b.c_str(), data[1], data[2], data[3], data[4], data[5]);
    } else if (cmd == 0x02) {
        g_last_reg_02 = bytesToHex(data, 16);
        Serial.printf("[QRing] Reg 0x02 -> %s\n", g_last_reg_02.c_str());
    } else if (cmd == 0x16) {
        // Auto-HR settings response: [0x16, 0x01/0x02, enabled(1=on,2=off), interval_min]
        g_auto_hr_enabled = (data[2] == 1);
        if (data[3] > 0) g_auto_hr_interval_min = data[3];
        Serial.printf("[QRing] Auto-HR config: enabled=%d interval=%d min\n",
                      g_auto_hr_enabled ? 1 : 0, g_auto_hr_interval_min);
    } else if (cmd == 0x2C) {
        // Auto-SpO2 settings response: [0x2C, 0x01/0x02, enabled(1=on)]
        g_auto_spo2_enabled = (data[2] == 1);
        Serial.printf("[QRing] Auto-SpO2 config: enabled=%d (raw B2=%u B3=%u)\n",
                      g_auto_spo2_enabled ? 1 : 0, data[2], data[3]);
    } else if (cmd == 0x15) {
        // Historical HR Log (colmi_r02_client HeartRateLogParser exact format)
        uint8_t sub = data[1];
        if (sub == 0xFF) {
            g_hr5m_nodata = true;
            g_hr5m_done = true;
        } else if (sub == 0) {
            g_hr5m_expected_pkts = data[2];
            g_hr5m_idx = 0;
            memset(g_hr5m_raw, 0, sizeof(g_hr5m_raw));
        } else if (sub == 1) {
            for (int i = 6; i < 15 && g_hr5m_idx < 300; ++i) {
                g_hr5m_raw[g_hr5m_idx++] = data[i];
            }
        } else {
            for (int i = 2; i < 15 && g_hr5m_idx < 300; ++i) {
                g_hr5m_raw[g_hr5m_idx++] = data[i];
            }
            if (g_hr5m_expected_pkts > 0 && sub >= g_hr5m_expected_pkts - 1) {
                g_hr5m_done = true;
            } else if (sub == 23) {
                g_hr5m_done = true;
            }
        }
    } else if (cmd == 0x43) {
        // Historical Steps/Sport Detail (colmi_r02_client SportDetailParser exact format)
        if (g_steps_pkt_seen == 0 && data[1] == 0xFF) {
            g_steps_nodata = true;
            g_steps_done = true;
            return;
        }
        if (g_steps_pkt_seen == 0 && data[1] == 0xF0) {
            g_steps_new_cal_proto = (data[3] == 1);
            g_steps_pkt_seen++;
            return;
        }
        uint8_t time_idx = data[4]; // 0..95 (每 15 分钟一格)
        uint8_t pkt_idx  = data[5];
        uint8_t pkt_cnt  = data[6];
        uint32_t cal     = static_cast<uint32_t>(data[7] | (data[8] << 8));
        if (g_steps_new_cal_proto) cal *= 10;
        uint32_t steps   = static_cast<uint32_t>(data[9] | (data[10] << 8));
        uint32_t dist    = static_cast<uint32_t>(data[11] | (data[12] << 8));
        int slot48 = time_idx / 2; // 合并 2 个 15 分钟格 -> 1 个 30 分钟格 (0..47)
        if (slot48 >= 0 && slot48 < 48) {
            g_steps_48[slot48] += steps;
            g_cals_48[slot48]  += cal / 1000; // cal 常以小卡计，转为 kcal；若偏小后端兼容
            if (cal > 0 && cal < 1000) g_cals_48[slot48] += cal;
            g_dist_48[slot48]  += dist;
        }
        g_steps_pkt_seen++;
        if (pkt_cnt > 0 && pkt_idx >= pkt_cnt - 1) {
            g_steps_done = true;
        }
    } else if (cmd == 0x69) {
        uint8_t sub = data[1];
        uint8_t err = data[2];
        uint8_t val = data[3];
        uint16_t rri_ms = static_cast<uint16_t>(data[6] | (data[7] << 8));
        if (err != 0) return;
        if (sub == 0x01) {
            if (val >= 30 && val <= 220) {
                g_hr_bpm = val;
                Serial.printf("[QRing] Live HR = %d bpm\n", g_hr_bpm);
            } else if (rri_ms >= 300 && rri_ms <= 1600) {
                g_hr_bpm = static_cast<int>(60000 / rri_ms);
                Serial.printf("[QRing] Live RRI -> HR = %d bpm\n", g_hr_bpm);
            }
        } else if (sub == 0x03 && val >= 70 && val <= 100) {
            g_spo2_pct = val;
            Serial.printf("[QRing] Live SpO2 = %d%%\n", g_spo2_pct);
        }
    }
}

class RingClientCallbacks : public NimBLEClientCallbacks {
    void onConnect(NimBLEClient* /*pClient*/) override {
        g_ble_connected = true;
        Serial.println("[BLE] Connected to R08_1B01!");
    }
    void onDisconnect(NimBLEClient* /*pClient*/) override {
        g_ble_connected = false;
        g_qring_rx = nullptr;
        g_qring_tx = nullptr;
        g_bd_rx = nullptr;
        g_bd_tx = nullptr;
        g_mouse_handle_cnt = 0;
        g_touch_pressing = false;
        g_touch_sum_dy = 0;
        g_ts_active = false;
        g_ts_frames = 0;
        Serial.println("[BLE] Disconnected from R08_1B01.");
    }
};
static RingClientCallbacks g_client_cbs;

static void ensureWifiConnected() {
    if (WiFi.status() == WL_CONNECTED) return;
    Serial.printf("[WiFi] Connecting to %s ...\n", WIFI_SSID);
    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
    WiFi.setTxPower(WIFI_POWER_8_5dBm);
    uint32_t t0 = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - t0 < 15000) {
        delay(250);
    }
    if (WiFi.status() == WL_CONNECTED) {
        Serial.printf("[WiFi] Connected! IP = %s RSSI = %d\n", WiFi.localIP().toString().c_str(), WiFi.RSSI());
        g_http_server.begin();
        g_http_started = true;
        if (!g_ntp_started) {
            configTime(8 * 3600, 0, "ntp.aliyun.com", "pool.ntp.org");
            g_ntp_started = true;
        }
        discoverEdgeHubUdp();
    }
}

static void postVitalsToEdgeHub(const String& presence, int rssi, int hr, int spo2, int bat) {
    ensureWifiConnected();
    if (WiFi.status() != WL_CONNECTED) return;

    String json = "{";
    json += "\"source\":\"esp32_c3_gateway\",";
    json += "\"presence_state\":\"" + presence + "\",";
    json += "\"rssi\":" + String(rssi);
    if (hr > 0)   json += ",\"heart_rate_bpm\":" + String(hr);
    if (spo2 > 0) json += ",\"spo2_pct\":" + String(spo2);
    if (bat >= 0) json += ",\"battery_pct\":" + String(bat);
    json += "}";

    HTTPClient http;
    String url = buildEdgeBaseUrl() + "/api/qring/ingest";
    http.begin(url);
    http.setTimeout(3000);
    http.addHeader("Content-Type", "application/json");
    int code = http.POST(json);
    http.end();
    if (code <= 0 && discoverEdgeHubUdp()) {
        url = buildEdgeBaseUrl() + "/api/qring/ingest";
        http.begin(url);
        http.setTimeout(3000);
        http.addHeader("Content-Type", "application/json");
        code = http.POST(json);
        http.end();
    }
    Serial.printf("[EdgeHub] POST ingest -> HTTP %d | %s\n", code, json.c_str());
}

static void postGestureToEdgeHub(const GestureEvent& evt) {
    ensureWifiConnected();
    if (WiFi.status() != WL_CONNECTED) return;
    String url = buildEdgeBaseUrl() + "/api/qring/gesture";
    String json = String("{\"gesture\":\"") + evt.name + "\",\"count\":" + String(evt.count) + ",\"source\":\"esp32_c3_gateway\"}";
    HTTPClient http;
    http.begin(url);
    http.setTimeout(3000);
    http.addHeader("Content-Type", "application/json");
    int code = http.POST(json);
    http.end();
    if (code <= 0 && discoverEdgeHubUdp()) {
        url = buildEdgeBaseUrl() + "/api/qring/gesture";
        http.begin(url);
        http.setTimeout(3000);
        http.addHeader("Content-Type", "application/json");
        code = http.POST(json);
        http.end();
    }
    Serial.printf("[EdgeHub] POST gesture -> HTTP %d | %s\n", code, json.c_str());
}

static void flushPendingGestures() {
    GestureEvent evt;
    while (dequeueGesture(evt)) {
        postGestureToEdgeHub(evt);
    }
}

static void handleLocalHttpRequests() {
    WiFiClient cli = g_http_server.available();
    if (!cli) return;

    uint32_t t0 = millis();
    String req_line;
    while (cli.connected() && millis() - t0 < 400) {
        if (cli.available()) {
            req_line = cli.readStringUntil('\n');
            break;
        }
        delay(2);
    }
    while (cli.available()) cli.read();

    String body;
    if (req_line.indexOf("/measure") >= 0) {
        g_need_measure_now = true;
        body = "{\"ok\":true,\"queued\":\"measure\",\"connected\":" + String(g_ble_connected ? "true" : "false") + "}";
    } else if (req_line.indexOf("/sync_cache") >= 0) {
        g_need_cache_sync_now = true;
        body = "{\"ok\":true,\"queued\":\"sync_cache\",\"connected\":" + String(g_ble_connected ? "true" : "false") + "}";
    } else if (req_line.indexOf("/mode") >= 0) {
        if (req_line.indexOf("burst") >= 0) {
            g_ble_mode = "burst";
            g_release_requested = true;
            g_release_until = millis() + 2000;
        } else {
            g_ble_mode = "stay";
            g_release_until = 0;
        }
        Serial.printf("[Mode] Switched BLE mode -> %s\n", g_ble_mode.c_str());
        body = "{\"ok\":true,\"mode\":\"" + g_ble_mode + "\"}";
    } else if (req_line.indexOf("/release") >= 0) {
        g_release_requested = true;
        g_release_until = millis() + 60000;
        body = "{\"ok\":true,\"released_sec\":60}";
    } else if (req_line.indexOf("/query_3b") >= 0) {
        g_need_query_3b = true;
        body = "{\"ok\":true,\"queued\":\"query_3b\",\"reg_3b\":\"" + g_last_reg_3b + "\"}";
    } else if (req_line.indexOf("/hid_map") >= 0) {
        body = "{\"ok\":true,\"report_map_hex\":\"" + g_hid_report_map_hex
             + "\",\"len\":" + String(g_hid_report_map_hex.length() / 2) + "}";
    } else if (req_line.indexOf("/touch_cfg") >= 0) {
        int b2_val = g_has_3b_raw ? g_last_3b_raw[2] : 0;
        int b3_val = g_has_3b_raw ? g_last_3b_raw[3] : 2;
        int b4_val = g_has_3b_raw ? g_last_3b_raw[4] : 0;
        int b5_val = g_has_3b_raw ? g_last_3b_raw[5] : 0;
        int i2 = req_line.indexOf("b2=");
        if (i2 >= 0) b2_val = constrain(req_line.substring(i2 + 3).toInt(), 0, 255);
        int i3 = req_line.indexOf("b3=");
        if (i3 >= 0) b3_val = constrain(req_line.substring(i3 + 3).toInt(), 0, 255);
        int i4 = req_line.indexOf("b4=");
        if (i4 >= 0) b4_val = constrain(req_line.substring(i4 + 3).toInt(), 0, 255);
        int i5 = req_line.indexOf("b5=");
        if (i5 >= 0) b5_val = constrain(req_line.substring(i5 + 3).toInt(), 0, 255);
        g_pending_3b_b2 = static_cast<uint8_t>(b2_val);
        g_pending_3b_b3 = static_cast<uint8_t>(b3_val);
        g_pending_3b_b4 = static_cast<uint8_t>(b4_val);
        g_pending_3b_b5 = static_cast<uint8_t>(b5_val);
        g_need_set_3b = true;
        body = "{\"ok\":true,\"queued\":\"touch_cfg\",\"b2\":" + String(b2_val)
             + ",\"b3\":" + String(b3_val)
             + ",\"b4\":" + String(b4_val)
             + ",\"b5\":" + String(b5_val) + "}";
    } else {
        body = "{\"ok\":true,\"connected\":" + String(g_ble_connected ? "true" : "false")
             + ",\"mode\":\"" + g_ble_mode + "\""
             + ",\"presence\":\"" + g_presence_state + "\""
             + ",\"battery_pct\":" + String(g_battery_pct)
             + ",\"heart_rate_bpm\":" + String(g_hr_bpm)
             + ",\"spo2_pct\":" + String(g_spo2_pct)
             + ",\"auto_hr_enabled\":" + String(g_auto_hr_enabled ? "true" : "false")
             + ",\"auto_hr_interval_min\":" + String(g_auto_hr_interval_min)
             + ",\"auto_spo2_enabled\":" + String(g_auto_spo2_enabled ? "true" : "false")
             + ",\"c3_ip\":\"" + WiFi.localIP().toString() + "\""
             + ",\"reg_3b\":\"" + g_last_reg_3b + "\""
             + ",\"reg_02\":\"" + g_last_reg_02 + "\""
             + ",\"mouse_handles\":" + String(g_mouse_handle_cnt)
             + ",\"bonds\":" + String(NimBLEDevice::getNumBonds()) + "}";
    }

    cli.print("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: ");
    cli.print(body.length());
    cli.print("\r\n\r\n");
    cli.print(body);
    cli.stop();
}

static void configureRingClockAndAutoLog() {
    if (!g_ble_connected || !g_qring_rx) return;
    uint8_t pkt[16];

    // 1. 校准指环内部 RTC 时钟（0x01），确保离线缓存的时间戳准确
    struct tm tm_now;
    if (getLocalTime(&tm_now, 200)) {
        uint8_t tpay[7] = {
            toBcd(tm_now.tm_year + 1900 - 2000),
            toBcd(tm_now.tm_mon + 1),
            toBcd(tm_now.tm_mday),
            toBcd(tm_now.tm_hour),
            toBcd(tm_now.tm_min),
            toBcd(tm_now.tm_sec),
            0x00 // 0=中文
        };
        buildColmiPacket(pkt, 0x01, tpay, 7);
        g_qring_rx->writeValue(pkt, 16, false);
        delay(200);
        Serial.printf("[QRing] Synced RTC -> %04d-%02d-%02d %02d:%02d:%02d\n",
                      tm_now.tm_year + 1900, tm_now.tm_mon + 1, tm_now.tm_mday,
                      tm_now.tm_hour, tm_now.tm_min, tm_now.tm_sec);
    }

    // 2. 读取当前离线自动心率配置 (0x16 01) 并确保设为【开启 + 每 30 分钟】
    const uint8_t rd[1] = {0x01};
    buildColmiPacket(pkt, 0x16, rd, 1);
    g_qring_rx->writeValue(pkt, 16, false);
    delay(350);
    if (!g_auto_hr_enabled || g_auto_hr_interval_min != 30) {
        const uint8_t set_hr30[3] = {0x02, 0x01, 30};
        buildColmiPacket(pkt, 0x16, set_hr30, 3);
        g_qring_rx->writeValue(pkt, 16, false);
        delay(300);
        Serial.println("[QRing] Enabled onboard 30-min Auto-HR flash logging!");
    }

    // 3. 读取并开启离线自动血氧监测 (0x2C 01 -> 0x2C 02 01)
    buildColmiPacket(pkt, 0x2C, rd, 1);
    g_qring_rx->writeValue(pkt, 16, false);
    delay(350);
    if (!g_auto_spo2_enabled) {
        const uint8_t set_sp[2] = {0x02, 0x01};
        buildColmiPacket(pkt, 0x2C, set_sp, 2);
        g_qring_rx->writeValue(pkt, 16, false);
        delay(300);
        Serial.println("[QRing] Enabled onboard Auto-SpO2 flash logging!");
    }
}

static String queryBigDataHex(uint8_t data_id) {
    if (!g_ble_connected || !g_bd_rx || !g_bd_tx) return "";
    // 先试标准空载 6B 命令: BC <id> 00 00 FF FF，若无响应再试带 0x00 载荷: BC <id> 01 00 <crc16> 00
    for (int attempt = 0; attempt < 2; ++attempt) {
        g_bd_len = 0;
        g_bd_expect_id = data_id;
        g_bd_last_rx_ms = 0;
        if (attempt == 0) {
            uint8_t cmd[6] = {0xBC, data_id, 0x00, 0x00, 0xFF, 0xFF};
            g_bd_rx->writeValue(cmd, sizeof(cmd), false);
        } else {
            uint8_t pay[1] = {0x00};
            uint16_t crc = crc16Modbus(pay, 1);
            uint8_t cmd[7] = {0xBC, data_id, 0x01, 0x00, static_cast<uint8_t>(crc & 0xFF), static_cast<uint8_t>(crc >> 8), 0x00};
            g_bd_rx->writeValue(cmd, sizeof(cmd), false);
        }
        uint32_t t0 = millis();
        while (g_ble_connected && millis() - t0 < 1600) {
            delay(40);
            if (g_bd_len > 0 && millis() - g_bd_last_rx_ms > 350) {
                break;
            }
        }
        if (g_bd_len > 6) {
            String hex = bytesToHex(g_bd_buf, g_bd_len);
            Serial.printf("[BigData 0x%02X] Received %u bytes: %s\n",
                          data_id, (unsigned)g_bd_len, hex.substring(0, 64).c_str());
            return hex;
        }
    }
    Serial.printf("[BigData 0x%02X] No cached data returned.\n", data_id);
    return "";
}

static void runFlashCacheSync(bool also_live_measure) {
    if (!g_ble_connected || !g_qring_rx) return;
    digitalWrite(C3_LED_PIN, LOW);
    uint8_t pkt[16];

    // 0. 电量 (0x03) + 同步时钟/自动30分钟监测开关
    buildColmiPacket(pkt, 0x03, nullptr, 0);
    g_qring_rx->writeValue(pkt, 16, false);
    delay(300);
    configureRingClockAndAutoLog();

    // 1. 拉取今日离线心率缓存 (0x15 + 今日零点时间戳)
    time_t now_ts = time(nullptr);
    struct tm tm_now;
    char date_buf[16] = "2026-12-10";
    uint32_t midnight_ts = 0;
    if (getLocalTime(&tm_now, 200)) {
        snprintf(date_buf, sizeof(date_buf), "%04d-%02d-%02d",
                 tm_now.tm_year + 1900, tm_now.tm_mon + 1, tm_now.tm_mday);
        struct tm tm_mid = tm_now;
        tm_mid.tm_hour = 0; tm_mid.tm_min = 0; tm_mid.tm_sec = 0;
        midnight_ts = static_cast<uint32_t>(mktime(&tm_mid));
    } else if (now_ts > 1700000000) {
        midnight_ts = static_cast<uint32_t>(now_ts - (now_ts % 86400));
    }

    int hr_48[48] = {0};
    if (midnight_ts > 0) {
        g_hr5m_done = false;
        g_hr5m_nodata = false;
        g_hr5m_idx = 0;
        g_hr5m_expected_pkts = 0;
        uint8_t ts_le[4] = {
            static_cast<uint8_t>(midnight_ts & 0xFF),
            static_cast<uint8_t>((midnight_ts >> 8) & 0xFF),
            static_cast<uint8_t>((midnight_ts >> 16) & 0xFF),
            static_cast<uint8_t>((midnight_ts >> 24) & 0xFF)
        };
        buildColmiPacket(pkt, 0x15, ts_le, 4);
        g_qring_rx->writeValue(pkt, 16, false);
        uint32_t t0 = millis();
        while (g_ble_connected && !g_hr5m_done && millis() - t0 < 2200) {
            delay(40);
        }
        int valid_hr_pts = 0;
        if (!g_hr5m_nodata && g_hr5m_idx > 0) {
            // 将 288 个 5 分钟点聚合为 48 个 30 分钟时段（每 6 个点取有效均值）
            for (int s = 0; s < 48; ++s) {
                int sum = 0, cnt = 0;
                for (int k = 0; k < 6; ++k) {
                    int pos = s * 6 + k;
                    if (pos < g_hr5m_idx) {
                        uint8_t v = g_hr5m_raw[pos];
                        if (v >= 30 && v <= 220) { sum += v; cnt++; }
                    }
                }
                if (cnt > 0) { hr_48[s] = sum / cnt; valid_hr_pts++; }
            }
        }
        Serial.printf("[Cache 0x15] HR cache raw_pts=%d -> 30min_slots=%d\n", g_hr5m_idx, valid_hr_pts);
    }

    // 2. 拉取今日离线计步/热量/距离缓存 (0x43 day=0)
    memset(g_steps_48, 0, sizeof(g_steps_48));
    memset(g_cals_48, 0, sizeof(g_cals_48));
    memset(g_dist_48, 0, sizeof(g_dist_48));
    g_steps_done = false;
    g_steps_nodata = false;
    g_steps_pkt_seen = 0;
    g_steps_new_cal_proto = false;
    const uint8_t step_req[5] = {0x00, 0x0F, 0x00, 0x5F, 0x01};
    buildColmiPacket(pkt, 0x43, step_req, 5);
    g_qring_rx->writeValue(pkt, 16, false);
    uint32_t t0 = millis();
    while (g_ble_connected && !g_steps_done && millis() - t0 < 2000) {
        delay(40);
    }
    uint32_t total_steps = 0;
    for (int i = 0; i < 48; ++i) total_steps += g_steps_48[i];
    Serial.printf("[Cache 0x43] Steps pkts=%d total_steps=%lu\n", g_steps_pkt_seen, (unsigned long)total_steps);

    // 3. 拉取 BigData 离线睡眠 (BC 27) & 离线血氧 (BC 2A)
    String bd_sleep_hex = queryBigDataHex(0x27);
    String bd_spo2_hex  = queryBigDataHex(0x2A);

    // 4. 可选：同时执行一次当前实时心率 + 血氧采样，补全当前半小时槽位
    if (also_live_measure && g_ble_connected) {
        g_hr_bpm = -1;
        g_spo2_pct = -1;
        const uint8_t hr_s[2] = {0x01, 0x01}, hr_c[2] = {0x01, 0x03}, hr_e[3] = {0x01, 0x00, 0x00};
        buildColmiPacket(pkt, 0x69, hr_s, 2);
        g_qring_rx->writeValue(pkt, 16, false);
        uint32_t ts = millis(), lc = millis();
        while (g_ble_connected && g_hr_bpm < 0 && millis() - ts < 16000) {
            flushPendingGestures();
            handleLocalHttpRequests();
            delay(100);
            if (millis() - lc >= 4000) {
                buildColmiPacket(pkt, 0x69, hr_c, 2);
                g_qring_rx->writeValue(pkt, 16, false);
                lc = millis();
            }
        }
        if (g_ble_connected) {
            buildColmiPacket(pkt, 0x6A, hr_e, 3);
            g_qring_rx->writeValue(pkt, 16, false);
            delay(300);
        }

        const uint8_t sp_s[2] = {0x03, 0x01}, sp_c[2] = {0x03, 0x03}, sp_e[3] = {0x03, 0x00, 0x00};
        buildColmiPacket(pkt, 0x69, sp_s, 2);
        g_qring_rx->writeValue(pkt, 16, false);
        ts = millis(); lc = millis();
        while (g_ble_connected && g_spo2_pct < 0 && millis() - ts < 20000) {
            flushPendingGestures();
            handleLocalHttpRequests();
            delay(100);
            if (millis() - lc >= 4000) {
                buildColmiPacket(pkt, 0x69, sp_c, 2);
                g_qring_rx->writeValue(pkt, 16, false);
                lc = millis();
            }
        }
        if (g_ble_connected) {
            buildColmiPacket(pkt, 0x6A, sp_e, 3);
            g_qring_rx->writeValue(pkt, 16, false);
        }
    }

    // 5. 推送实时状态 (/api/qring/ingest) + 全天缓存包 (/api/qring/history_sync)
    if (g_client && g_ble_connected) g_last_rssi = g_client->getRssi();
    postVitalsToEdgeHub("HOME", g_last_rssi, g_hr_bpm, g_spo2_pct, g_battery_pct);

    ensureWifiConnected();
    if (WiFi.status() == WL_CONNECTED) {
        String body = "{\"date\":\"" + String(date_buf) + "\",\"c3_mode\":\"" + g_ble_mode + "\"";
        body += ",\"auto_hr_enabled\":" + String(g_auto_hr_enabled ? "true" : "false");
        body += ",\"auto_hr_interval_min\":" + String(g_auto_hr_interval_min);
        body += ",\"auto_spo2_enabled\":" + String(g_auto_spo2_enabled ? "true" : "false");
        body += ",\"hr_slots\":[";
        for (int i = 0; i < 48; ++i) { if (i) body += ","; body += String(hr_48[i]); }
        body += "],\"step_slots\":[";
        for (int i = 0; i < 48; ++i) { if (i) body += ","; body += String(g_steps_48[i]); }
        body += "],\"cal_slots\":[";
        for (int i = 0; i < 48; ++i) { if (i) body += ","; body += String(g_cals_48[i]); }
        body += "],\"dist_slots\":[";
        for (int i = 0; i < 48; ++i) { if (i) body += ","; body += String(g_dist_48[i]); }
        body += "],\"bigdata_sleep_hex\":\"" + bd_sleep_hex + "\"";
        body += ",\"bigdata_spo2_hex\":\"" + bd_spo2_hex + "\"}";

        HTTPClient http;
        String url = buildEdgeBaseUrl() + "/api/qring/history_sync";
        http.begin(url);
        http.setTimeout(4000);
        http.addHeader("Content-Type", "application/json");
        int code = http.POST(body);
        Serial.printf("[EdgeHub] POST history_sync -> HTTP %d (len=%u)\n", code, (unsigned)body.length());
        http.end();
    }

    g_last_poll_ms = millis();
    digitalWrite(C3_LED_PIN, HIGH);

    // 若处于“短连省电共享态 (burst)”，同步完立刻断开蓝牙让给手机 App！
    if (g_ble_mode == "burst" && g_client && g_client->isConnected()) {
        Serial.println("[Mode:burst] Sync done -> disconnecting BLE so phone App can connect freely!");
        g_client->disconnect();
    }
}

static bool connectAndSubscribeRing(const NimBLEAddress& scan_addr) {
    // 关键修复：若 NimBLE 1.4.3 扫描绑定设备返回全零地址，强制回退到固定公钥 MAC 32:30:44:37:1b:01！
    NimBLEAddress target_addr = scan_addr;
    if (String(scan_addr.toString().c_str()) == "00:00:00:00:00:00") {
        target_addr = NimBLEAddress(QRING_TARGET_MAC, BLE_ADDR_PUBLIC);
    }

    if (g_client) {
        if (g_client->isConnected()) g_client->disconnect();
        NimBLEDevice::deleteClient(g_client);
        g_client = nullptr;
    }
    g_client = NimBLEDevice::createClient();
    g_client->setClientCallbacks(&g_client_cbs, false);
    g_client->setConnectTimeout(6);

    Serial.printf("[BLE] Connecting to R08_1B01 (%s) ...\n", target_addr.toString().c_str());
    if (!g_client->connect(target_addr)) {
        Serial.println("[BLE] Connect failed.");
        return false;
    }

    bool sec_ok = g_client->secureConnection();
    if (!sec_ok || !g_client->isConnected()) {
        Serial.printf("[BLE] Bond desync detected (sec_ok=%d conn=%d bonds=%d) -> clearing stale NimBLE bonds & re-pairing!\n",
                      sec_ok ? 1 : 0, g_client->isConnected() ? 1 : 0, NimBLEDevice::getNumBonds());
        if (g_client->isConnected()) g_client->disconnect();
        NimBLEDevice::deleteClient(g_client);
        g_client = nullptr;
        NimBLEDevice::deleteBond(target_addr);
        NimBLEDevice::deleteAllBonds();
        delay(400);

        g_client = NimBLEDevice::createClient();
        g_client->setClientCallbacks(&g_client_cbs, false);
        g_client->setConnectTimeout(6);
        Serial.printf("[BLE] Reconnecting fresh to R08_1B01 (%s) ...\n", target_addr.toString().c_str());
        if (!g_client->connect(target_addr)) {
            Serial.println("[BLE] Fresh reconnect failed (will retry next scan).");
            return false;
        }
        if (!g_client->secureConnection() || !g_client->isConnected()) {
            Serial.println("[BLE] Fresh secureConnection() warn.");
            if (!g_client->isConnected()) return false;
        } else {
            Serial.println("[BLE] Fresh BLE bond established!");
        }
    } else {
        Serial.println("[BLE] Secure BLE bond active!");
    }

    // 1) 订阅 6E40FFF0 主健康通道
    NimBLERemoteService* qSvc = g_client->getService(UUID_QRING_SVC);
    if (qSvc) {
        g_qring_rx = qSvc->getCharacteristic(UUID_QRING_RX);
        g_qring_tx = qSvc->getCharacteristic(UUID_QRING_TX);
        if (g_qring_rx && g_qring_tx && g_qring_tx->canNotify()) {
            g_qring_tx->subscribe(true, onRingNotify);
            uint8_t pkt[16];
            const uint8_t exit_cam[1] = {0x06};
            buildColmiPacket(pkt, 0x02, exit_cam, 1);
            g_qring_rx->writeValue(pkt, 16, false);
            delay(120);
            const uint8_t rd_3b[1] = {0x01};
            buildColmiPacket(pkt, 0x3B, rd_3b, 1);
            g_qring_rx->writeValue(pkt, 16, false);
            delay(250);
        }
    }

    // 2) 订阅 DE5BF728 BigData V2 离线睡眠/血氧通道
    NimBLERemoteService* bdSvc = g_client->getService(UUID_BD_SVC);
    if (bdSvc) {
        g_bd_rx = bdSvc->getCharacteristic(UUID_BD_RX);
        g_bd_tx = bdSvc->getCharacteristic(UUID_BD_TX);
        if (g_bd_tx && g_bd_tx->canNotify()) {
            g_bd_tx->subscribe(true, onBigDataNotify);
            Serial.println("[BigData] DE5BF728 subscribed!");
        }
    }

    // 3) 订阅 0x1812 BLE HID 纯电容触控通道（吞掉 Col02 ReportID=4）+ 读取 0x2A4B Report Map
    g_mouse_handle_cnt = 0;
    g_hid_report_map_hex = "";
    NimBLERemoteService* hidSvc = g_client->getService(NimBLEUUID((uint16_t)0x1812));
    if (hidSvc) {
        auto* chars = hidSvc->getCharacteristics(true);
        if (chars) {
            for (auto* c : *chars) {
                Serial.printf("[HID-CHAR] uuid=%s h=0x%02X R=%d W=%d N=%d I=%d\n",
                              c->getUUID().toString().c_str(), c->getHandle(),
                              c->canRead()?1:0, c->canWrite()?1:0, c->canNotify()?1:0, c->canIndicate()?1:0);
                if (c->getUUID().equals(NimBLEUUID((uint16_t)0x2A4B)) && c->canRead()) {
                    std::string rmap = c->readValue();
                    g_hid_report_map_hex = bytesToHex(reinterpret_cast<const uint8_t*>(rmap.data()), rmap.size());
                    Serial.printf("[HID-MAP] 0x2A4B len=%u hex=%s\n", (unsigned)rmap.size(), g_hid_report_map_hex.c_str());
                }
                if (c->getUUID().equals(NimBLEUUID((uint16_t)0x2A4D)) && c->canNotify()) {
                    uint8_t rep_id = 0, rep_type = 0;
                    NimBLERemoteDescriptor* ref = c->getDescriptor(NimBLEUUID((uint16_t)0x2908));
                    if (ref) {
                        std::string v = ref->readValue();
                        if (v.size() >= 2) {
                            rep_id = static_cast<uint8_t>(v[0]);
                            rep_type = static_cast<uint8_t>(v[1]);
                        }
                    }
                    bool added = false;
                    if ((rep_type == 1 || rep_type == 0) && rep_id != 4 && g_mouse_handle_cnt < 4) {
                        g_mouse_handles[g_mouse_handle_cnt++] = c->getHandle();
                        added = true;
                    }
                    Serial.printf("[HID] 0x2A4D handle=0x%02X rep_id=%u rep_type=%u -> %s\n",
                                  c->getHandle(), rep_id, rep_type, added ? "MOUSE_TOUCH" : "MEDIA_IGNORED");
                    c->subscribe(true, onHidNotify);
                }
            }
        }
        Serial.printf("[HID] 0x1812 ready (mouse_handles=%d)\n", g_mouse_handle_cnt);
    }

    return g_qring_rx != nullptr;
}

void setup() {
    Serial.begin(115200);
    pinMode(C3_LED_PIN, OUTPUT);
    digitalWrite(C3_LED_PIN, HIGH);
    delay(1500);
    Serial.println("\n=== Lingshu V5.3 ESP32-C3 SuperMini QRing Full-Sync Gateway ===");
    ensureWifiConnected();

    NimBLEDevice::init("Lingshu-C3-Gateway");
    NimBLEDevice::setPower(ESP_PWR_LVL_P6);
    NimBLEDevice::setSecurityAuth(true, false, true);
    NimBLEDevice::setSecurityIOCap(BLE_HS_IO_NO_INPUT_OUTPUT);
    Serial.printf("[QRing] Ready! Target=%s | Mode=%s | Poll=%lus\n",
                  QRING_TARGET_MAC, g_ble_mode.c_str(), (unsigned long)(POLL_INTERVAL_MS / 1000));
}

void loop() {
    if (WiFi.status() != WL_CONNECTED) ensureWifiConnected();
    if (WiFi.status() == WL_CONNECTED && !g_http_started) {
        g_http_server.begin();
        g_http_started = true;
    }
    handleLocalHttpRequests();
    flushPendingGestures();

    if (g_release_requested) {
        g_release_requested = false;
        if (g_client && g_client->isConnected()) g_client->disconnect();
    }
    if (g_release_until > 0 && millis() < g_release_until) {
        delay(200);
        return;
    }

    // 状态 A：已连上 R08_1B01（居家常连守护态）
    if (g_ble_connected && g_client && g_client->isConnected()) {
        g_last_seen_ms = millis();
        if (g_need_query_3b && g_qring_rx) {
            g_need_query_3b = false;
            uint8_t pkt[16];
            const uint8_t rd[1] = {0x01};
            buildColmiPacket(pkt, 0x3B, rd, 1);
            g_qring_rx->writeValue(pkt, 16, false);
            delay(250);
        }
        if (g_need_set_3b && g_qring_rx) {
            g_need_set_3b = false;
            uint8_t pkt[16];
            const uint8_t cfg[5] = {0x02, g_pending_3b_b2, g_pending_3b_b3, g_pending_3b_b4, g_pending_3b_b5};
            buildColmiPacket(pkt, 0x3B, cfg, 5);
            g_qring_rx->writeValue(pkt, 16, false);
            Serial.printf("[QRing] Sent Reg 0x3B write: B2=%02X B3=%02X B4=%02X B5=%02X\n",
                          g_pending_3b_b2, g_pending_3b_b3, g_pending_3b_b4, g_pending_3b_b5);
            delay(300);
            const uint8_t rd[1] = {0x01};
            buildColmiPacket(pkt, 0x3B, rd, 1);
            g_qring_rx->writeValue(pkt, 16, false);
            delay(300);
        }
        if (g_need_measure_now) {
            g_need_measure_now = false;
            Serial.println("[QRing] On-demand live measurement + cache sync!");
            runFlashCacheSync(true);
        } else if (g_need_cache_sync_now) {
            g_need_cache_sync_now = false;
            Serial.println("[QRing] On-demand Flash cache sync!");
            runFlashCacheSync(false);
        } else if (millis() - g_last_poll_ms >= POLL_INTERVAL_MS) {
            Serial.println("[QRing] 30-min scheduled cache sync + live vitals...");
            runFlashCacheSync(true);
        }
        delay(50);
        return;
    }

    // burst 模式下：若尚未到 30 分钟且没有手动请求，保持释放蓝牙状态让手机 App 自由连接
    if (g_ble_mode == "burst" && g_last_poll_ms > 0
        && !g_need_measure_now && !g_need_cache_sync_now
        && (millis() - g_last_poll_ms < POLL_INTERVAL_MS)) {
        delay(200);
        return;
    }

    // 状态 B：扫描或直接按固定公钥 MAC 尝试连接 R08_1B01
    NimBLEScan* scan = NimBLEDevice::getScan();
    scan->setActiveScan(true);
    scan->setInterval(80);
    scan->setWindow(60);
    NimBLEScanResults results = scan->start(3, false);

    bool found = false;
    NimBLEAddress found_addr(QRING_TARGET_MAC, BLE_ADDR_PUBLIC);
    int found_rssi = -70;
    String target_mac = String(QRING_TARGET_MAC);
    target_mac.toLowerCase();

    for (int i = 0; i < results.getCount(); ++i) {
        NimBLEAdvertisedDevice dev = results.getDevice(i);
        String mac = String(dev.getAddress().toString().c_str());
        mac.toLowerCase();
        String name = String(dev.getName().c_str());
        if (mac == target_mac || name.startsWith("R08_1B01")) {
            found = true;
            if (mac != "00:00:00:00:00:00") found_addr = dev.getAddress();
            found_rssi = dev.getRSSI();
            Serial.printf("[Scan] Found R08_1B01! rawMAC=%s -> useMAC=%s RSSI=%d\n",
                          mac.c_str(), found_addr.toString().c_str(), found_rssi);
            break;
        }
    }
    int total_seen = results.getCount();
    scan->clearResults();

    uint32_t now = millis();
    if (found) {
        g_last_rssi = found_rssi;
        g_last_seen_ms = now;
        if (connectAndSubscribeRing(found_addr)) {
            g_presence_state = "HOME";
            bool do_live = g_need_measure_now || (g_last_poll_ms == 0);
            g_need_measure_now = false;
            g_need_cache_sync_now = false;
            runFlashCacheSync(do_live);
        }
    } else {
        Serial.printf("[Scan] Waiting for R08_1B01 (%d BLE devs, mode=%s, WiFi=%s)\n",
                      total_seen, g_ble_mode.c_str(),
                      WiFi.status() == WL_CONNECTED ? WiFi.localIP().toString().c_str() : "OFFLINE");
        if (g_last_seen_ms > 0 && (now - g_last_seen_ms) >= AWAY_TIMEOUT_MS && g_presence_state != "AWAY") {
            g_presence_state = "AWAY";
            postVitalsToEdgeHub("AWAY", -100, -1, -1, g_battery_pct);
        }
        delay(2500);
    }
}
