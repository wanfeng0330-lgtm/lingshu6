#ifndef _LINGSHU_HALO_LED_DRIVER_H_
#define _LINGSHU_HALO_LED_DRIVER_H_

#include <cstdint>
#include <led_strip.h>
#include <esp_log.h>
#include "config.h"

enum class HaloMode {
    OFF,
    WARM_WHITE,   // 归家迎宾 / 绿色安全待机（2700K 柔和暖白光晕）
    CYAN,         // 语音聆听 / 对话交互态（治愈青蓝）
    AMBER,        // 久坐提醒 / RASC 黄色关注态（温暖琥珀）
    RED_FLASH     // RASC 红色预警 / 机械臂急停态（红色闪烁）
};

/**
 * 方案 1 底座 360° 桌面漫反射光环驱动（GPIO 9 + 330Ω 电阻 + 18 颗极窄 WS2812B）。
 * 内置亮度硬件封顶（HALO_LED_MAX_BRIGHTNESS=64，约 25%），确保柔和漫反射且整机电流 <180mA。
 */
class LingshuHaloLed {
public:
    void Init() {
        led_strip_config_t strip_cfg = {};
        strip_cfg.strip_gpio_num = HALO_LED_GPIO;
        strip_cfg.max_leds = HALO_LED_COUNT;
        strip_cfg.led_model = LED_MODEL_WS2812;
        strip_cfg.color_component_format = LED_STRIP_COLOR_COMPONENT_FMT_GRB;

        led_strip_rmt_config_t rmt_cfg = {};
        rmt_cfg.resolution_hz = 10 * 1000 * 1000; // 10 MHz RMT 时钟

        esp_err_t err = led_strip_new_rmt_device(&strip_cfg, &rmt_cfg, &strip_);
        if (err != ESP_OK) {
            ESP_LOGW("LingshuHalo", "WS2812B halo init skipped (err=%d)", (int)err);
            strip_ = nullptr;
            return;
        }
        SetMode(HaloMode::WARM_WHITE);
        ESP_LOGI("LingshuHalo", "360-deg WS2812B halo ready on GPIO %d (%d LEDs)", HALO_LED_GPIO, HALO_LED_COUNT);
    }

    void SetMode(HaloMode mode) {
        mode_ = mode;
        switch (mode) {
            case HaloMode::OFF:        FillScaled(0, 0, 0); break;
            case HaloMode::WARM_WHITE: FillScaled(255, 195, 115); break;
            case HaloMode::CYAN:       FillScaled(30, 210, 235); break;
            case HaloMode::AMBER:      FillScaled(255, 140, 15); break;
            case HaloMode::RED_FLASH:  FillScaled(255, 20, 20); break;
        }
    }

    // 可由 500ms 定时器周期调用，实现红警闪烁
    void TickFlash() {
        if (mode_ != HaloMode::RED_FLASH) return;
        flash_on_ = !flash_on_;
        if (flash_on_) FillScaled(255, 20, 20);
        else FillScaled(25, 0, 0);
    }

private:
    void FillScaled(uint8_t r, uint8_t g, uint8_t b) {
        if (!strip_) return;
        uint8_t sr = static_cast<uint8_t>((r * HALO_LED_MAX_BRIGHTNESS) / 255);
        uint8_t sg = static_cast<uint8_t>((g * HALO_LED_MAX_BRIGHTNESS) / 255);
        uint8_t sb = static_cast<uint8_t>((b * HALO_LED_MAX_BRIGHTNESS) / 255);
        for (int i = 0; i < HALO_LED_COUNT; ++i) {
            led_strip_set_pixel(strip_, i, sr, sg, sb);
        }
        led_strip_refresh(strip_);
    }

    led_strip_handle_t strip_ = nullptr;
    HaloMode mode_ = HaloMode::OFF;
    bool flash_on_ = true;
};

#endif // _LINGSHU_HALO_LED_DRIVER_H_
