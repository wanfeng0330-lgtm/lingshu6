#include "lingshu_aura_face.h"

#include "application.h"
#include "display/lvgl_display/lvgl_theme.h"

#include <algorithm>
#include <cmath>
#include <cstring>
#include <esp_heap_caps.h>
#include <esp_log.h>
#include <esp_random.h>

#define TAG "LingshuAuraFace"

namespace {
std::atomic<float> g_lingshu_output_level{0.0f};
std::atomic<uint32_t> g_lingshu_output_tick_ms{0};

inline float ClampF(float v, float lo, float hi) {
    return v < lo ? lo : (v > hi ? hi : v);
}

inline float RandRange(float lo, float hi) {
    return lo + (hi - lo) * (static_cast<float>(esp_random()) / 4294967295.0f);
}

inline uint8_t ClampU8(float v) {
    if (v <= 0.0f) return 0;
    if (v >= 255.0f) return 255;
    return static_cast<uint8_t>(v);
}
} // namespace

void lingshu_report_output_pcm(const int16_t* samples, size_t count) {
    if (!samples || count == 0) {
        return;
    }
    // Stride-8 RMS scan (<2 us per frame) -> normalized 0..1 audio envelope
    uint64_t sum_sq = 0;
    size_t n = 0;
    for (size_t i = 0; i < count; i += 8) {
        int32_t s = samples[i];
        sum_sq += static_cast<uint64_t>(s * s);
        n++;
    }
    float rms = (n > 0) ? sqrtf(static_cast<float>(sum_sq) / static_cast<float>(n)) : 0.0f;
    // Typical speech/music RMS is ~800..9000; map softly into 0..1
    float norm = ClampF((rms - 180.0f) / 6200.0f, 0.0f, 1.0f);
    float prev = g_lingshu_output_level.load(std::memory_order_relaxed);
    float next = (norm > prev) ? (prev * 0.35f + norm * 0.65f) : (prev * 0.72f + norm * 0.28f);
    g_lingshu_output_level.store(next, std::memory_order_relaxed);
    g_lingshu_output_tick_ms.store(lv_tick_get(), std::memory_order_relaxed);
}

float lingshu_get_output_audio_level() {
    uint32_t age = lv_tick_get() - g_lingshu_output_tick_ms.load(std::memory_order_relaxed);
    if (age > 240) {
        return 0.0f;
    }
    return g_lingshu_output_level.load(std::memory_order_relaxed);
}

LingshuAuraFaceDisplay::LingshuAuraFaceDisplay(esp_lcd_panel_io_handle_t panel_io,
                                               esp_lcd_panel_handle_t panel,
                                               int width, int height,
                                               int offset_x, int offset_y,
                                               bool mirror_x, bool mirror_y, bool swap_xy)
    : SpiLcdDisplay(panel_io, panel, width, height, offset_x, offset_y, mirror_x, mirror_y, swap_xy) {
}

LingshuAuraFaceDisplay::~LingshuAuraFaceDisplay() {
    if (anim_timer_ != nullptr) {
        lv_timer_delete(anim_timer_);
        anim_timer_ = nullptr;
    }
    if (canvas_buf_ != nullptr) {
        heap_caps_free(canvas_buf_);
        canvas_buf_ = nullptr;
    }
}

void LingshuAuraFaceDisplay::SetupUI() {
    SpiLcdDisplay::SetupUI();
    DisplayLockGuard lock(this);

    if (current_theme_ != nullptr) {
        dark_mode_ = (current_theme_->name() == "dark");
    }

    size_t buf_bytes = static_cast<size_t>(FACE_W) * static_cast<size_t>(FACE_H) * sizeof(uint16_t);
#if CONFIG_SPIRAM
    canvas_buf_ = static_cast<uint16_t*>(heap_caps_malloc(buf_bytes, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT));
#endif
    if (canvas_buf_ == nullptr) {
        canvas_buf_ = static_cast<uint16_t*>(heap_caps_malloc(buf_bytes, MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));
    }
    if (canvas_buf_ == nullptr) {
        ESP_LOGE(TAG, "Failed to allocate %u B canvas buffer; falling back to default GIF display",
                 static_cast<unsigned>(buf_bytes));
        return;
    }

    // Hide static fallback icon/GIF inside emoji_box_ and host our 30FPS live procedural face canvas
    if (emoji_label_ != nullptr) {
        lv_obj_add_flag(emoji_label_, LV_OBJ_FLAG_HIDDEN);
    }
    if (emoji_image_ != nullptr) {
        lv_obj_add_flag(emoji_image_, LV_OBJ_FLAG_HIDDEN);
    }
    if (emoji_box_ != nullptr) {
        lv_obj_align(emoji_box_, LV_ALIGN_CENTER, 0, -4);
        face_canvas_ = lv_canvas_create(emoji_box_);
        lv_canvas_set_buffer(face_canvas_, canvas_buf_, FACE_W, FACE_H, LV_COLOR_FORMAT_RGB565);
        lv_obj_center(face_canvas_);
    }

    uint32_t now = lv_tick_get();
    last_tick_ms_ = now;
    next_blink_ms_ = now + 1600;
    next_glance_ms_ = now + 1800;
    next_idle_mood_ms_ = now + 9000;

    RenderFrame(now);
    anim_timer_ = lv_timer_create(AnimTimerCb, 33, this); // ~30 FPS inside LVGL task
    ESP_LOGI(TAG, "Lingshu Aura Living Face 30FPS engine ready (%dx%d RGB565, %u KB)",
             FACE_W, FACE_H, static_cast<unsigned>(buf_bytes / 1024));
}

void LingshuAuraFaceDisplay::SetTheme(Theme* theme) {
    SpiLcdDisplay::SetTheme(theme);
    if (theme != nullptr) {
        dark_mode_ = (theme->name() == "dark");
    }
}

void LingshuAuraFaceDisplay::TriggerRadarGreet() {
    radar_greet_req_.store(true, std::memory_order_relaxed);
    idle_sleepy_.store(false, std::memory_order_relaxed);
}

void LingshuAuraFaceDisplay::SetIdleSleepy(bool sleepy) {
    idle_sleepy_.store(sleepy, std::memory_order_relaxed);
}

LingshuAuraFaceDisplay::Mood LingshuAuraFaceDisplay::ParseMood(const char* emotion) {
    if (!emotion || !emotion[0]) return Mood::Neutral;
    if (strcmp(emotion, "neutral") == 0 || strcmp(emotion, "robot_2") == 0) return Mood::Neutral;
    if (strcmp(emotion, "happy") == 0) return Mood::Happy;
    if (strcmp(emotion, "laughing") == 0) return Mood::Laughing;
    if (strcmp(emotion, "funny") == 0) return Mood::Funny;
    if (strcmp(emotion, "sad") == 0) return Mood::Sad;
    if (strcmp(emotion, "crying") == 0) return Mood::Crying;
    if (strcmp(emotion, "angry") == 0) return Mood::Angry;
    if (strcmp(emotion, "loving") == 0) return Mood::Loving;
    if (strcmp(emotion, "kissy") == 0) return Mood::Kissy;
    if (strcmp(emotion, "embarrassed") == 0) return Mood::Embarrassed;
    if (strcmp(emotion, "surprised") == 0) return Mood::Surprised;
    if (strcmp(emotion, "shocked") == 0) return Mood::Shocked;
    if (strcmp(emotion, "thinking") == 0) return Mood::Thinking;
    if (strcmp(emotion, "confused") == 0) return Mood::Confused;
    if (strcmp(emotion, "winking") == 0) return Mood::Winking;
    if (strcmp(emotion, "cool") == 0) return Mood::Cool;
    if (strcmp(emotion, "relaxed") == 0) return Mood::Relaxed;
    if (strcmp(emotion, "delicious") == 0) return Mood::Delicious;
    if (strcmp(emotion, "confident") == 0) return Mood::Confident;
    if (strcmp(emotion, "sleepy") == 0) return Mood::Sleepy;
    if (strcmp(emotion, "silly") == 0) return Mood::Silly;
    if (strcmp(emotion, "music") == 0) return Mood::Music;
    if (strcmp(emotion, "medicine") == 0) return Mood::Medicine;
    if (strcmp(emotion, "searching") == 0) return Mood::Searching;
    if (strcmp(emotion, "greeting") == 0) return Mood::Greeting;
    if (strcmp(emotion, "sos") == 0) return Mood::Sos;
    return Mood::Neutral;
}

bool LingshuAuraFaceDisplay::SetEmotion(const char* emotion) {
    if (face_canvas_ == nullptr) {
        return SpiLcdDisplay::SetEmotion(emotion);
    }
    Mood m = ParseMood(emotion);
    requested_mood_.store(static_cast<uint8_t>(m), std::memory_order_relaxed);
    return true;
}

const LingshuAuraFaceDisplay::EyeParams& LingshuAuraFaceDisplay::GetMoodParams(Mood m) {
    using ES = EyeShape;
    using MS = MouthStyle;
    static const EyeParams kTable[static_cast<size_t>(Mood::COUNT)] = {
        // shapeL,        shapeR,        topL,  topR,  tilt,  scL,   scR,   pup,   blush, midRGB,          glowRGB,         mouth
        {ES::Open,       ES::Open,       0.00f, 0.00f,  0.00f, 1.00f, 1.00f, 1.00f, 0.22f,  46,242,232,   0,175,235, MS::Neutral},    // Neutral
        {ES::HappyArc,   ES::HappyArc,   0.00f, 0.00f,  0.00f, 1.04f, 1.04f, 1.00f, 0.65f,  72,248,220,  18,195,185, MS::Smile},      // Happy
        {ES::HappyArc,   ES::HappyArc,   0.00f, 0.00f,  0.00f, 1.12f, 1.12f, 1.00f, 0.78f, 105,250,210,  28,205,175, MS::BigLaugh},   // Laughing
        {ES::Open,       ES::HappyArc,   0.00f, 0.00f,  0.00f, 1.08f, 0.96f, 0.92f, 0.58f, 255,196, 74, 245,118, 30, MS::Tongue},     // Funny
        {ES::Open,       ES::Open,       0.20f, 0.20f, -0.56f, 0.94f, 0.94f, 1.06f, 0.14f,  76,188,255,  25,115,245, MS::Sad},        // Sad
        {ES::Open,       ES::Open,       0.24f, 0.24f, -0.62f, 0.94f, 0.94f, 1.08f, 0.24f,  90,198,255,  30,125,245, MS::Sad},        // Crying
        {ES::Open,       ES::Open,       0.22f, 0.22f,  0.65f, 1.02f, 1.02f, 0.82f, 0.25f, 255, 96, 64, 235, 36, 28, MS::AngryWave},  // Angry
        {ES::HeartIris,  ES::HeartIris,  0.00f, 0.00f,  0.00f, 1.06f, 1.06f, 1.00f, 0.86f, 255, 96,170, 235, 38,125, MS::CatOmega},   // Loving
        {ES::Open,       ES::HappyArc,   0.00f, 0.00f,  0.00f, 1.04f, 1.02f, 1.00f, 0.90f, 255,112,182, 235, 48,138, MS::KissPout},   // Kissy
        {ES::HappyArc,   ES::HappyArc,   0.00f, 0.00f,  0.00f, 0.92f, 0.92f, 1.00f, 0.98f, 255,136,188, 225, 70,145, MS::CatOmega},   // Embarrassed
        {ES::StarEye,    ES::StarEye,    0.00f, 0.00f,  0.00f, 1.14f, 1.14f, 0.72f, 0.30f,  90,248,255,  25,185,250, MS::OpenO},      // Surprised
        {ES::Open,       ES::Open,       0.00f, 0.00f,  0.00f, 1.16f, 1.16f, 0.56f, 0.10f, 170,240,255,  60,165,255, MS::OpenO},      // Shocked
        {ES::Open,       ES::Open,       0.06f, 0.24f,  0.10f, 1.04f, 0.92f, 0.95f, 0.12f,  66,225,255,  20,145,235, MS::ThinkLine},  // Thinking
        {ES::Open,       ES::Open,       0.00f, 0.22f, -0.15f, 1.10f, 0.84f, 0.88f, 0.16f, 115,215,255,  55,130,240, MS::ThinkLine},  // Confused
        {ES::Open,       ES::HappyArc,   0.00f, 0.00f,  0.00f, 1.05f, 1.02f, 1.00f, 0.65f,  58,246,230,  15,190,225, MS::CatOmega},   // Winking
        {ES::CyberVisor, ES::CyberVisor, 0.26f, 0.26f,  0.10f, 1.06f, 1.06f, 0.85f, 0.14f, 105,220,255, 118, 72,255, MS::Smile},      // Cool
        {ES::HappyArc,   ES::HappyArc,   0.00f, 0.00f,  0.00f, 0.96f, 0.96f, 1.00f, 0.42f,  92,248,205,  22,195,165, MS::Smile},      // Relaxed
        {ES::StarEye,    ES::StarEye,    0.00f, 0.00f,  0.00f, 1.06f, 1.06f, 0.96f, 0.72f, 255,196, 74, 245,118, 30, MS::Tongue},     // Delicious
        {ES::StarEye,    ES::StarEye,    0.08f, 0.08f,  0.14f, 1.05f, 1.05f, 0.92f, 0.38f, 255,212, 85, 240,145, 28, MS::Smile},      // Confident
        {ES::SleepArc,   ES::SleepArc,   0.00f, 0.00f,  0.00f, 0.98f, 0.98f, 1.00f, 0.28f, 164,150,255,  98, 85,225, MS::Yawn},       // Sleepy
        {ES::Open,       ES::Open,       0.00f, 0.00f,  0.00f, 1.12f, 0.86f, 0.86f, 0.62f, 255,180, 90, 245,105, 60, MS::Tongue},     // Silly
        // Extended Interactive Scenes
        {ES::HappyArc,   ES::HappyArc,   0.00f, 0.00f,  0.00f, 1.00f, 1.00f, 1.00f, 0.56f,  86,238,255, 132, 76,255, MS::Smile},      // Music
        {ES::Open,       ES::Open,       0.00f, 0.00f, -0.06f, 1.04f, 1.04f, 1.02f, 0.54f,  92,248,205,  22,195,165, MS::Smile},      // Medicine
        {ES::Open,       ES::Open,       0.04f, 0.04f,  0.00f, 1.04f, 1.04f, 0.90f, 0.14f,  60,232,255,  16,155,245, MS::ThinkLine},  // Searching
        {ES::StarEye,    ES::StarEye,    0.00f, 0.00f,  0.00f, 1.12f, 1.12f, 0.95f, 0.72f,  72,252,235,  25,208,218, MS::BigLaugh},   // Greeting
        {ES::Open,       ES::Open,       0.04f, 0.04f,  0.42f, 1.12f, 1.12f, 0.62f, 0.06f, 255, 72, 58, 245, 22, 22, MS::OpenO},      // Sos
    };
    size_t idx = static_cast<size_t>(m);
    if (idx >= static_cast<size_t>(Mood::COUNT)) idx = 0;
    return kTable[idx];
}

void LingshuAuraFaceDisplay::AnimTimerCb(lv_timer_t* timer) {
    auto* self = static_cast<LingshuAuraFaceDisplay*>(lv_timer_get_user_data(timer));
    if (self != nullptr) {
        self->OnAnimTick();
    }
}

void LingshuAuraFaceDisplay::OnAnimTick() {
    if (face_canvas_ == nullptr || canvas_buf_ == nullptr) {
        return;
    }
    // If preview image is actively shown on top, skip rendering to save CPU
    if (preview_image_ != nullptr && !lv_obj_has_flag(preview_image_, LV_OBJ_FLAG_HIDDEN)) {
        return;
    }

    uint32_t now = lv_tick_get();
    float dt = (last_tick_ms_ > 0) ? ClampF((now - last_tick_ms_) / 1000.0f, 0.005f, 0.12f) : 0.033f;
    last_tick_ms_ = now;

    UpdateBehaviors(now, dt);
    RenderFrame(now);
    lv_obj_invalidate(face_canvas_);
}

void LingshuAuraFaceDisplay::UpdateBehaviors(uint32_t now_ms, float dt) {
    auto dev_state = Application::GetInstance().GetDeviceState();
    bool is_speaking = (dev_state == kDeviceStateSpeaking);
    bool is_listening = (dev_state == kDeviceStateListening);
    bool is_idle = (dev_state == kDeviceStateIdle);

    // 1. Handle radar wake-up greeting override
    if (radar_greet_req_.exchange(false, std::memory_order_relaxed)) {
        radar_greet_until_ms_ = now_ms + 2600;
        tgx_ = 0.0f;
        tgy_ = -0.1f;
        blinking_ = false;
        blink_ = 0.0f;
    }

    // 2. Determine effective mood
    Mood req = static_cast<Mood>(requested_mood_.load(std::memory_order_relaxed));
    Mood effective = req;

    if (radar_greet_until_ms_ > 0 && now_ms < radar_greet_until_ms_ && is_idle && req == Mood::Neutral) {
        effective = Mood::Greeting;
    } else if (is_idle && req == Mood::Neutral && idle_sleepy_.load(std::memory_order_relaxed)) {
        effective = Mood::Sleepy;
    } else if (is_idle && req == Mood::Neutral) {
        // Subtle living micro-moods during quiet standby (occasional relaxed/happy/winking glimpse)
        if (idle_micro_until_ms_ > 0 && now_ms >= idle_micro_until_ms_) {
            idle_micro_mood_ = Mood::Neutral;
            idle_micro_until_ms_ = 0;
        }
        if (now_ms >= next_idle_mood_ms_) {
            static const Mood kIdlePool[] = {Mood::Happy, Mood::Relaxed, Mood::Winking, Mood::Thinking};
            idle_micro_mood_ = kIdlePool[esp_random() % 4];
            idle_micro_until_ms_ = now_ms + static_cast<uint32_t>(RandRange(2200, 3600));
            next_idle_mood_ms_ = now_ms + static_cast<uint32_t>(RandRange(9500, 17000));
        }
        effective = idle_micro_mood_;
    } else {
        idle_micro_mood_ = Mood::Neutral;
        idle_micro_until_ms_ = 0;
    }

    current_mood_ = effective;
    const EyeParams& tgt = GetMoodParams(effective);

    // 3. Smooth exponential morphing (inspired by ElroyChenWI/esp32-robot-eyes)
    float a_shape = 1.0f - expf(-dt / 0.11f);
    float a_color = 1.0f - expf(-dt / 0.18f);
    float a_gaze  = 1.0f - expf(-dt / 0.055f);

    float listen_boost = is_listening ? 1.06f : 1.0f;
    cur_top_l_   += (tgt.top_lid_l - cur_top_l_) * a_shape;
    cur_top_r_   += (tgt.top_lid_r - cur_top_r_) * a_shape;
    cur_tilt_    += (tgt.lid_tilt - cur_tilt_) * a_shape;
    cur_scale_l_ += (tgt.scale_l * listen_boost - cur_scale_l_) * a_shape;
    cur_scale_r_ += (tgt.scale_r * listen_boost - cur_scale_r_) * a_shape;
    cur_pupil_   += (tgt.pupil_scale - cur_pupil_) * a_shape;
    cur_blush_   += (tgt.blush - cur_blush_) * a_color;

    cur_mr_ += (static_cast<float>(tgt.mid_r) - cur_mr_) * a_color;
    cur_mg_ += (static_cast<float>(tgt.mid_g) - cur_mg_) * a_color;
    cur_mb_ += (static_cast<float>(tgt.mid_b) - cur_mb_) * a_color;
    cur_gr_ += (static_cast<float>(tgt.glow_r) - cur_gr_) * a_color;
    cur_gg_ += (static_cast<float>(tgt.glow_g) - cur_gg_) * a_color;
    cur_gb_ += (static_cast<float>(tgt.glow_b) - cur_gb_) * a_color;

    // 4. Scene-aware gaze targets (saccades + curiosity)
    float t_sec = now_ms / 1000.0f;
    if (effective == Mood::Searching) {
        tgx_ = sinf(t_sec * 3.1f) * 0.85f;
        tgy_ = -0.18f + cosf(t_sec * 2.2f) * 0.16f;
    } else if (effective == Mood::Thinking) {
        tgx_ = (sinf(t_sec * 0.9f) >= 0.0f) ? 0.55f : -0.45f;
        tgy_ = -0.42f;
    } else if (effective == Mood::Music) {
        tgx_ = sinf(t_sec * 2.4f) * 0.42f;
        tgy_ = -0.05f + sinf(t_sec * 4.8f) * 0.12f;
    } else if (effective == Mood::Silly) {
        tgx_ = sinf(t_sec * 3.4f) * 0.55f;
        tgy_ = cosf(t_sec * 2.6f) * 0.35f;
    } else if (is_listening) {
        tgx_ = sinf(t_sec * 0.8f) * 0.15f;
        tgy_ = -0.08f;
    } else if (effective == Mood::Sleepy) {
        tgx_ = 0.0f;
        tgy_ = 0.32f;
    } else if (now_ms >= next_glance_ms_) {
        if (RandRange(0.0f, 1.0f) < 0.38f) {
            tgx_ = 0.0f;
            tgy_ = 0.0f;
        } else {
            tgx_ = RandRange(-0.85f, 0.85f);
            tgy_ = RandRange(-0.55f, 0.45f);
        }
        next_glance_ms_ = now_ms + static_cast<uint32_t>(RandRange(1400, 4200));
    }

    gx_ += (tgx_ - gx_) * a_gaze;
    gy_ += (tgy_ - gy_) * a_gaze;

    // 5. Natural auto-blink (with 18% cute double-blink)
    bool allow_blink = (effective != Mood::Sleepy && effective != Mood::Laughing && effective != Mood::Winking);
    if (allow_blink && !blinking_ && now_ms >= next_blink_ms_) {
        blinking_ = true;
        blink_start_ms_ = now_ms;
        bool double_blink = (RandRange(0.0f, 1.0f) < 0.18f);
        next_blink_ms_ = now_ms + (double_blink ? 240U : static_cast<uint32_t>(RandRange(2400, 5600)));
    }
    if (blinking_) {
        uint32_t bt = now_ms - blink_start_ms_;
        if (bt < 68) {
            blink_ = bt / 68.0f;
        } else if (bt < 92) {
            blink_ = 1.0f;
        } else if (bt < 192) {
            blink_ = 1.0f - (bt - 92) / 100.0f;
        } else {
            blink_ = 0.0f;
            blinking_ = false;
        }
    } else {
        blink_ = 0.0f;
    }

    // 6. Real-time audio lip-sync & music-beat envelope (from ES8311 DAC output PCM)
    float raw_lvl = lingshu_get_output_audio_level();
    // Fallback lively cadence if state is Speaking while output level is temporarily quiet
    float target_mouth = 0.0f;
    if (is_speaking && effective != Mood::Music) {
        if (raw_lvl > 0.02f) {
            target_mouth = ClampF(raw_lvl * 1.35f, 0.08f, 1.0f);
        } else {
            // Soft micro-syllable fallback if silent gap between words
            target_mouth = 0.04f;
        }
    }
    float a_mouth = (target_mouth > mouth_open_) ? (1.0f - expf(-dt / 0.035f)) : (1.0f - expf(-dt / 0.075f));
    mouth_open_ += (target_mouth - mouth_open_) * a_mouth;

    float target_beat = (effective == Mood::Music) ? std::max(raw_lvl, 0.22f + 0.18f * fabsf(sinf(t_sec * 4.5f))) : raw_lvl;
    float a_beat = (target_beat > beat_env_) ? 0.55f : 0.18f;
    beat_env_ += (target_beat - beat_env_) * a_beat;
    smooth_audio_ = raw_lvl;
}

// ============================================================================
// Fast RGB565 Software Primitives
// ============================================================================
inline uint16_t LingshuAuraFaceDisplay::Pack565(uint8_t r, uint8_t g, uint8_t b) const {
    return static_cast<uint16_t>(((r & 0xF8) << 8) | ((g & 0xFC) << 3) | (b >> 3));
}

inline void LingshuAuraFaceDisplay::SetPixel(int x, int y, uint16_t c) {
    if (static_cast<unsigned>(x) < static_cast<unsigned>(FACE_W) &&
        static_cast<unsigned>(y) < static_cast<unsigned>(FACE_H)) {
        canvas_buf_[y * FACE_W + x] = c;
    }
}

void LingshuAuraFaceDisplay::BlendPixel(int x, int y, uint8_t r, uint8_t g, uint8_t b, uint8_t alpha) {
    if (alpha == 0 ||
        static_cast<unsigned>(x) >= static_cast<unsigned>(FACE_W) ||
        static_cast<unsigned>(y) >= static_cast<unsigned>(FACE_H)) {
        return;
    }
    uint16_t& dst = canvas_buf_[y * FACE_W + x];
    if (alpha >= 252) {
        dst = Pack565(r, g, b);
        return;
    }
    uint8_t dr = static_cast<uint8_t>((dst >> 8) & 0xF8);
    uint8_t dg = static_cast<uint8_t>((dst >> 3) & 0xFC);
    uint8_t db = static_cast<uint8_t>((dst << 3) & 0xF8);
    uint16_t inv = 255 - alpha;
    uint8_t nr = static_cast<uint8_t>((r * alpha + dr * inv) >> 8);
    uint8_t ng = static_cast<uint8_t>((g * alpha + dg * inv) >> 8);
    uint8_t nb = static_cast<uint8_t>((b * alpha + db * inv) >> 8);
    dst = Pack565(nr, ng, nb);
}

void LingshuAuraFaceDisplay::FillCanvas(uint16_t c) {
    size_t n = static_cast<size_t>(FACE_W) * static_cast<size_t>(FACE_H);
    if (c == 0) {
        memset(canvas_buf_, 0, n * sizeof(uint16_t));
        return;
    }
    for (size_t i = 0; i < n; ++i) {
        canvas_buf_[i] = c;
    }
}

void LingshuAuraFaceDisplay::DrawVLine(int x, int y0, int y1, uint16_t c) {
    if (static_cast<unsigned>(x) >= static_cast<unsigned>(FACE_W)) return;
    if (y0 > y1) std::swap(y0, y1);
    if (y1 < 0 || y0 >= FACE_H) return;
    if (y0 < 0) y0 = 0;
    if (y1 >= FACE_H) y1 = FACE_H - 1;
    uint16_t* p = canvas_buf_ + y0 * FACE_W + x;
    for (int y = y0; y <= y1; ++y) {
        *p = c;
        p += FACE_W;
    }
}

void LingshuAuraFaceDisplay::FillCircleAlpha(int cx, int cy, int r, uint8_t cr, uint8_t cg, uint8_t cb, uint8_t alpha) {
    if (r <= 0 || alpha == 0) return;
    int r2 = r * r;
    int y0 = std::max(0, cy - r);
    int y1 = std::min(FACE_H - 1, cy + r);
    for (int y = y0; y <= y1; ++y) {
        int dy = y - cy;
        int dx = static_cast<int>(sqrtf(static_cast<float>(r2 - dy * dy)));
        int x0 = std::max(0, cx - dx);
        int x1 = std::min(FACE_W - 1, cx + dx);
        if (alpha >= 252) {
            uint16_t c = Pack565(cr, cg, cb);
            uint16_t* row = canvas_buf_ + y * FACE_W;
            for (int x = x0; x <= x1; ++x) row[x] = c;
        } else {
            for (int x = x0; x <= x1; ++x) BlendPixel(x, y, cr, cg, cb, alpha);
        }
    }
}

void LingshuAuraFaceDisplay::FillEllipseAlpha(int cx, int cy, int rx, int ry, uint8_t cr, uint8_t cg, uint8_t cb, uint8_t alpha) {
    if (rx <= 0 || ry <= 0 || alpha == 0) return;
    float inv_rx2 = 1.0f / static_cast<float>(rx * rx);
    float inv_ry2 = 1.0f / static_cast<float>(ry * ry);
    int y0 = std::max(0, cy - ry);
    int y1 = std::min(FACE_H - 1, cy + ry);
    for (int y = y0; y <= y1; ++y) {
        float dy = static_cast<float>(y - cy);
        float rem = 1.0f - dy * dy * inv_ry2;
        if (rem < 0.0f) continue;
        int dx = static_cast<int>(sqrtf(rem / inv_rx2));
        int x0 = std::max(0, cx - dx);
        int x1 = std::min(FACE_W - 1, cx + dx);
        if (alpha >= 252) {
            uint16_t c = Pack565(cr, cg, cb);
            uint16_t* row = canvas_buf_ + y * FACE_W;
            for (int x = x0; x <= x1; ++x) row[x] = c;
        } else {
            for (int x = x0; x <= x1; ++x) BlendPixel(x, y, cr, cg, cb, alpha);
        }
    }
}

void LingshuAuraFaceDisplay::FillRoundRectAlpha(int x0, int y0, int w, int h, int rad,
                                                uint8_t cr, uint8_t cg, uint8_t cb, uint8_t alpha) {
    if (w <= 0 || h <= 0 || alpha == 0) return;
    rad = std::min(rad, std::min(w / 2, h / 2));
    int x1 = x0 + w - 1;
    int y1 = y0 + h - 1;
    int sy0 = std::max(0, y0);
    int sy1 = std::min(FACE_H - 1, y1);
    uint16_t solid = Pack565(cr, cg, cb);
    for (int y = sy0; y <= sy1; ++y) {
        int inset = 0;
        if (y < y0 + rad) {
            int dy = (y0 + rad) - y;
            inset = rad - static_cast<int>(sqrtf(static_cast<float>(rad * rad - dy * dy)));
        } else if (y > y1 - rad) {
            int dy = y - (y1 - rad);
            inset = rad - static_cast<int>(sqrtf(static_cast<float>(rad * rad - dy * dy)));
        }
        int lx = std::max(0, x0 + inset);
        int rx = std::min(FACE_W - 1, x1 - inset);
        if (alpha >= 252) {
            uint16_t* row = canvas_buf_ + y * FACE_W;
            for (int x = lx; x <= rx; ++x) row[x] = solid;
        } else {
            for (int x = lx; x <= rx; ++x) BlendPixel(x, y, cr, cg, cb, alpha);
        }
    }
}

void LingshuAuraFaceDisplay::DrawThickLine(int x0, int y0, int x1, int y1, int thickness,
                                           uint8_t r, uint8_t g, uint8_t b, uint8_t alpha) {
    int dx = x1 - x0;
    int dy = y1 - y0;
    int steps = std::max(abs(dx), abs(dy));
    int rad = std::max(1, thickness / 2);
    if (steps == 0) {
        FillCircleAlpha(x0, y0, rad, r, g, b, alpha);
        return;
    }
    for (int i = 0; i <= steps; ++i) {
        int px = x0 + (dx * i) / steps;
        int py = y0 + (dy * i) / steps;
        FillCircleAlpha(px, py, rad, r, g, b, alpha);
    }
}

// ============================================================================
// High-level Face Features & Effects
// ============================================================================
void LingshuAuraFaceDisplay::DrawStar4(int cx, int cy, int r, uint8_t cr, uint8_t cg, uint8_t cb, uint8_t alpha) {
    if (r <= 1) return;
    for (int dy = -r; dy <= r; ++dy) {
        int ady = abs(dy);
        int span = (r - ady) * (r - ady) / std::max(1, r);
        if (ady == 0) span = r;
        for (int dx = -span; dx <= span; ++dx) {
            BlendPixel(cx + dx, cy + dy, cr, cg, cb, alpha);
        }
    }
    for (int dx = -r; dx <= r; ++dx) {
        int adx = abs(dx);
        int span = (r - adx) * (r - adx) / std::max(1, r);
        for (int dy = -span; dy <= span; ++dy) {
            BlendPixel(cx + dx, cy + dy, cr, cg, cb, alpha);
        }
    }
}

void LingshuAuraFaceDisplay::DrawHeart(int cx, int cy, int size, uint8_t cr, uint8_t cg, uint8_t cb, uint8_t alpha) {
    if (size <= 2) return;
    int r = std::max(2, size / 2);
    FillCircleAlpha(cx - r / 2, cy - r / 4, r / 2 + 1, cr, cg, cb, alpha);
    FillCircleAlpha(cx + r / 2, cy - r / 4, r / 2 + 1, cr, cg, cb, alpha);
    int top_y = cy - r / 6;
    int bot_y = cy + size * 7 / 10;
    int h = std::max(1, bot_y - top_y);
    for (int y = top_y; y <= bot_y; ++y) {
        float t = 1.0f - static_cast<float>(y - top_y) / static_cast<float>(h);
        int half_w = static_cast<int>(t * (r + 1));
        for (int x = cx - half_w; x <= cx + half_w; ++x) {
            BlendPixel(x, y, cr, cg, cb, alpha);
        }
    }
}

void LingshuAuraFaceDisplay::DrawMusicNote(int cx, int cy, int scale, uint8_t cr, uint8_t cg, uint8_t cb, uint8_t alpha) {
    int r = std::max(3, scale);
    FillEllipseAlpha(cx, cy, r + 1, r - 1, cr, cg, cb, alpha);
    DrawThickLine(cx + r - 1, cy - 1, cx + r - 1, cy - r * 3 - 2, 2, cr, cg, cb, alpha);
    DrawThickLine(cx + r - 1, cy - r * 3 - 2, cx + r * 2 + 2, cy - r * 2 - 2, 2, cr, cg, cb, alpha);
}

void LingshuAuraFaceDisplay::DrawSweatDrop(int cx, int cy, int r, uint8_t alpha) {
    FillCircleAlpha(cx, cy, r, 110, 215, 255, alpha);
    int tip_y = cy - r * 2 - 2;
    int h = std::max(1, cy - tip_y);
    for (int y = tip_y; y <= cy; ++y) {
        float t = static_cast<float>(y - tip_y) / static_cast<float>(h);
        int hw = static_cast<int>(t * r);
        for (int x = cx - hw; x <= cx + hw; ++x) {
            BlendPixel(x, y, 110, 215, 255, alpha);
        }
    }
    FillCircleAlpha(cx - r / 3, cy - r / 4, std::max(1, r / 3), 230, 250, 255, alpha);
}

void LingshuAuraFaceDisplay::DrawAngerMark(int cx, int cy, int r, uint8_t alpha) {
    // Classic manga vein cross-brackets
    int g = std::max(2, r / 3);
    DrawThickLine(cx - r, cy - g, cx - g, cy - g, 2, 255, 85, 65, alpha);
    DrawThickLine(cx - g, cy - g, cx - g, cy - r, 2, 255, 85, 65, alpha);

    DrawThickLine(cx + r, cy - g, cx + g, cy - g, 2, 255, 85, 65, alpha);
    DrawThickLine(cx + g, cy - g, cx + g, cy - r, 2, 255, 85, 65, alpha);

    DrawThickLine(cx - r, cy + g, cx - g, cy + g, 2, 255, 85, 65, alpha);
    DrawThickLine(cx - g, cy + g, cx - g, cy + r, 2, 255, 85, 65, alpha);

    DrawThickLine(cx + r, cy + g, cx + g, cy + g, 2, 255, 85, 65, alpha);
    DrawThickLine(cx + g, cy + g, cx + g, cy + r, 2, 255, 85, 65, alpha);
}

void LingshuAuraFaceDisplay::DrawQuestionMark(int cx, int cy, int scale, uint8_t cr, uint8_t cg, uint8_t cb, uint8_t alpha) {
    int s = std::max(5, scale);
    DrawThickLine(cx - s / 2, cy - s, cx + s / 3, cy - s - 2, 2, cr, cg, cb, alpha);
    DrawThickLine(cx + s / 3, cy - s - 2, cx + s / 2, cy - s / 2, 2, cr, cg, cb, alpha);
    DrawThickLine(cx + s / 2, cy - s / 2, cx, cy, 2, cr, cg, cb, alpha);
    DrawThickLine(cx, cy, cx, cy + s / 3, 2, cr, cg, cb, alpha);
    FillCircleAlpha(cx, cy + s * 3 / 4, 2, cr, cg, cb, alpha);
}

void LingshuAuraFaceDisplay::DrawZzz(int x, int y, int sz, uint8_t alpha) {
    DrawThickLine(x, y, x + sz, y, 2, 185, 175, 255, alpha);
    DrawThickLine(x + sz, y, x, y + sz, 2, 185, 175, 255, alpha);
    DrawThickLine(x, y + sz, x + sz, y + sz, 2, 185, 175, 255, alpha);
}

void LingshuAuraFaceDisplay::DrawExclamation(int cx, int cy, int h, uint8_t cr, uint8_t cg, uint8_t cb, uint8_t alpha) {
    DrawThickLine(cx, cy - h, cx, cy - 3, 4, cr, cg, cb, alpha);
    FillCircleAlpha(cx, cy + 4, 3, cr, cg, cb, alpha);
}

void LingshuAuraFaceDisplay::DrawHeadphones(float beat_level, float phase_sec) {
    int bounce = static_cast<int>(sinf(phase_sec * 6.0f) * (2.0f + beat_level * 4.0f));
    // Neon glowing smooth continuous headband arc across top of face
    int cx = FACE_W / 2;
    int cy = 62 + bounce;
    int rx = 124;
    int ry = 55;
    for (int deg = 194; deg <= 346; deg += 1) {
        float rad = deg * 3.1415926f / 180.0f;
        int px = cx + static_cast<int>(cosf(rad) * rx);
        int py = cy + static_cast<int>(sinf(rad) * ry);
        FillCircleAlpha(px, py, 5, 118, 72, 255, 42);
        FillCircleAlpha(px, py, 3, 96, 238, 255, 245);
    }
    // Left & right glowing ear-cups
    int cup_y = 54 + bounce;
    int cup_h = 46 + static_cast<int>(beat_level * 6.0f);
    FillRoundRectAlpha(6, cup_y - 2, 20, cup_h + 4, 9, 132, 76, 255, 95);
    FillRoundRectAlpha(9, cup_y, 14, cup_h, 7, 86, 238, 255, 240);
    FillRoundRectAlpha(13, cup_y + 8, 6, cup_h - 16, 3, 225, 255, 255, 220);

    FillRoundRectAlpha(FACE_W - 26, cup_y - 2, 20, cup_h + 4, 9, 132, 76, 255, 95);
    FillRoundRectAlpha(FACE_W - 23, cup_y, 14, cup_h, 7, 86, 238, 255, 240);
    FillRoundRectAlpha(FACE_W - 19, cup_y + 8, 6, cup_h - 16, 3, 225, 255, 255, 220);
}

void LingshuAuraFaceDisplay::DrawMusicEqualizer(float beat_level, float phase_sec) {
    // 7-bar real-time audio spectrum dancing beneath chin
    constexpr int kBars = 7;
    int bar_w = 10;
    int gap = 6;
    int total_w = kBars * bar_w + (kBars - 1) * gap;
    int start_x = (FACE_W - total_w) / 2;
    int base_y = FACE_H - 10;
    for (int i = 0; i < kBars; ++i) {
        float wv = 0.45f + 0.55f * fabsf(sinf(phase_sec * (5.2f + i * 0.85f) + i * 0.9f));
        float center_boost = 1.0f - fabsf(i - 3.0f) * 0.14f;
        int bh = 6 + static_cast<int>((10.0f + beat_env_ * 26.0f) * wv * center_boost);
        int x = start_x + i * (bar_w + gap);
        uint8_t r = static_cast<uint8_t>(65 + i * 24);
        uint8_t g = static_cast<uint8_t>(240 - i * 16);
        uint8_t b = 255;
        FillRoundRectAlpha(x - 1, base_y - bh - 1, bar_w + 2, bh + 2, 4, r, g, b, 85);
        FillRoundRectAlpha(x, base_y - bh, bar_w, bh, 3, r, g, b, 240);
    }
}

void LingshuAuraFaceDisplay::DrawListeningWave(float phase_sec) {
    // 5 soft breathing neon-cyan dots showing active attentive listening
    constexpr int kDots = 5;
    int gap = 14;
    int start_x = FACE_W / 2 - (kDots - 1) * gap / 2;
    int y = FACE_H - 14;
    for (int i = 0; i < kDots; ++i) {
        float p = 0.5f + 0.5f * sinf(phase_sec * 5.2f - i * 0.72f);
        int r = 2 + static_cast<int>(p * 3.0f);
        uint8_t a = static_cast<uint8_t>(110 + p * 140);
        FillCircleAlpha(start_x + i * gap, y, r + 2, 0, 185, 245, a / 3);
        FillCircleAlpha(start_x + i * gap, y, r, 110, 252, 248, a);
    }
}

void LingshuAuraFaceDisplay::DrawMedicineBadge(int cx, int cy, float phase_sec) {
    float pulse = 0.5f + 0.5f * sinf(phase_sec * 4.2f);
    int r = 13 + static_cast<int>(pulse * 2.5f);
    FillCircleAlpha(cx, cy, r + 4, 40, 235, 175, 65);
    FillCircleAlpha(cx, cy, r, 32, 205, 155, 225);
    // Bright white medical cross
    FillRoundRectAlpha(cx - 2, cy - 7, 5, 15, 2, 245, 255, 250, 250);
    FillRoundRectAlpha(cx - 7, cy - 2, 15, 5, 2, 245, 255, 250, 250);
}

void LingshuAuraFaceDisplay::DrawArcEye(int cx, int cy, float scale, bool downward, float arch_height, float phase_sec) {
    // 丝滑圆角月牙弧眼（◠ 笑眼 / ◡ 困倦眼）：彻底取代底部倒抛物线挖空，零尖刺零山峰感！
    uint8_t mr = ClampU8(cur_mr_), mg = ClampU8(cur_mg_), mb = ClampU8(cur_mb_);
    uint8_t gr = ClampU8(cur_gr_), gg = ClampU8(cur_gg_), gb = ClampU8(cur_gb_);
    uint8_t core_r = ClampU8(mr * 0.45f + 140.0f);
    uint8_t core_g = ClampU8(mg * 0.45f + 140.0f);
    uint8_t core_b = ClampU8(mb * 0.45f + 140.0f);

    float rx = 29.0f * scale;
    float ry = arch_height * scale;
    int r_mid = std::max(5, static_cast<int>(6.8f * scale));
    int r_core = std::max(2, static_cast<int>(2.8f * scale));
    int ex = cx + static_cast<int>(gx_ * 9.0f);
    int ey = cy + static_cast<int>(gy_ * 5.0f);

    constexpr int kSteps = 32;
    if (dark_mode_) {
        for (int i = 0; i <= kSteps; ++i) {
            float u = -1.0f + 2.0f * (static_cast<float>(i) / kSteps);
            float ang = u * 1.36f;
            int px = ex + static_cast<int>(sinf(ang) * rx);
            int py = ey + (downward
                ? static_cast<int>((cosf(ang) - 0.48f) * ry)
                : static_cast<int>((0.48f - cosf(ang)) * ry));
            FillCircleAlpha(px, py, r_mid + 5, gr, gg, gb, 28);
            FillCircleAlpha(px, py, r_mid + 2, gr, gg, gb, 64);
        }
    }
    for (int i = 0; i <= kSteps; ++i) {
        float u = -1.0f + 2.0f * (static_cast<float>(i) / kSteps);
        float ang = u * 1.36f;
        int px = ex + static_cast<int>(sinf(ang) * rx);
        int py = ey + (downward
            ? static_cast<int>((cosf(ang) - 0.48f) * ry)
            : static_cast<int>((0.48f - cosf(ang)) * ry));
        FillCircleAlpha(px, py, r_mid, mr, mg, mb, 255);
    }
    for (int i = 4; i <= kSteps - 4; ++i) {
        float u = -1.0f + 2.0f * (static_cast<float>(i) / kSteps);
        float ang = u * 1.36f;
        int px = ex + static_cast<int>(sinf(ang) * rx);
        int py = ey + (downward
            ? static_cast<int>((cosf(ang) - 0.48f) * ry)
            : static_cast<int>((0.48f - cosf(ang)) * ry)) - 1;
        FillCircleAlpha(px, py, r_core, core_r, core_g, core_b, 225);
    }
    (void)phase_sec;
}

void LingshuAuraFaceDisplay::DrawLuminousEye(int cx, int cy, int mirror, EyeShape shape,
                                             float scale, float top_lid, float tilt,
                                             float pupil_scale, float blink_val,
                                             Mood active_mood, float phase_sec) {
    // 笑眼/眨眼弧形直接走圆角月牙渲染，彻底杜绝山峰状尖刺！
    if (shape == EyeShape::HappyArc) {
        float arch_h = (active_mood == Mood::Laughing) ? 24.0f : ((active_mood == Mood::Relaxed) ? 16.0f : 20.0f);
        DrawArcEye(cx, cy + 2, scale, false, arch_h, phase_sec);
        return;
    }
    if (shape == EyeShape::SleepArc) {
        DrawArcEye(cx, cy + 5, scale, true, 16.0f, phase_sec);
        return;
    }

    // FluxGarage/RoboEyes 好奇单眼透视缩放
    float curiosity = 1.0f;
    if ((mirror > 0 && gx_ < -0.25f) || (mirror < 0 && gx_ > 0.25f)) {
        curiosity = 1.0f + fabsf(gx_) * 0.08f;
    }
    float sc = scale * curiosity;

    // 丝滑压扁式眨眼（Squash-and-stretch blink），绝不挖出锯齿山峰！
    int w = static_cast<int>(64.0f * sc);
    int full_h = static_cast<int>(72.0f * sc);
    int h = std::max(8, static_cast<int>(full_h * (1.0f - blink_val * 0.89f)));
    int rad = std::min(std::min(w / 2, h / 2), static_cast<int>(w * 0.42f));

    float gaze_x = gx_;
    if (active_mood == Mood::Silly) {
        gaze_x = mirror * 0.52f;
    }
    int ex = cx + static_cast<int>(gaze_x * 12.0f);
    int ey = cy + static_cast<int>(gy_ * 7.0f) + static_cast<int>(blink_val * 4.0f);
    int x0 = ex - w / 2;
    int y0 = ey - h / 2;

    uint8_t mr = ClampU8(cur_mr_), mg = ClampU8(cur_mg_), mb = ClampU8(cur_mb_);
    uint8_t gr = ClampU8(cur_gr_), gg = ClampU8(cur_gg_), gb = ClampU8(cur_gb_);
    uint8_t core_r = ClampU8(mr * 0.45f + 140.0f);
    uint8_t core_g = ClampU8(mg * 0.45f + 140.0f);
    uint8_t core_b = ClampU8(mb * 0.45f + 140.0f);

    // 1. 柔和霓虹光晕
    if (dark_mode_) {
        FillRoundRectAlpha(x0 - 7, y0 - 7, w + 14, h + 14, rad + 7, gr, gg, gb, 34);
        FillRoundRectAlpha(x0 - 3, y0 - 3, w + 6, h + 6, rad + 3, gr, gg, gb, 78);
    }

    // 2. 通透果冻霓虹眼体（不再叠厚白圈，高级感极光渐变）
    FillRoundRectAlpha(x0, y0, w, h, rad, mr, mg, mb, 255);
    if (h > 22) {
        FillRoundRectAlpha(x0 + 5, y0 + 5, w - 10, h - 10, std::max(5, rad - 5), gr, gg, gb, 115);
    }

    // 3. 瞳孔与星芒/爱心高光（仅睁眼状态绘制）
    if (blink_val < 0.55f && h > 24) {
        int px = ex + static_cast<int>(gaze_x * 8.5f);
        int py = ey + static_cast<int>(gy_ * 6.5f);

        if (shape == EyeShape::HeartIris) {
            float hb = 1.0f + 0.14f * sinf(phase_sec * 6.5f);
            DrawHeart(px, py - 2, static_cast<int>(20.0f * sc * hb), 255, 228, 242, 248);
        } else if (shape == EyeShape::CyberVisor) {
            int sweep = static_cast<int>(sinf(phase_sec * 2.8f) * (w * 0.34f));
            DrawThickLine(ex + sweep - 10, y0 + 8, ex + sweep + 8, y0 + h - 8, 5, 235, 252, 255, 200);
        } else {
            int prx = std::max(5, static_cast<int>(15.0f * sc * pupil_scale));
            int pry = std::max(6, static_cast<int>(18.5f * sc * pupil_scale * (1.0f - blink_val * 0.7f)));
            FillEllipseAlpha(px, py, prx, pry, 8, 22, 46, 225);
            FillEllipseAlpha(px, py + pry / 2, std::max(3, prx / 2), std::max(2, pry / 5), core_r, core_g, core_b, 135);

            if (shape == EyeShape::StarEye) {
                int sr = 8 + static_cast<int>(2.2f * sinf(phase_sec * 7.5f));
                DrawStar4(px - prx / 3, py - pry / 3, sr, 255, 255, 255, 250);
                FillCircleAlpha(px + prx / 2, py + pry / 3, std::max(2, static_cast<int>(3.2f * sc)), 255, 255, 255, 220);
            } else {
                FillCircleAlpha(px - prx / 2, py - pry / 2, std::max(3, static_cast<int>(6.0f * sc)), 255, 255, 255, 250);
                FillCircleAlpha(px + prx / 2, py + pry / 3, std::max(2, static_cast<int>(2.8f * sc)), 240, 255, 255, 215);
            }
        }
    }

    // 4. 仅针对生气/委屈/思考绘制顶部斜睑，彻底移除底部山峰挖空！
    if (blink_val < 0.45f && (top_lid > 0.02f || fabsf(tilt) > 0.04f)) {
        uint16_t bg_c = dark_mode_ ? 0x0000 : 0xFFFF;
        int top_edge = y0 - 10;
        for (int x = x0 - 8; x <= x0 + w + 8; ++x) {
            float u = ClampF((x - ex) / (w * 0.5f), -1.1f, 1.1f);
            int yt = y0 + static_cast<int>((top_lid + tilt * mirror * u * 0.34f) * h);
            if (yt > y0) {
                DrawVLine(x, top_edge, yt, bg_c);
            }
        }
    }
}

void LingshuAuraFaceDisplay::DrawMouth(int cx, int cy, MouthStyle style, float open_ratio, float phase_sec) {
    uint8_t mr = ClampU8(cur_mr_ * 0.55f + 115.0f);
    uint8_t mg = ClampU8(cur_mg_ * 0.55f + 115.0f);
    uint8_t mb = ClampU8(cur_mb_ * 0.55f + 115.0f);

    // Real-time lip-sync override when speaking (stack-chan/m5stack-avatar style)
    if (open_ratio > 0.08f) {
        int mw = 14 + static_cast<int>(open_ratio * 16.0f);
        int mh = 4 + static_cast<int>(open_ratio * 14.0f);
        FillEllipseAlpha(cx, cy + 2, mw + 3, mh + 3, mr, mg, mb, 70);
        FillEllipseAlpha(cx, cy + 2, mw, mh, 255, 118, 152, 230);
        // Glossy inner smile lip rim
        FillEllipseAlpha(cx, cy - mh / 3, std::max(4, mw - 4), std::max(2, mh / 3), 255, 188, 205, 180);
        return;
    }

    switch (style) {
        case MouthStyle::Smile: {
            for (int dx = -16; dx <= 16; ++dx) {
                float u = dx / 16.0f;
                int py = cy + static_cast<int>((1.0f - u * u) * 7.0f) - 2;
                FillCircleAlpha(cx + dx, py, 2, mr, mg, mb, 235);
            }
            break;
        }
        case MouthStyle::BigLaugh: {
            FillEllipseAlpha(cx, cy + 2, 18, 12, 255, 112, 148, 235);
            // Flatten upper edge to form D-shape open laugh
            uint16_t bg_c = dark_mode_ ? 0x0000 : 0xFFFF;
            for (int x = cx - 20; x <= cx + 20; ++x) DrawVLine(x, cy - 12, cy, bg_c);
            DrawThickLine(cx - 17, cy, cx + 17, cy, 2, mr, mg, mb, 240);
            break;
        }
        case MouthStyle::CatOmega: {
            // Cute ":3" / "ω" cat mouth
            for (int side = -1; side <= 1; side += 2) {
                int ox = cx + side * 8;
                for (int dx = -8; dx <= 8; ++dx) {
                    float u = dx / 8.0f;
                    int py = cy + static_cast<int>((1.0f - u * u) * 5.0f) - 1;
                    FillCircleAlpha(ox + dx, py, 1, mr, mg, mb, 235);
                }
            }
            break;
        }
        case MouthStyle::Sad: {
            for (int dx = -13; dx <= 13; ++dx) {
                float u = dx / 13.0f;
                int py = cy + 4 - static_cast<int>((1.0f - u * u) * 6.0f);
                FillCircleAlpha(cx + dx, py, 2, mr, mg, mb, 225);
            }
            break;
        }
        case MouthStyle::OpenO: {
            int r = 7 + static_cast<int>(1.5f * sinf(phase_sec * 6.0f));
            FillCircleAlpha(cx, cy + 2, r + 2, mr, mg, mb, 85);
            FillCircleAlpha(cx, cy + 2, r, 255, 118, 152, 235);
            FillCircleAlpha(cx, cy + 2, std::max(2, r - 3), 55, 18, 32, 240);
            break;
        }
        case MouthStyle::Tongue: {
            for (int dx = -15; dx <= 15; ++dx) {
                float u = dx / 15.0f;
                int py = cy + static_cast<int>((1.0f - u * u) * 5.0f) - 2;
                FillCircleAlpha(cx + dx, py, 2, mr, mg, mb, 235);
            }
            int wag = static_cast<int>(sinf(phase_sec * 6.0f) * 2.0f);
            FillEllipseAlpha(cx + 5 + wag, cy + 7, 7, 6, 255, 108, 152, 245);
            DrawThickLine(cx + 5 + wag, cy + 3, cx + 5 + wag, cy + 9, 1, 210, 55, 95, 200);
            break;
        }
        case MouthStyle::ThinkLine: {
            DrawThickLine(cx - 10, cy + 2, cx + 10, cy + 1, 2, mr, mg, mb, 220);
            break;
        }
        case MouthStyle::KissPout: {
            float p = 1.0f + 0.16f * sinf(phase_sec * 5.5f);
            FillCircleAlpha(cx, cy + 1, static_cast<int>(5.0f * p), 255, 118, 175, 240);
            FillCircleAlpha(cx - 2, cy, 2, 255, 220, 235, 220);
            break;
        }
        case MouthStyle::AngryWave: {
            for (int dx = -14; dx <= 14; ++dx) {
                int py = cy + 3 + static_cast<int>(sinf(dx * 0.55f) * 2.5f);
                FillCircleAlpha(cx + dx, py, 2, 255, 120, 96, 235);
            }
            break;
        }
        case MouthStyle::Yawn: {
            float yw = 0.5f + 0.5f * sinf(phase_sec * 1.4f);
            int rx = 5 + static_cast<int>(yw * 5.0f);
            int ry = 3 + static_cast<int>(yw * 7.0f);
            FillEllipseAlpha(cx, cy + 3, rx, ry, 195, 155, 255, 220);
            FillEllipseAlpha(cx, cy + 3, std::max(2, rx - 2), std::max(1, ry - 2), 45, 28, 72, 240);
            break;
        }
        case MouthStyle::Neutral:
        default: {
            // Subtle warm friendly curve
            for (int dx = -10; dx <= 10; ++dx) {
                float u = dx / 10.0f;
                int py = cy + static_cast<int>((1.0f - u * u) * 3.0f);
                FillCircleAlpha(cx + dx, py, 1, mr, mg, mb, 195);
            }
            break;
        }
    }
}

void LingshuAuraFaceDisplay::DrawEffects(Mood active_mood, float phase_sec, float beat_level, bool is_listening) {
    // Soft 2-layer watercolor feathered blush cheeks beneath both eyes
    if (cur_blush_ > 0.05f) {
        uint8_t ba_outer = ClampU8(cur_blush_ * 42.0f);
        uint8_t ba_inner = ClampU8(cur_blush_ * 82.0f);
        FillEllipseAlpha(56, 108, 22, 10, 255, 108, 162, ba_outer);
        FillEllipseAlpha(56, 108, 14, 6, 255, 118, 168, ba_inner);
        FillEllipseAlpha(FACE_W - 56, 108, 22, 10, 255, 108, 162, ba_outer);
        FillEllipseAlpha(FACE_W - 56, 108, 14, 6, 255, 118, 168, ba_inner);
    }

    switch (active_mood) {
        case Mood::Music: {
            DrawHeadphones(beat_level, phase_sec);
            DrawMusicEqualizer(beat_level, phase_sec);
            // Floating neon musical notes rising on left & right
            float f1 = fmodf(phase_sec * 0.55f, 1.0f);
            float f2 = fmodf(phase_sec * 0.55f + 0.5f, 1.0f);
            uint8_t a1 = static_cast<uint8_t>((1.0f - f1) * 235.0f);
            uint8_t a2 = static_cast<uint8_t>((1.0f - f2) * 235.0f);
            DrawMusicNote(36 + static_cast<int>(sinf(phase_sec * 3.0f) * 5),
                          56 - static_cast<int>(f1 * 34), 4, 105, 248, 255, a1);
            DrawMusicNote(FACE_W - 40 + static_cast<int>(cosf(phase_sec * 2.8f) * 5),
                          58 - static_cast<int>(f2 * 34), 4, 225, 130, 255, a2);
            break;
        }
        case Mood::Loving:
        case Mood::Kissy: {
            float f1 = fmodf(phase_sec * 0.65f, 1.0f);
            float f2 = fmodf(phase_sec * 0.65f + 0.45f, 1.0f);
            DrawHeart(34, 62 - static_cast<int>(f1 * 38), 11, 255, 96, 168, static_cast<uint8_t>((1.0f - f1) * 240));
            DrawHeart(FACE_W - 34, 66 - static_cast<int>(f2 * 38), 9, 255, 132, 195, static_cast<uint8_t>((1.0f - f2) * 240));
            break;
        }
        case Mood::Happy:
        case Mood::Laughing:
        case Mood::Greeting:
        case Mood::Confident:
        case Mood::Winking: {
            float tw = 0.5f + 0.5f * sinf(phase_sec * 6.0f);
            DrawStar4(30, 32, 6 + static_cast<int>(tw * 4), 255, 242, 155, static_cast<uint8_t>(140 + tw * 110));
            DrawStar4(FACE_W - 30, 38, 5 + static_cast<int>((1.0f - tw) * 4), 130, 255, 245, static_cast<uint8_t>(140 + (1.0f - tw) * 110));
            break;
        }
        case Mood::Crying: {
            // Animated streaming teardrops falling down cheeks
            for (int k = 0; k < 2; ++k) {
                float f = fmodf(phase_sec * 1.15f + k * 0.5f, 1.0f);
                int ty = 104 + static_cast<int>(f * 46);
                uint8_t a = static_cast<uint8_t>((1.0f - f * 0.7f) * 240);
                DrawSweatDrop(82, ty, 5, a);
                DrawSweatDrop(FACE_W - 82, ty, 5, a);
            }
            break;
        }
        case Mood::Embarrassed:
        case Mood::Shocked: {
            float f = fmodf(phase_sec * 0.85f, 1.0f);
            DrawSweatDrop(FACE_W - 32, 34 + static_cast<int>(f * 36), 6, static_cast<uint8_t>((1.0f - f * 0.5f) * 235));
            break;
        }
        case Mood::Angry: {
            int pulse = static_cast<int>(2.0f * sinf(phase_sec * 9.0f));
            DrawAngerMark(FACE_W - 34, 30, 10 + pulse, 245);
            break;
        }
        case Mood::Thinking:
        case Mood::Confused: {
            int bob = static_cast<int>(sinf(phase_sec * 3.5f) * 4.0f);
            DrawQuestionMark(FACE_W - 32, 36 + bob, 9, 130, 235, 255, 235);
            if (active_mood == Mood::Confused) {
                float f = fmodf(phase_sec * 0.7f, 1.0f);
                DrawSweatDrop(32, 38 + static_cast<int>(f * 26), 5, static_cast<uint8_t>((1.0f - f * 0.5f) * 220));
            }
            break;
        }
        case Mood::Searching: {
            // 3 orbiting neon search dots at the bottom
            int cy = FACE_H - 15;
            for (int i = 0; i < 3; ++i) {
                float ang = phase_sec * 4.8f + i * 2.094f;
                int dx = static_cast<int>(cosf(ang) * 28.0f);
                int r = 3 + static_cast<int>((sinf(ang) + 1.0f) * 2.0f);
                uint8_t a = static_cast<uint8_t>(120 + (sinf(ang) + 1.0f) * 65.0f);
                FillCircleAlpha(FACE_W / 2 + dx, cy, r, 95, 245, 255, a);
            }
            break;
        }
        case Mood::Medicine: {
            DrawMedicineBadge(FACE_W - 32, 34, phase_sec);
            float f = fmodf(phase_sec * 0.55f, 1.0f);
            DrawHeart(32, 54 - static_cast<int>(f * 26), 9, 255, 118, 168, static_cast<uint8_t>((1.0f - f) * 220));
            break;
        }
        case Mood::Sleepy: {
            float f1 = fmodf(phase_sec * 0.38f, 1.0f);
            float f2 = fmodf(phase_sec * 0.38f + 0.5f, 1.0f);
            DrawZzz(FACE_W - 48 + static_cast<int>(f1 * 12), 54 - static_cast<int>(f1 * 34), 10,
                    static_cast<uint8_t>((1.0f - f1) * 230));
            DrawZzz(FACE_W - 34 + static_cast<int>(f2 * 10), 42 - static_cast<int>(f2 * 28), 7,
                    static_cast<uint8_t>((1.0f - f2) * 210));
            break;
        }
        case Mood::Sos: {
            uint8_t flash = (sinf(phase_sec * 12.0f) > 0.0f) ? 255 : 110;
            DrawExclamation(28, 56, 22, 255, 82, 68, flash);
            DrawExclamation(FACE_W - 28, 56, 22, 255, 82, 68, flash);
            break;
        }
        default:
            break;
    }

    if (is_listening && active_mood != Mood::Music && active_mood != Mood::Searching) {
        DrawListeningWave(phase_sec);
    }
}

void LingshuAuraFaceDisplay::RenderFrame(uint32_t now_ms) {
    uint16_t bg_c = dark_mode_ ? 0x0000 : 0xFFFF;
    FillCanvas(bg_c);

    float phase_sec = now_ms / 1000.0f;
    auto dev_state = Application::GetInstance().GetDeviceState();
    bool is_listening = (dev_state == kDeviceStateListening);

    // Living breath & kinetic motion offsets (RoboEyes + Stack-chan)
    float breath_y = sinf(phase_sec * 2.1f) * 2.6f;
    float kinetic_x = 0.0f;
    float kinetic_y = 0.0f;

    if (current_mood_ == Mood::Laughing || current_mood_ == Mood::Greeting) {
        kinetic_y = -fabsf(sinf(phase_sec * 8.5f)) * 7.5f;
    } else if (current_mood_ == Mood::Confused) {
        kinetic_x = sinf(phase_sec * 9.0f) * 5.0f;
    } else if (current_mood_ == Mood::Shocked || current_mood_ == Mood::Sos) {
        kinetic_x = sinf(phase_sec * 24.0f) * 2.5f;
        kinetic_y = cosf(phase_sec * 21.0f) * 2.0f;
    } else if (current_mood_ == Mood::Music) {
        kinetic_x = sinf(phase_sec * 3.8f) * (4.0f + beat_env_ * 5.0f);
        kinetic_y = -fabsf(sinf(phase_sec * 7.6f)) * (2.0f + beat_env_ * 5.5f);
    }

    const EyeParams& mp = GetMoodParams(current_mood_);
    int eye_y = 66 + static_cast<int>(breath_y + kinetic_y);
    int left_x = 88 + static_cast<int>(kinetic_x);
    int right_x = FACE_W - 88 + static_cast<int>(kinetic_x);

    DrawLuminousEye(left_x, eye_y, +1, mp.shape_l, cur_scale_l_, cur_top_l_, cur_tilt_,
                    cur_pupil_, blink_, current_mood_, phase_sec);
    DrawLuminousEye(right_x, eye_y, -1, mp.shape_r, cur_scale_r_, cur_top_r_, cur_tilt_,
                    cur_pupil_, blink_, current_mood_, phase_sec);

    // Mouth (hidden only during Music mode where the 7-bar spectrum takes the stage cleanly)
    if (current_mood_ != Mood::Music) {
        int mouth_y = 122 + static_cast<int>(breath_y * 0.7f + kinetic_y * 0.6f);
        DrawMouth(FACE_W / 2 + static_cast<int>(kinetic_x * 0.6f), mouth_y, mp.mouth, mouth_open_, phase_sec);
    }

    DrawEffects(current_mood_, phase_sec, beat_env_, is_listening);
}
