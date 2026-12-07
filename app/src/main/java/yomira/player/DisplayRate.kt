package yomira.player

import android.app.Activity
import android.os.Build
import android.view.Surface
import android.view.SurfaceView
import `is`.xyz.mpv.MPV
import kotlinx.coroutines.delay
import java.util.Locale
import kotlin.math.abs

/**
 * Keeps the screen and mpv in agreement about the refresh rate while a video plays. The playback
 * optimizer does its own pacing, so this only runs while the optimizer is off.
 *
 * - The panel goes to the video's frame rate or an exact multiple of it when the phone has one,
 *   otherwise to the lowest rate at or above the video's (48 fps on a 60/90 Hz panel: 60 Hz). With
 *   interpolation on, every refresh is a rendered frame, so the lower rate is less GPU work for the
 *   same smoothness.
 * - mpv is told the rate the panel really runs at, so display-resample and interpolation work from
 *   the true value instead of a guess or a number the panel cannot show.
 *
 * The user's own settings (video-sync, interpolation, shaders) are never touched. A rate set by the
 * user during a video (a script or input.conf) is left alone until the next video.
 */
object DisplayRate {

    /** The display mode for a video at [fps], or null to leave the screen to the system. */
    fun choose(modes: List<DisplayMode>, fps: Double): DisplayMode? {
        if (modes.isEmpty() || fps <= 1.0) return null
        val fitting = modes.filter { it.hz >= fps - 0.5 }
        return fitting.filter { PlaybackOptimizer.isExact(it.hz, fps) }.minByOrNull { it.hz }
            ?: fitting.minByOrNull { it.hz }
            ?: modes.maxByOrNull { it.hz }
    }

    suspend fun run(
        activity: Activity,
        surfaceView: SurfaceView,
        mpv: () -> MPV?,
        prefs: SmoothnessPreferences = SmoothnessPreferences(),
    ) {
        val optimizer = OptimizerPreferences()
        var video: String? = null
        var requested: DisplayMode? = null
        // The rate last given to mpv for this video; null until the first one.
        var told: Double? = null
        var userTookOver = false
        while (true) {
            delay(1_000)
            if (optimizer.enabled().get()) {
                video = null
                requested = null
                continue
            }
            val m = mpv() ?: continue
            val fps = m.double("container-fps") ?: m.double("estimated-vf-fps") ?: 0.0
            val key = runCatching { m.getPropertyString("path") }.getOrNull().orEmpty() + "|" +
                "%.3f".format(Locale.ROOT, fps)
            if (key != video) {
                video = key
                told = null
                userTookOver = false
            }

            // 1. Screen.
            val target = if (prefs.matchFrameRate().get()) choose(PlaybackOptimizer.displayModes(activity), fps) else null
            if (target != requested) {
                request(activity, surfaceView, target)
                requested = target
            }

            // 2. mpv: the rate the panel really runs at.
            if (userTookOver) continue
            val current = m.double("override-display-fps") ?: 0.0
            val last = told
            if (last != null && abs(current - last) > 0.01) {
                userTookOver = true
                continue
            }
            val panel = PlaybackOptimizer.refreshRate(activity).toDouble()
            if (panel > 1.0 && (last == null || abs(panel - last) > 0.01)) {
                runCatching { m.setPropertyString("override-display-fps", "%.3f".format(Locale.ROOT, panel)) }
                told = runCatching { m.getPropertyDouble("override-display-fps") }.getOrNull() ?: panel
            }
        }
    }

    private fun MPV.double(name: String): Double? = runCatching { getPropertyDouble(name) }.getOrNull()?.takeIf { it > 0.0 }

    private fun request(activity: Activity, surfaceView: SurfaceView, mode: DisplayMode?) {
        val hz = mode?.hz ?: 0f
        runCatching {
            val params = activity.window.attributes
            params.preferredDisplayModeId = mode?.id ?: 0
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) params.preferredRefreshRate = hz
            activity.window.attributes = params
        }
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) return
        val surface = surfaceView.holder?.surface ?: return
        if (!surface.isValid) return
        // The surface asks for the same rate as the window, so the two never pull apart.
        runCatching {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                surface.setFrameRate(hz, Surface.FRAME_RATE_COMPATIBILITY_FIXED_SOURCE, Surface.CHANGE_FRAME_RATE_ONLY_IF_SEAMLESS)
            } else {
                surface.setFrameRate(hz, Surface.FRAME_RATE_COMPATIBILITY_FIXED_SOURCE)
            }
        }
    }
}
