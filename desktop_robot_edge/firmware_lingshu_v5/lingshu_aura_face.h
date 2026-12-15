#ifndef _LINGSHU_AURA_FACE_H_
#define _LINGSHU_AURA_FACE_H_

#include "display/lcd_display.h"

#include <atomic>
#include <cstdint>
#include <string>

// Lock-free global output PCM level (0.0 .. 1.0) updated by LingshuMeteredBoxCodec::OutputData
// for real-time voice lip-sync & music-beat equalizer rendering at 30 FPS.
void lingshu_report_output_pcm(const int16_t* samples, size_t count);
float lingshu_get_output_audio_level();

/**
 * 灵枢智护 V5.5 · 程序化 30FPS 活物极光萌脸显示引擎 (LingshuAuraFaceDisplay)
 *
 * 融合参考开源架构：
 *  - 0015/lvgl_kawaii_face   : LVGL 9 lv_canvas 实时绘制、腮红、眼泪、汗滴、星星眼
 *  - FluxGarage/RoboEyes     : 好奇单眼透视缩放、大笑弹跳、困惑左右摇晃、自动眨眼
 *  - ElroyChenWI/esp32-robot-eyes : 指数平滑形变、自然扫视微动、双层光泽发光瞳孔与弧形眼睑
 *  - stack-chan/m5stack-avatar    : 实时音频口型同步、呼吸起伏、漫画气泡/粒子特效
 */
class LingshuAuraFaceDisplay : public SpiLcdDisplay {
public:
    enum class Mood : uint8_t {
        Neutral = 0,
        Happy,
        Laughing,
        Funny,
        Sad,
        Crying,
        Angry,
        Loving,
        Kissy,
        Embarrassed,
        Surprised,
        Shocked,
        Thinking,
        Confused,
        Winking,
        Cool,
        Relaxed,
        Delicious,
        Confident,
        Sleepy,
        Silly,
        // 扩展专属互动场景
        Music,
        Medicine,
        Searching,
        Greeting,
        Sos,
        COUNT
    };

    LingshuAuraFaceDisplay(esp_lcd_panel_io_handle_t panel_io, esp_lcd_panel_handle_t panel,
                           int width, int height, int offset_x, int offset_y,
                           bool mirror_x, bool mirror_y, bool swap_xy);
    ~LingshuAuraFaceDisplay() override;

    void SetupUI() override;
    bool SetEmotion(const char* emotion) override;
    void SetTheme(Theme* theme) override;

    // 雷达靠近亮屏时触发一次欢快迎宾星芒睁眼动画（持续约 2.6s）
    void TriggerRadarGreet();
    // 无人驻留偏久时柔和过渡到轻度打瞌睡状态，有人回来瞬间清醒
    void SetIdleSleepy(bool sleepy);

private:
    static constexpr int FACE_W = 280;
    static constexpr int FACE_H = 168;

    enum class MouthStyle : uint8_t {
        Neutral = 0,
        Smile,
        BigLaugh,
        CatOmega,
        Sad,
        OpenO,
        Tongue,
        ThinkLine,
        KissPout,
        AngryWave,
        Yawn,
    };

    enum class EyeShape : uint8_t {
        Open = 0,     // 发光果冻大眼（支持眨眼压扁、好奇缩放、自然斜睑）
        HappyArc,     // 丝滑圆角月牙笑眼 ◠（彻底消除尖刺/山峰感！）
        SleepArc,     // 温柔下垂困倦弧眼 ◡
        HeartIris,    // 双瞳脉动爱心 ♥
        StarEye,      // 璀璨四角星高光眼 ✦
        CyberVisor,   // 酷炫流光霓虹护目镜
    };

    struct EyeParams {
        EyeShape shape_l;
        EyeShape shape_r;
        float top_lid_l;
        float top_lid_r;
        float lid_tilt;      // + angry inward, - sad outer droop
        float scale_l;
        float scale_r;
        float pupil_scale;
        float blush;         // 0..1
        uint8_t mid_r, mid_g, mid_b;
        uint8_t glow_r, glow_g, glow_b;
        MouthStyle mouth;
    };

    static Mood ParseMood(const char* emotion);
    static const EyeParams& GetMoodParams(Mood m);

    static void AnimTimerCb(lv_timer_t* timer);
    void OnAnimTick();
    void UpdateBehaviors(uint32_t now_ms, float dt);
    void RenderFrame(uint32_t now_ms);

    // RGB565 fast pixel / shape primitives operating directly on canvas_buf_
    inline uint16_t Pack565(uint8_t r, uint8_t g, uint8_t b) const;
    inline void SetPixel(int x, int y, uint16_t c);
    void BlendPixel(int x, int y, uint8_t r, uint8_t g, uint8_t b, uint8_t alpha);
    void FillCanvas(uint16_t c);
    void FillCircleAlpha(int cx, int cy, int r, uint8_t cr, uint8_t cg, uint8_t cb, uint8_t alpha);
    void FillEllipseAlpha(int cx, int cy, int rx, int ry, uint8_t cr, uint8_t cg, uint8_t cb, uint8_t alpha);
    void FillRoundRectAlpha(int x0, int y0, int w, int h, int rad, uint8_t cr, uint8_t cg, uint8_t cb, uint8_t alpha);
    void DrawThickLine(int x0, int y0, int x1, int y1, int thickness, uint8_t r, uint8_t g, uint8_t b, uint8_t alpha = 255);
    void DrawVLine(int x, int y0, int y1, uint16_t c);

    // High-level facial features & effects
    void DrawArcEye(int cx, int cy, float scale, bool downward, float arch_height, float phase_sec);
    void DrawLuminousEye(int cx, int cy, int mirror, EyeShape shape, float scale, float top_lid,
                         float tilt, float pupil_scale, float blink_val, Mood active_mood, float phase_sec);
    void DrawMouth(int cx, int cy, MouthStyle style, float open_ratio, float phase_sec);
    void DrawStar4(int cx, int cy, int r, uint8_t cr, uint8_t cg, uint8_t cb, uint8_t alpha);
    void DrawHeart(int cx, int cy, int size, uint8_t cr, uint8_t cg, uint8_t cb, uint8_t alpha);
    void DrawMusicNote(int cx, int cy, int scale, uint8_t cr, uint8_t cg, uint8_t cb, uint8_t alpha);
    void DrawSweatDrop(int cx, int cy, int r, uint8_t alpha);
    void DrawAngerMark(int cx, int cy, int r, uint8_t alpha);
    void DrawQuestionMark(int cx, int cy, int scale, uint8_t cr, uint8_t cg, uint8_t cb, uint8_t alpha);
    void DrawZzz(int x, int y, int sz, uint8_t alpha);
    void DrawExclamation(int cx, int cy, int h, uint8_t cr, uint8_t cg, uint8_t cb, uint8_t alpha);
    void DrawHeadphones(float beat_level, float phase_sec);
    void DrawMusicEqualizer(float beat_level, float phase_sec);
    void DrawListeningWave(float phase_sec);
    void DrawMedicineBadge(int cx, int cy, float phase_sec);
    void DrawEffects(Mood active_mood, float phase_sec, float beat_level, bool is_listening);

    lv_obj_t* face_canvas_ = nullptr;
    uint16_t* canvas_buf_ = nullptr;
    lv_timer_t* anim_timer_ = nullptr;

    std::atomic<uint8_t> requested_mood_{static_cast<uint8_t>(Mood::Neutral)};
    std::atomic<bool> radar_greet_req_{false};
    std::atomic<bool> idle_sleepy_{false};

    Mood current_mood_ = Mood::Neutral;
    uint32_t radar_greet_until_ms_ = 0;
    uint32_t mood_hold_until_ms_ = 0;

    // Smooth interpolated state
    float cur_top_l_ = 0.0f, cur_top_r_ = 0.0f;
    float cur_tilt_ = 0.0f;
    float cur_scale_l_ = 1.0f, cur_scale_r_ = 1.0f;
    float cur_pupil_ = 1.0f;
    float cur_blush_ = 0.2f;
    float cur_mr_ = 46.0f, cur_mg_ = 240.0f, cur_mb_ = 232.0f;
    float cur_gr_ = 0.0f, cur_gg_ = 175.0f, cur_gb_ = 235.0f;

    // Gaze & blink & micro-life physics
    float gx_ = 0.0f, gy_ = 0.0f;
    float tgx_ = 0.0f, tgy_ = 0.0f;
    float blink_ = 0.0f;
    bool blinking_ = false;
    uint32_t blink_start_ms_ = 0;
    uint32_t next_blink_ms_ = 1800;
    uint32_t next_glance_ms_ = 1400;
    uint32_t next_idle_mood_ms_ = 9000;
    Mood idle_micro_mood_ = Mood::Neutral;
    uint32_t idle_micro_until_ms_ = 0;

    // Audio lip-sync & beat smoothing
    float smooth_audio_ = 0.0f;
    float mouth_open_ = 0.0f;
    float beat_env_ = 0.0f;
    uint32_t last_tick_ms_ = 0;
    bool dark_mode_ = true;
};

#endif // _LINGSHU_AURA_FACE_H_
