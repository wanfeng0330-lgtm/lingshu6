#ifndef _LINGSHU_LD2410_DRIVER_H_
#define _LINGSHU_LD2410_DRIVER_H_

#include <cstdint>
#include <cstring>
#include <driver/gpio.h>
#include <driver/uart.h>
#include <esp_log.h>
#include "config.h"

struct RadarReading {
    bool presence = false;
    uint8_t target_state = 0;       // 0=无人, 1=运动, 2=静止, 3=运动+静止
    uint16_t moving_dist_cm = 999;
    uint16_t static_dist_cm = 999;
    uint16_t detect_dist_cm = 999;  // 综合有效探测距离（厘米）
};

/**
 * HLK-LD2410C / LD2412 极简帧解析驱动（标准上报帧头 F4 F3 F2 F1，帧尾 F8 F7 F6 F5）
 * 同时读取硬件 OUT 引脚做毫秒级零延迟兜底，即使串口线松动也能保底感知人体存在！
 */
class LingshuRadarDriver {
public:
    void Init() {
        gpio_config_t io_conf = {};
        io_conf.pin_bit_mask = (1ULL << RADAR_OUT_PIN);
        io_conf.mode = GPIO_MODE_INPUT;
        io_conf.pull_down_en = GPIO_PULLDOWN_ENABLE;
        gpio_config(&io_conf);

        uart_config_t uart_cfg = {};
        uart_cfg.baud_rate = RADAR_UART_BAUD_RATE;
        uart_cfg.data_bits = UART_DATA_8_BITS;
        uart_cfg.parity = UART_PARITY_DISABLE;
        uart_cfg.stop_bits = UART_STOP_BITS_1;
        uart_cfg.flow_ctrl = UART_HW_FLOWCTRL_DISABLE;
        uart_cfg.source_clk = UART_SCLK_DEFAULT;

        uart_driver_install(RADAR_UART_PORT, 512, 0, 0, nullptr, 0);
        uart_param_config(RADAR_UART_PORT, &uart_cfg);
        uart_set_pin(RADAR_UART_PORT, RADAR_UART_TX_PIN, RADAR_UART_RX_PIN, UART_PIN_NO_CHANGE, UART_PIN_NO_CHANGE);
        ESP_LOGI("LingshuRadar", "UART1 initialized (TX=%d, RX=%d, OUT=%d, baud=%d)",
                 RADAR_UART_TX_PIN, RADAR_UART_RX_PIN, RADAR_OUT_PIN, RADAR_UART_BAUD_RATE);
    }

    bool Poll(RadarReading& out) {
        bool hw_out = gpio_get_level(RADAR_OUT_PIN) == 1;
        uint8_t buf[256];
        int len = uart_read_bytes(RADAR_UART_PORT, buf, sizeof(buf), pdMS_TO_TICKS(15));
        if (len >= 23) {
            // 倒序扫描取最新一帧 LD2410 标准基础数据帧：头 F4 F3 F2 F1 + 02 AA + 尾 55 00 F8 F7 F6 F5
            for (int i = len - 23; i >= 0; --i) {
                if (buf[i] == 0xF4 && buf[i + 1] == 0xF3 && buf[i + 2] == 0xF2 && buf[i + 3] == 0xF1 &&
                    buf[i + 6] == 0x02 && buf[i + 7] == 0xAA &&
                    buf[i + 17] == 0x55 && buf[i + 18] == 0x00 &&
                    buf[i + 19] == 0xF8 && buf[i + 20] == 0xF7 && buf[i + 21] == 0xF6 && buf[i + 22] == 0xF5) {
                    out.target_state = buf[i + 8];
                    out.moving_dist_cm = static_cast<uint16_t>(buf[i + 9] | (buf[i + 10] << 8));
                    out.static_dist_cm = static_cast<uint16_t>(buf[i + 12] | (buf[i + 13] << 8));
                    uint16_t det = static_cast<uint16_t>(buf[i + 15] | (buf[i + 16] << 8));
                    if (det == 0 && out.target_state != 0) {
                        det = (out.moving_dist_cm > 0) ? out.moving_dist_cm : out.static_dist_cm;
                    }
                    if (det > 1200) det = 1200;
                    out.detect_dist_cm = det;
                    out.presence = (out.target_state != 0) || hw_out;
                    if (!uart_frame_seen_) {
                        uart_frame_seen_ = true;
                        ESP_LOGI("LingshuRadar", "LD2410C UART1 frame locked! state=%u dist=%ucm mov=%ucm sta=%ucm out=%d",
                                 out.target_state, out.detect_dist_cm, out.moving_dist_cm, out.static_dist_cm, hw_out ? 1 : 0);
                    }
                    last_ = out;
                    return true;
                }
            }
        }
        // 串口本轮无新帧时，以硬件 OUT 脚兜底更新存在状态
        last_.presence = hw_out;
        if (!hw_out) {
            last_.target_state = 0;
            last_.detect_dist_cm = 999;
        } else if (last_.detect_dist_cm > 1200) {
            last_.detect_dist_cm = 120;
        }
        out = last_;
        return false;
    }

    bool HasUartFrames() const { return uart_frame_seen_; }

private:
    RadarReading last_{};
    bool uart_frame_seen_ = false;
};

#endif // _LINGSHU_LD2410_DRIVER_H_
