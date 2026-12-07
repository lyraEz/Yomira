package yomira.player

import android.app.Activity
import android.os.Build
import android.view.Surface
import android.view.SurfaceView
import `is`.xyz.mpv.MPV
import kotlinx.coroutines.delay

/**
 * Keeps the screen and mpv in agreement about the refresh rate while a video plays, with the
 * playback optimizer on or off (the optimizer's plan picks the rate when it is on).
 *
 * - The panel goes to the video's frame rate or an exact multiple of it when the phone has one,
 *   otherwise to the lowest rate at or above the video's (48 fps on a 60/90 Hz panel: 60 Hz). With
 *   interpolation on, every refresh is a rendered frame, so the lower rate is less GPU work for the
 *   same smoothness.
 * - mpv's own refresh rate setting is left alone: giving it the panel's rate turns on display sync,
 *   and with interpolation and shaders every refresh becomes a rendered frame, more than some phones
 *   can draw (the player stalled and closed on a 90 Hz Galaxy A15).
 *
 * The user's own settings (video-sync, interpolation, shaders) are never touched.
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

    suspend fun run(
        activity: Activity,
        surfaceView: SurfaceView,
        mpv: () -> MPV?,
        prefs: SmoothnessPreferences = SmoothnessPreferences(),
    ) {
        val optimizer = OptimizerPreferences()
        var requested: DisplayMode? = null
        while (true) {
            delay(1_000)
            val m = mpv() ?: continue
            val fps = m.double("container-fps") ?: m.double("estimated-vf-fps") ?: 0.0
            // With the optimizer on, its plan (which the user can override) decides.
            val modes = PlaybackOptimizer.displayModes(activity)
            availableHz = modes.map { it.hz }
            val target = when {
                optimizer.enabled().get() -> PlaybackOptimizer.plan.value?.refresh
                prefs.matchFrameRate().get() -> choose(modes, fps)
                else -> null
            }
            requestedHz = target?.hz ?: 0f
            // Asked once per change: asking again while the phone keeps another rate makes the
            // screen and the video surface switch back and forth.
            if (target != requested) {
                request(activity, surfaceView, target, optimizer.allowModeSwitch().get())
                requested = target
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
