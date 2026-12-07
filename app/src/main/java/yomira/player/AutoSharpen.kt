package yomira.player

import eu.kanade.tachiyomi.ui.player.settings.DecoderPreferences
import `is`.xyz.mpv.MPV
import logcat.LogPriority
import tachiyomi.core.common.util.system.logcat
import uy.kohesive.injekt.Injekt
import uy.kohesive.injekt.api.get
import yomira.anime4k.EnhancedDownloads

/**
 * The player's sharpen filter costs a mid-range phone about 5 ms of GPU time a frame, plus a render
 * pass of its own. A video of more than 30 fps has 16.7 ms a frame for everything, so with sharpen
 * on it dropped frames; an Anime4K episode already comes out of the shaders as sharp as it gets.
 * For those videos sharpen is turned off while they play, and the value in effect before comes back
 * with the next video that has time for it. The saved setting is never changed.
 */
object AutoSharpen {

    private const val MAX_FPS = 30.0

    /** Sharpen in effect when it was turned off, and the slider value at that moment. */
    private var saved: Double? = null
    private var savedSetting = 0

    /** The player that [saved] belongs to: a new player starts from its own settings. */
    private var player = 0

    fun skips(fps: Double?, enhanced: Boolean): Boolean = enhanced || (fps ?: 0.0) > MAX_FPS

    /**
     * The sharpen value for the next video, or null to leave it as it is. [current] is mpv's value
     * now and [setting] the slider's; a slider moved while sharpen was off is the value that returns.
     */
    @Synchronized
    fun next(skip: Boolean, current: Double, setting: Int): Double? {
        if (skip) {
            if (current == 0.0) return null
            saved = current
            savedSetting = setting
            return 0.0
        }
        val value = saved ?: return null
        saved = null
        return if (setting != savedSetting) setting.toDouble() else value
    }

    @Synchronized
    fun reset() {
        saved = null
    }

    /** Called for every file mpv loads, with the URL of the video being played. */
    fun onFileLoaded(mpv: MPV, videoUrl: String?) {
        val id = System.identityHashCode(mpv)
        if (id != player) {
            reset()
            player = id
        }
        val fps = runCatching { mpv.getPropertyDouble("container-fps") }.getOrNull()
        val enhanced = EnhancedDownloads.isEnhanced(videoUrl)
        val current = runCatching { mpv.getPropertyDouble("sharpen") }.getOrNull() ?: return
        val setting = Injekt.get<DecoderPreferences>().sharpenFilter().get()
        val value = next(skips(fps, enhanced), current, setting) ?: return
        runCatching { mpv.setPropertyDouble("sharpen", value) }
        logcat(LogPriority.INFO) { "Sharpen $value for this video (fps $fps, Anime4K $enhanced)" }
    }
}
