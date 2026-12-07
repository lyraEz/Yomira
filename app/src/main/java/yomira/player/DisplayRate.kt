package yomira.player

import android.app.Activity
import android.os.Build
import android.os.SystemClock
import android.view.Surface
import android.view.SurfaceView
import `is`.xyz.mpv.MPV
import kotlinx.coroutines.delay
import java.util.Locale
import kotlin.math.abs

/**
 * Keeps the screen and mpv in agreement about the refresh rate while a video plays, with the
 * playback optimizer on or off (the optimizer's plan picks the rate when it is on).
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

    /** The refresh rate asked of the screen for the current video, 0 when it is left to the system. */
    @Volatile
    var requestedHz: Float = 0f
        private set

    /** The refresh rates the screen offers. */
    @Volatile
    var availableHz: List<Float> = emptyList()
        private set

    /** True when the user set mpv's refresh rate during this video (FORCE FPS, a script, input.conf). */
    @Volatile
    var userRate: Boolean = false
        private set

    suspend fun run(
        activity: Activity,
        surfaceView: SurfaceView,
        mpv: () -> MPV?,
        prefs: SmoothnessPreferences = SmoothnessPreferences(),
    ) {
        val optimizer = OptimizerPreferences()
        var video: String? = null
        var requested: DisplayMode? = null
        var requestedAt = 0L
        // The rate last given to mpv for this video; null until the first one.
        var told: Double? = null
        while (true) {
            delay(1_000)
            val m = mpv() ?: continue
            val fps = m.double("container-fps") ?: m.double("estimated-vf-fps") ?: 0.0
            val key = runCatching { m.getPropertyString("path") }.getOrNull().orEmpty() + "|" +
                "%.3f".format(Locale.ROOT, fps)
            if (key != video) {
                video = key
                told = null
                userRate = false
            }

            // 1. Screen. With the optimizer on, its plan (which the user can override) decides.
            val modes = PlaybackOptimizer.displayModes(activity)
            availableHz = modes.map { it.hz }
            val target = when {
                optimizer.enabled().get() -> PlaybackOptimizer.plan.value?.refresh
                prefs.matchFrameRate().get() -> choose(modes, fps)
                else -> null
            }
            requestedHz = target?.hz ?: 0f
            val panel = PlaybackOptimizer.refreshRate(activity)
            val now = SystemClock.uptimeMillis()
            // Asked again while the screen is not there yet: a recreated surface or another window
            // can drop the request.
            val notThere = target != null && abs(panel - target.hz) > 0.5f && now - requestedAt > 3_000
            if (target != requested || notThere) {
                request(activity, surfaceView, target, optimizer.allowModeSwitch().get())
                requested = target
                requestedAt = now
            }

            // 2. mpv: the rate the screen really runs at.
            if (userRate) continue
            val current = m.double("override-display-fps") ?: 0.0
            val last = told
            if (last != null && abs(current - last) > 0.01) {
                userRate = true
                continue
            }
            if (panel > 1f && (last == null || abs(panel - last) > 0.01)) {
                runCatching { m.setPropertyString("override-display-fps", "%.3f".format(Locale.ROOT, panel)) }
                told = runCatching { m.getPropertyDouble("override-display-fps") }.getOrNull() ?: panel.toDouble()
            }
        }
    }

    private fun MPV.double(name: String): Double? = runCatching { getPropertyDouble(name) }.getOrNull()?.takeIf { it > 0.0 }

    private fun request(activity: Activity, surfaceView: SurfaceView, mode: DisplayMode?, allowBlank: Boolean) {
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
                surface.setFrameRate(
                    hz,
                    Surface.FRAME_RATE_COMPATIBILITY_FIXED_SOURCE,
                    if (allowBlank) Surface.CHANGE_FRAME_RATE_ALWAYS else Surface.CHANGE_FRAME_RATE_ONLY_IF_SEAMLESS,
                )
            } else {
                surface.setFrameRate(hz, Surface.FRAME_RATE_COMPATIBILITY_FIXED_SOURCE)
            }
        }
    }
}
