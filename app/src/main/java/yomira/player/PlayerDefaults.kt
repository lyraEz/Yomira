package yomira.player

import eu.kanade.tachiyomi.ui.player.settings.DecoderPreferences
import tachiyomi.core.common.preference.PreferenceStore
import uy.kohesive.injekt.Injekt
import uy.kohesive.injekt.api.get

/** Puts every player tweak back to the light defaults (Yomira options and heavy decoder ones). */
object PlayerDefaults {

    fun reset(store: PreferenceStore = Injekt.get(), decoder: DecoderPreferences = Injekt.get()) {
        val keys = listOf(
            "yomira_match_frame_rate", "yomira_smooth_motion", "yomira_video_glass_rate", "yomira_image_quality",
            "yomira_big_buffer", "yomira_decoder_framedrop", "yomira_fast_decode", "yomira_fast_seek",
            "yomira_frame_stats", "yomira_anti_ring", "yomira_dither", "yomira_tone_mapping", "yomira_deinterlace",
            "yomira_optimizer", "yomira_optimizer_adaptive", "yomira_optimizer_battery",
            "yomira_optimizer_mode_switch", "yomira_optimizer_refresh", "yomira_optimizer_sync",
            "yomira_night_mode", "yomira_dialogue_boost", "yomira_bass_boost", "yomira_resume_rewind",
            "yomira_audio_mono", "yomira_audio_balance", "yomira_audio_spatial", "yomira_audio_treble",
            "yomira_blue_light", "yomira_speed_per_anime",
        )
        keys.forEach { key -> runCatching { store.getString(key).delete() } }
        runCatching { decoder.smoothMotion().delete() }
        runCatching { decoder.interpolationMode().delete() }
        runCatching { decoder.enableAnime4K().delete() }
        runCatching { decoder.anime4kMode().delete() }
        runCatching { decoder.anime4kQuality().delete() }
        runCatching { decoder.upscaler().delete() }
        runCatching { decoder.lightAiLook().delete() }
        runCatching { decoder.lightAiQuality().delete() }
        runCatching { decoder.videoDebanding().delete() }
        runCatching { decoder.gpuNext().delete() }
        runCatching { decoder.highQualityScaling().delete() }
        runCatching { decoder.adaptiveShaderScaling().delete() }
    }

    /** One-time reset when updating to the version that fixed the overheating defaults. */
    fun migrate(store: PreferenceStore = Injekt.get()): Boolean {
        val done = store.getBoolean("yomira_player_defaults_v150", false)
        if (done.get()) return false
        reset(store)
        done.set(true)
        return true
    }
}
