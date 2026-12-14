#ifndef _LINGSHU_V5_BOARD_CONFIG_H_
#define _LINGSHU_V5_BOARD_CONFIG_H_

#include <driver/gpio.h>

// ============================================================================
// 灵枢智护 V5.0 桌面机器人板级引脚配置（1:1 严格匹配 wiring_schematic_V5_detailed.png）
// 主控：ESP32-S3-DevKitC-1 N16R8（完全避开 PSRAM 35-37、USB 19/20、Strapping 0/3/45/46
//       及 DevKitC v1.0 GPIO48 / v1.1 GPIO38 板载 RGB 灯！）
// ============================================================================

// ---------- 1. 音频模块（V5.4 全双工硬件 AEC：ES7210 + ES8311 + NS4150B 3W 10P 一体板）----------
// 10P 逐针映射：MCK(GPIO16) / MBK(GPIO15) / WS(GPIO4) / DI(GPIO7) / DO(GPIO6) / EN*(GPIO5) / SDA(GPIO41) / SCL(GPIO42) / VCC(5V) / GND
// 如需退回旧鹿小班 ICS43434+MAX98357A，注释下一行并取消 LINGSHU_AUDIO_6WIRE_SIMPLEX 注释即可
#define LINGSHU_AUDIO_BOX_ES8311_ES7210
// #define LINGSHU_AUDIO_6WIRE_SIMPLEX

#ifdef LINGSHU_AUDIO_BOX_ES8311_ES7210
    #define AUDIO_INPUT_SAMPLE_RATE     24000
    #define AUDIO_OUTPUT_SAMPLE_RATE    24000
    #define AUDIO_INPUT_REFERENCE       true
    #define AUDIO_I2S_GPIO_MCLK         GPIO_NUM_16
    #define AUDIO_I2S_GPIO_BCLK         GPIO_NUM_15
    #define AUDIO_I2S_GPIO_WS           GPIO_NUM_4
    #define AUDIO_I2S_GPIO_DOUT         GPIO_NUM_7
    #define AUDIO_I2S_GPIO_DIN          GPIO_NUM_6
    #define AUDIO_CODEC_PA_PIN          GPIO_NUM_5
    #define AUDIO_CODEC_I2C_SDA_PIN     GPIO_NUM_41
    #define AUDIO_CODEC_I2C_SCL_PIN     GPIO_NUM_42
    #define AUDIO_CODEC_ES8311_ADDR     ES8311_CODEC_DEFAULT_ADDR
    #define AUDIO_CODEC_ES7210_ADDR     ES7210_CODEC_DEFAULT_ADDR
#elif defined(LINGSHU_AUDIO_6WIRE_SIMPLEX)
    #define AUDIO_INPUT_SAMPLE_RATE     16000
    #define AUDIO_OUTPUT_SAMPLE_RATE    24000
    #define AUDIO_I2S_METHOD_SIMPLEX
    #define AUDIO_I2S_MIC_GPIO_WS       GPIO_NUM_4
    #define AUDIO_I2S_MIC_GPIO_SCK      GPIO_NUM_5
    #define AUDIO_I2S_MIC_GPIO_DIN      GPIO_NUM_6
    #define AUDIO_I2S_SPK_GPIO_DOUT     GPIO_NUM_7
    #define AUDIO_I2S_SPK_GPIO_BCLK     GPIO_NUM_15
    #define AUDIO_I2S_SPK_GPIO_LRCK     GPIO_NUM_16
#else
    // 备用：4线共用时钟一体板
    #define AUDIO_INPUT_SAMPLE_RATE     16000
    #define AUDIO_OUTPUT_SAMPLE_RATE    16000
    #define AUDIO_I2S_GPIO_WS           GPIO_NUM_4
    #define AUDIO_I2S_GPIO_BCLK         GPIO_NUM_5
    #define AUDIO_I2S_GPIO_DIN          GPIO_NUM_6
    #define AUDIO_I2S_GPIO_DOUT         GPIO_NUM_7
#endif

// ---------- 2. 2.8 寸 IPS SPI 成品屏（81.2x51mm，横装 320x240，8P排针朝右 +X）----------
// 拿到商家回复后确认驱动芯片：默认 ST7789；若是 ILI9341 则注释 ST7789、启用 ILI9341
#define LINGSHU_LCD_DRIVER_ST7789
// #define LINGSHU_LCD_DRIVER_ILI9341

#define DISPLAY_SPI_HOST            SPI2_HOST
#define DISPLAY_CS_PIN              GPIO_NUM_10
#define DISPLAY_MOSI_PIN            GPIO_NUM_11
#define DISPLAY_CLK_PIN             GPIO_NUM_12
#define DISPLAY_DC_PIN              GPIO_NUM_13
#define DISPLAY_RST_PIN             GPIO_NUM_14
#define DISPLAY_BACKLIGHT_PIN       GPIO_NUM_21
#define DISPLAY_BACKLIGHT_OUTPUT_INVERT false

// 屏幕横屏安装参数（若画面上下/左右反了，仅微调 MIRROR_X / MIRROR_Y）
#define DISPLAY_WIDTH               320
#define DISPLAY_HEIGHT              240
#define DISPLAY_SWAP_XY             true
#define DISPLAY_MIRROR_X            true
#define DISPLAY_MIRROR_Y            false
#define DISPLAY_INVERT_COLOR        true
#define DISPLAY_OFFSET_X            0
#define DISPLAY_OFFSET_Y            0

// ---------- 3. 24GHz 存在测距雷达（HLK-LD2410C / HLK-LD2412 通吃）----------
// 若选购 LD2412（默认波特率 115200），取消下一行注释即可；默认 LD2410C（256000）
// #define LINGSHU_RADAR_MODEL_LD2412

#define RADAR_UART_PORT             UART_NUM_1
#define RADAR_UART_TX_PIN           GPIO_NUM_17   // 接雷达 RX（交叉！）
#define RADAR_UART_RX_PIN           GPIO_NUM_18   // 接雷达 TX（交叉！）
#define RADAR_OUT_PIN               GPIO_NUM_8    // 雷达硬件有人高电平引脚
#ifdef LINGSHU_RADAR_MODEL_LD2412
    #define RADAR_UART_BAUD_RATE    115200
#else
    #define RADAR_UART_BAUD_RATE    256000
#endif

#define RADAR_WAKE_DISTANCE_CM      250           // <= 2.5m 自动亮眼待命
#define RADAR_ESTOP_DISTANCE_CM     80            // <= 0.8m 机械臂工位防侵入距离

// ---------- 4. 底座 360° 悬浮氛围光环（3~4mm 极窄 5V WS2812B 软灯带）----------
#define HALO_LED_GPIO               GPIO_NUM_9    // 串 330Ω 电阻接灯带 DIN
#define HALO_LED_COUNT              18            // 绕底槽 30~31cm 约 18 颗灯珠
#define HALO_LED_MAX_BRIGHTNESS     64            // 硬件级上限 25%（<180mA 防掉电且桌面柔和不刺眼）

// ---------- 5. 物理按键 ----------
#define BOOT_BUTTON_GPIO            GPIO_NUM_0    // 开发板自带 BOOT 键
#define MUTE_INTERRUPT_BUTTON_GPIO  GPIO_NUM_2    // 顶壳 7mm 物理静音/打断键（另一端接 GND）

// ---------- 6. 本地灵枢边缘中枢上报地址（当前电脑局域网热点 IP）----------
#ifndef LINGSHU_EDGE_HUB_RADAR_URL
#define LINGSHU_EDGE_HUB_RADAR_URL  "http://192.168.1.100:8002/api/radar/event"
#endif
#define LINGSHU_DEVICE_ID           "lingshu-v5-livingroom-01"

#endif // _LINGSHU_V5_BOARD_CONFIG_H_
