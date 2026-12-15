/**
 * 灵枢智护 V5.0 桌面机器人板级实现（直接放入 78/xiaozhi-esp32/main/boards/lingshu-v5/）
 *
 * 完整串联：
 *  1. 2.8 寸 IPS SPI 横屏（320x240，ST7789/ILI9341 一键切换 + PWM 背光自动息屏/渐亮）
 *  2. ICS43434 + MAX98357 音频一体板（默认 4 线 Duplex，可一键切 6 线 Simplex）
 *  3. HLK-LD2410C / LD2412 24GHz 雷达（靠近 <=2.5m 亮屏待命 + 定时向本地 8002 中枢上报）
 *  4. 底座 360° 悬浮 WS2812B 氛围光环（随对话状态/雷达/后端安全评级变色）
 *  5. 顶部 7mm 物理静音/打断键（GPIO 2，一键打断播报或进入对话）
 */

#include "wifi_board.h"
#include "audio/codecs/no_audio_codec.h"
#include "audio/codecs/box_audio_codec.h"
#include "display/lcd_display.h"
#include "lingshu_aura_face.h"
#include "application.h"
#include "assets/lang_config.h"
#include "button.h"
#include "settings.h"
#include "config.h"
#include "ld2410_driver.h"
#include "halo_led_driver.h"

#include <esp_log.h>
#include <freertos/FreeRTOS.h>
#include <freertos/task.h>
#include <esp_http_client.h>
#include <wifi_manager.h>
#include <driver/spi_common.h>
#include <driver/i2c_master.h>
#include <lwip/sockets.h>
#include <lwip/inet.h>
#include <cstring>
#include <cstdlib>
#include <string>
#include <esp_lcd_panel_io.h>
#include <esp_lcd_panel_ops.h>
#ifdef LINGSHU_LCD_DRIVER_ILI9341
    #include <esp_lcd_ili9341.h>
#else
    #include <esp_lcd_panel_vendor.h>
#endif

#define TAG "LingshuV5Board"

#ifdef LINGSHU_AUDIO_BOX_ES8311_ES7210
class LingshuMeteredBoxCodec : public BoxAudioCodec {
public:
    using BoxAudioCodec::BoxAudioCodec;
    void OutputData(std::vector<int16_t>& data) override {
        lingshu_report_output_pcm(data.data(), data.size());
        BoxAudioCodec::OutputData(data);
    }
};
#endif

class LingshuV5Board : public WifiBoard {
private:
    Button boot_button_;
    Button mute_button_;
    LingshuAuraFaceDisplay* display_ = nullptr;
    LingshuRadarDriver radar_;
    LingshuHaloLed halo_;
    bool screen_awake_ = true;
    int absent_ticks_ = 0;
    int present_ticks_ = 0;
    int report_ticks_ = 0;
    int wake_udp_sock_ = -1;
    std::string edge_radar_url_ = LINGSHU_EDGE_HUB_RADAR_URL;
    std::string discovered_hub_ip_;
    int radar_fail_streak_ = 0;
    bool was_wifi_connected_ = false;
#ifdef LINGSHU_AUDIO_BOX_ES8311_ES7210
    i2c_master_bus_handle_t codec_i2c_bus_ = nullptr;
    uint8_t detected_es8311_addr_ = AUDIO_CODEC_ES8311_ADDR;
    uint8_t detected_es7210_addr_ = AUDIO_CODEC_ES7210_ADDR;

    void InitializeCodecI2c() {
        i2c_master_bus_config_t i2c_bus_cfg = {
            .i2c_port = I2C_NUM_1,
            .sda_io_num = AUDIO_CODEC_I2C_SDA_PIN,
            .scl_io_num = AUDIO_CODEC_I2C_SCL_PIN,
            .clk_source = I2C_CLK_SRC_DEFAULT,
            .glitch_ignore_cnt = 7,
            .intr_priority = 0,
            .trans_queue_depth = 0,
            .flags = {
                .enable_internal_pullup = 1,
            },
        };
        ESP_ERROR_CHECK(i2c_new_master_bus(&i2c_bus_cfg, &codec_i2c_bus_));

        // 启动自动扫描 I2C 总线，自动适配 ES8311 (0x18/0x19) 与 ES7210 (0x40/0x41/0x42/0x43) 不同出厂地址
        int found = 0;
        for (uint16_t addr7 = 0x08; addr7 <= 0x77; ++addr7) {
            if (i2c_master_probe(codec_i2c_bus_, addr7, 30) == ESP_OK) {
                found++;
                uint8_t addr8 = (uint8_t)(addr7 << 1);
                ESP_LOGI(TAG, "Audio I2C device found: 7-bit 0x%02X (8-bit 0x%02X)", addr7, addr8);
                if (addr7 == 0x18 || addr7 == 0x19) {
                    detected_es8311_addr_ = addr8;
                } else if (addr7 >= 0x40 && addr7 <= 0x43) {
                    detected_es7210_addr_ = addr8;
                }
            }
        }
        ESP_LOGI(TAG, "Audio I2C scan done (found=%d): ES8311=0x%02X ES7210=0x%02X (SDA=GPIO%d SCL=GPIO%d PA=GPIO%d)",
                 found, detected_es8311_addr_, detected_es7210_addr_,
                 (int)AUDIO_CODEC_I2C_SDA_PIN, (int)AUDIO_CODEC_I2C_SCL_PIN, (int)AUDIO_CODEC_PA_PIN);
    }
#endif

    // 局域网 UDP 9003 自动发现：热点重开导致电脑 IP 变更时，自动更新雷达、OTA 与 WebSocket 地址，彻底免重烧！
    bool DiscoverEdgeHubUdp() {
        if (!WifiManager::GetInstance().IsConnected()) {
            return false;
        }
        int s = lwip_socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
        if (s < 0) return false;
        int bcast = 1;
        lwip_setsockopt(s, SOL_SOCKET, SO_BROADCAST, &bcast, sizeof(bcast));
        struct timeval tv = {0, 600000};
        lwip_setsockopt(s, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));

        struct sockaddr_in dst = {};
        dst.sin_family = AF_INET;
        dst.sin_port = htons(9003);
        dst.sin_addr.s_addr = htonl(INADDR_BROADCAST);
        const char* query = "WHO_IS_LINGSHU_HUB|s3|" LINGSHU_DEVICE_ID;
        lwip_sendto(s, query, strlen(query), 0, (struct sockaddr*)&dst, sizeof(dst));

        char buf[96] = {};
        struct sockaddr_in src = {};
        socklen_t slen = sizeof(src);
        int n = lwip_recvfrom(s, buf, sizeof(buf) - 1, 0, (struct sockaddr*)&src, &slen);
        lwip_close(s);
        if (n <= 0) {
            return false;
        }
        buf[n] = '\0';
        if (strncmp(buf, "LINGSHU_HUB|", 12) != 0) {
            return false;
        }

        int edge_port = 8002, ota_port = 8003, ws_port = 8001;
        sscanf(buf + 12, "%d|%d|%d", &edge_port, &ota_port, &ws_port);
        char ip_buf[32] = {};
        inet_ntoa_r(src.sin_addr, ip_buf, sizeof(ip_buf));
        std::string ip(ip_buf);
        if (ip.empty()) return false;

        edge_radar_url_ = "http://" + ip + ":" + std::to_string(edge_port) + "/api/radar/event";
        if (ip != discovered_hub_ip_) {
            discovered_hub_ip_ = ip;
            std::string new_ota = "http://" + ip + ":" + std::to_string(ota_port) + "/xiaozhi/ota/";
            std::string new_ws = "ws://" + ip + ":" + std::to_string(ws_port) + "/xiaozhi/v1/";
            Settings wifi_cfg("wifi", true);
            if (wifi_cfg.GetString("ota_url") != new_ota) {
                wifi_cfg.SetString("ota_url", new_ota);
            }
            Settings ws_cfg("websocket", true);
            if (ws_cfg.GetString("url") != new_ws) {
                ws_cfg.SetString("url", new_ws);
            }
            ESP_LOGI(TAG, "Auto-discovered Lingshu Hub via UDP 9003: ip=%s -> OTA/WS/Radar updated", ip.c_str());
        }
        return true;
    }

    // 非阻塞监听 UDP 9002 端口：当指环三击呼救/红警/归家迎宾触发且 ESP32-S3 处于待命休眠态时，
    // 由 :8002 中枢毫秒级唤醒亮屏、切表情、响提示音并主动打开 WebSocket 播报语音！
    void PollWakeUdp() {
        if (!WifiManager::GetInstance().IsConnected()) {
            return;
        }
        if (wake_udp_sock_ < 0) {
            int s = lwip_socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
            if (s < 0) return;
            int reuse = 1;
            lwip_setsockopt(s, SOL_SOCKET, SO_REUSEADDR, &reuse, sizeof(reuse));
            struct sockaddr_in addr = {};
            addr.sin_family = AF_INET;
            addr.sin_port = htons(9002);
            addr.sin_addr.s_addr = htonl(INADDR_ANY);
            if (lwip_bind(s, (struct sockaddr*)&addr, sizeof(addr)) == 0) {
                wake_udp_sock_ = s;
                ESP_LOGI(TAG, "Standby UDP wake-to-speak listener ready on port 9002");
            } else {
                lwip_close(s);
                return;
            }
        }

        char buf[220];
        struct sockaddr_in src = {};
        socklen_t slen = sizeof(src);
        int n = lwip_recvfrom(wake_udp_sock_, buf, sizeof(buf) - 1, MSG_DONTWAIT,
                              (struct sockaddr*)&src, &slen);
        if (n <= 0) return;
        buf[n] = '\0';
        ESP_LOGI(TAG, "UDP wake packet (%d B): %s", n, buf);

        // 格式: WAKE|<halo>|<emotion>|<short_msg>
        bool is_red = (strstr(buf, "red_flash") != nullptr);
        bool is_amber = (strstr(buf, "amber") != nullptr);
        screen_awake_ = true;
        absent_ticks_ = 0;
        GetBacklight()->SetBrightness(100);
        if (is_red) {
            halo_.SetMode(HaloMode::RED_FLASH);
        } else if (is_amber) {
            halo_.SetMode(HaloMode::AMBER);
        } else {
            halo_.SetMode(HaloMode::WARM_WHITE);
        }

        // 解析第 3、4 段（emotion 与提示文本）
        std::string emo = is_red ? "shocked" : "happy";
        std::string msg;
        char* p1 = strchr(buf, '|');
        char* p2 = p1 ? strchr(p1 + 1, '|') : nullptr;
        char* p3 = p2 ? strchr(p2 + 1, '|') : nullptr;
        if (p2 && p3 && p3 > p2 + 1) {
            emo.assign(p2 + 1, p3 - (p2 + 1));
            msg.assign(p3 + 1);
        }

        Application::GetInstance().Schedule([this, is_red, emo, msg]() {
            auto& app = Application::GetInstance();
            if (is_red) {
                app.PlaySound(Lang::Sounds::OGG_EXCLAMATION);
            }
            if (display_) {
                display_->SetEmotion(emo.c_str());
                if (!msg.empty()) {
                    display_->SetChatMessage("assistant", msg.c_str());
                }
            }
            // 若当前处于待命态（WebSocket 未连），立刻主动拉起会话，让 :8003/api/lingshu/speak 秒级播报！
            if (app.GetDeviceState() == kDeviceStateIdle) {
                ESP_LOGI(TAG, "Waking ESP32-S3 from idle -> opening WebSocket for proactive speech!");
                app.ToggleChatState();
            }
        });
    }

    void InitializeSpiDisplay() {
        spi_bus_config_t buscfg = {};
        buscfg.mosi_io_num = DISPLAY_MOSI_PIN;
        buscfg.miso_io_num = GPIO_NUM_NC;
        buscfg.sclk_io_num = DISPLAY_CLK_PIN;
        buscfg.quadwp_io_num = GPIO_NUM_NC;
        buscfg.quadhd_io_num = GPIO_NUM_NC;
        buscfg.max_transfer_sz = DISPLAY_WIDTH * 40 * sizeof(uint16_t);
        ESP_ERROR_CHECK(spi_bus_initialize(DISPLAY_SPI_HOST, &buscfg, SPI_DMA_CH_AUTO));

        esp_lcd_panel_io_handle_t panel_io = nullptr;
        esp_lcd_panel_io_spi_config_t io_config = {};
        io_config.cs_gpio_num = DISPLAY_CS_PIN;
        io_config.dc_gpio_num = DISPLAY_DC_PIN;
        io_config.spi_mode = 0;
        io_config.pclk_hz = 40 * 1000 * 1000;
        io_config.trans_queue_depth = 10;
        io_config.lcd_cmd_bits = 8;
        io_config.lcd_param_bits = 8;
        ESP_ERROR_CHECK(esp_lcd_new_panel_io_spi(DISPLAY_SPI_HOST, &io_config, &panel_io));

        esp_lcd_panel_handle_t panel = nullptr;
        esp_lcd_panel_dev_config_t panel_config = {};
        panel_config.reset_gpio_num = DISPLAY_RST_PIN;
        panel_config.rgb_ele_order = LCD_RGB_ELEMENT_ORDER_RGB;
        panel_config.bits_per_pixel = 16;
#ifdef LINGSHU_LCD_DRIVER_ILI9341
        ESP_ERROR_CHECK(esp_lcd_new_panel_ili9341(panel_io, &panel_config, &panel));
#else
        ESP_ERROR_CHECK(esp_lcd_new_panel_st7789(panel_io, &panel_config, &panel));
#endif
        ESP_ERROR_CHECK(esp_lcd_panel_reset(panel));
        ESP_ERROR_CHECK(esp_lcd_panel_init(panel));
        ESP_ERROR_CHECK(esp_lcd_panel_invert_color(panel, DISPLAY_INVERT_COLOR));
        ESP_ERROR_CHECK(esp_lcd_panel_swap_xy(panel, DISPLAY_SWAP_XY));
        ESP_ERROR_CHECK(esp_lcd_panel_mirror(panel, DISPLAY_MIRROR_X, DISPLAY_MIRROR_Y));

        display_ = new LingshuAuraFaceDisplay(panel_io, panel, DISPLAY_WIDTH, DISPLAY_HEIGHT,
                                              DISPLAY_OFFSET_X, DISPLAY_OFFSET_Y,
                                              DISPLAY_MIRROR_X, DISPLAY_MIRROR_Y, DISPLAY_SWAP_XY);
    }

    void InitializeButtons() {
        boot_button_.OnClick([this]() {
            auto& app = Application::GetInstance();
            if (app.GetDeviceState() == kDeviceStateStarting) {
                EnterWifiConfigMode();
                return;
            }
            app.ToggleChatState();
        });

        // 顶部 7mm 物理静音/打断键：一键打断当前播报或唤醒对话
        mute_button_.OnClick([this]() {
            auto& app = Application::GetInstance();
            app.ToggleChatState();
        });
    }

    bool ReportRadarToEdgeHub(const RadarReading& r, int sedentary_min) {
        if (!WifiManager::GetInstance().IsConnected()) {
            return false;
        }
        char payload[240];
        const char* state_str = r.target_state == 0 ? "NONE"
                              : r.target_state == 1 ? "MOVING"
                              : r.target_state == 2 ? "STATIONARY" : "BOTH";
        uint16_t dist = r.detect_dist_cm > 1200 ? 1200 : r.detect_dist_cm;
        snprintf(payload, sizeof(payload),
                 "{\"device_id\":\"%s\",\"presence\":%s,\"target_state\":\"%s\",\"distance_cm\":%u,\"sedentary_minutes\":%d,\"cr5_workbench_active\":false}",
                 LINGSHU_DEVICE_ID, r.presence ? "true" : "false", state_str, dist, sedentary_min);

        esp_http_client_config_t cfg = {};
        cfg.url = edge_radar_url_.c_str();
        cfg.method = HTTP_METHOD_POST;
        cfg.timeout_ms = 1200;
        esp_http_client_handle_t client = esp_http_client_init(&cfg);
        if (!client) return false;
        esp_http_client_set_header(client, "Content-Type", "application/json");
        esp_http_client_set_post_field(client, payload, strlen(payload));
        esp_err_t err = esp_http_client_perform(client);
        bool ok = (err == ESP_OK);
        if (ok) {
            int code = esp_http_client_get_status_code(client);
            ESP_LOGD(TAG, "Radar POST -> HTTP %d (%s, %u cm)", code, state_str, dist);
        } else {
            ESP_LOGW(TAG, "Radar POST (%s) failed: %s", edge_radar_url_.c_str(), esp_err_to_name(err));
        }
        esp_http_client_cleanup(client);
        return ok;
    }

    static void RadarTaskEntry(void* arg) {
        static_cast<LingshuV5Board*>(arg)->RadarTaskLoop();
    }

    // 独立 6KB FreeRTOS 任务运行雷达轮询、光环闪烁与 HTTP 上报（绝不阻塞 esp_timer 与语音任务！）
    void RadarTaskLoop() {
        bool last_reported_presence = false;
        bool last_estop_zone = false;
        int last_reported_dist = -1;
        int min_gap_ticks = 4; // 最小 2 秒间隔，防止桌面近距离时高频刷屏
        bool first_report_sent = false;
        int diag_ticks = 0;

        int sub_tick = 0;
        while (true) {
            bool wifi_ok = WifiManager::GetInstance().IsConnected();
            if (wifi_ok && !was_wifi_connected_) {
                was_wifi_connected_ = true;
                radar_fail_streak_ = 0;
                DiscoverEdgeHubUdp();
            } else if (!wifi_ok) {
                was_wifi_connected_ = false;
            }
            PollWakeUdp();
            sub_tick++;
            if (sub_tick < 3) {
                vTaskDelay(pdMS_TO_TICKS(160));
                continue;
            }
            sub_tick = 0;
            halo_.TickFlash();
            RadarReading r;
            bool got_uart = radar_.Poll(r);
            bool urgent_report = false;

            if (r.presence && r.detect_dist_cm <= RADAR_WAKE_DISTANCE_CM) {
                absent_ticks_ = 0;
                present_ticks_++;
                if (display_) {
                    display_->SetIdleSleepy(false);
                }
                if (!screen_awake_) {
                    screen_awake_ = true;
                    GetBacklight()->SetBrightness(80);
                    halo_.SetMode(HaloMode::WARM_WHITE);
                    if (display_) {
                        display_->TriggerRadarGreet();
                    }
                    ESP_LOGI(TAG, "Radar detected person at %u cm -> wake screen, greet & halo", r.detect_dist_cm);
                    urgent_report = true;
                }
            } else if (!r.presence) {
                absent_ticks_++;
                if (absent_ticks_ == 36 && display_) { // 无人 18 秒先轻柔犯困打哈欠飘 Zzz
                    display_->SetIdleSleepy(true);
                }
                if (absent_ticks_ >= 60) { // 连续无人 30 秒：渐暗息屏护眼并清零久坐计时
                    present_ticks_ = 0;
                    if (screen_awake_) {
                        screen_awake_ = false;
                        GetBacklight()->SetBrightness(5);
                        halo_.SetMode(HaloMode::OFF);
                        urgent_report = true;
                    }
                }
            }

            bool in_estop = r.presence && r.detect_dist_cm > 0 && r.detect_dist_cm <= RADAR_ESTOP_DISTANCE_CM;
            if (r.presence != last_reported_presence || in_estop != last_estop_zone) {
                urgent_report = true;
            }
            if (last_reported_dist >= 0 && std::abs((int)r.detect_dist_cm - last_reported_dist) >= 25) {
                urgent_report = true;
            }

            report_ticks_++;
            diag_ticks++;
            if (diag_ticks >= 40) { // 每 20 秒打印一条串口诊断，便于排查雷达供电与接线
                diag_ticks = 0;
                ESP_LOGI(TAG, "Radar status: uart_locked=%d presence=%d state=%u dist=%ucm (mov=%u sta=%u)",
                         radar_.HasUartFrames() ? 1 : 0, r.presence ? 1 : 0, r.target_state,
                         r.detect_dist_cm, r.moving_dist_cm, r.static_dist_cm);
            }

            // 首次联网立马上报；状态变化/距离显著变化按 >=2s 限流上报；平稳期每 10 秒（20 ticks）心跳上报
            bool should_report = false;
            if (!first_report_sent && WifiManager::GetInstance().IsConnected() && (got_uart || report_ticks_ >= 6)) {
                should_report = true;
            } else if (urgent_report && report_ticks_ >= min_gap_ticks) {
                should_report = true;
            } else if (report_ticks_ >= 20) {
                should_report = true;
            }

            if (should_report && WifiManager::GetInstance().IsConnected()) {
                report_ticks_ = 0;
                first_report_sent = true;
                last_reported_presence = r.presence;
                last_estop_zone = in_estop;
                last_reported_dist = (int)r.detect_dist_cm;
                int sedentary_min = (present_ticks_ * 500) / 60000;
                if (ReportRadarToEdgeHub(r, sedentary_min)) {
                    radar_fail_streak_ = 0;
                } else {
                    radar_fail_streak_++;
                    if (radar_fail_streak_ >= 2) {
                        radar_fail_streak_ = 0;
                        DiscoverEdgeHubUdp();
                    }
                }
            }

            vTaskDelay(pdMS_TO_TICKS(160));
        }
    }

public:
    LingshuV5Board()
        : boot_button_(BOOT_BUTTON_GPIO),
          mute_button_(MUTE_INTERRUPT_BUTTON_GPIO) {
        // 首次升级「灵枢极光萌眼」时，将默认主题自动切换为纯黑沉浸暗色模式（后续仍支持语音/MCP 自由切换）
        {
            Settings lingshu_cfg("lingshu", true);
            if (lingshu_cfg.GetInt("aura_theme_v1", 0) == 0) {
                Settings display_cfg("display", true);
                display_cfg.SetString("theme", "dark");
                lingshu_cfg.SetInt("aura_theme_v1", 1);
                ESP_LOGI(TAG, "Migrated default display theme to obsidian dark for Lingshu Aura Eyes");
            }
        }
#ifdef LINGSHU_AUDIO_BOX_ES8311_ES7210
        InitializeCodecI2c();
#endif
        InitializeSpiDisplay();
        InitializeButtons();
        GetBacklight()->SetBrightness(80);
        halo_.Init();
        radar_.Init();

        // 独立 6144 字节低优先级任务，避免 HTTP 阻塞主音频/UI 定时器！
        xTaskCreate(RadarTaskEntry, "lingshu_radar", 6144, this, 3, nullptr);
    }

    virtual AudioCodec* GetAudioCodec() override {
#ifdef LINGSHU_AUDIO_BOX_ES8311_ES7210
        static LingshuMeteredBoxCodec audio_codec(
            codec_i2c_bus_,
            AUDIO_INPUT_SAMPLE_RATE, AUDIO_OUTPUT_SAMPLE_RATE,
            AUDIO_I2S_GPIO_MCLK, AUDIO_I2S_GPIO_BCLK, AUDIO_I2S_GPIO_WS,
            AUDIO_I2S_GPIO_DOUT, AUDIO_I2S_GPIO_DIN, AUDIO_CODEC_PA_PIN,
            detected_es8311_addr_, detected_es7210_addr_, AUDIO_INPUT_REFERENCE,
            28.0f,  // Physical MIC1 gain
            2,      // Physical MIC3 playback AEC reference input
            0.0f);
        return &audio_codec;
#elif defined(AUDIO_I2S_METHOD_SIMPLEX)
        static NoAudioCodecSimplex audio_codec(
            AUDIO_INPUT_SAMPLE_RATE, AUDIO_OUTPUT_SAMPLE_RATE,
            AUDIO_I2S_SPK_GPIO_BCLK, AUDIO_I2S_SPK_GPIO_LRCK, AUDIO_I2S_SPK_GPIO_DOUT,
            AUDIO_I2S_MIC_GPIO_SCK, AUDIO_I2S_MIC_GPIO_WS, AUDIO_I2S_MIC_GPIO_DIN);
#else
        static NoAudioCodecDuplex audio_codec(
            AUDIO_INPUT_SAMPLE_RATE, AUDIO_OUTPUT_SAMPLE_RATE,
            AUDIO_I2S_GPIO_BCLK, AUDIO_I2S_GPIO_WS, AUDIO_I2S_GPIO_DOUT, AUDIO_I2S_GPIO_DIN);
#endif
        return &audio_codec;
    }

    virtual Display* GetDisplay() override { return display_; }

    virtual Backlight* GetBacklight() override {
        static PwmBacklight backlight(DISPLAY_BACKLIGHT_PIN, DISPLAY_BACKLIGHT_OUTPUT_INVERT);
        return &backlight;
    }
};

DECLARE_BOARD(LingshuV5Board);
