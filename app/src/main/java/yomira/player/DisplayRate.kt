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
 * Keeps the screen and mpv in agreement about the refresh rate while a video plays, with the
 * playback optimizer on or off (the optimizer's plan picks the rate when it is on).
 *
 * - The panel goes to the video's frame rate or an exact multiple of it when the phone has one,
 *   otherwise to the lowest rate at or above the video's (48 fps on a 60/90 Hz panel: 60 Hz). With
 *   interpolation on, every refresh is a rendered frame, so the lower rate is less GPU work for the
 *   same smoothness.
 * - mpv is told the screen's rate only when the screen runs at the video's own rate ([mpvRate]).
 *   On a faster screen display sync would make every refresh a rendered frame with interpolation
 *   and shaders, more than some phones can draw (the player stalled and closed on a 90 Hz Galaxy
 *   A15 when it was told 90 Hz for a 48 fps video).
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

    /** The rate this player gave mpv (0: none), to tell it apart from FORCE FPS in the stats. */
    @Volatile
    var toldHz: Double = 0.0
        private set

    /**
     * The rate mpv is told, or 0. Only when the screen runs at the video's own rate (59.94 fps on
     * 60 Hz): display sync then puts each frame on exactly one refresh, with no more rendering than
     * without it. Without the rate mpv shows frames by their timestamps, and a frame that lands on a
     * refresh boundary is dropped.
     */
    fun mpvRate(panelHz: Float, fps: Double): Float =
        if (panelHz > 1f && fps > 1.0 && abs(panelHz / fps - 1.0) < SAME_RATE) panelHz else 0f

    suspend fun run(
        activity: Activity,
        surfaceView: SurfaceView,
        mpv: () -> MPV?,
        prefs: SmoothnessPreferences = SmoothnessPreferences(),
    ) {
        val optimizer = OptimizerPreferences()
        var requested: DisplayMode? = null
        // The rate this loop gave mpv; a different value there was set by the user (FORCE FPS).
        var told = 0.0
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

            val current = runCatching { m.getPropertyDouble("override-display-fps") }.getOrNull() ?: 0.0
            if (abs(current - told) > 0.01) continue // the user's own rate stays
            val wanted = mpvRate(PlaybackOptimizer.refreshRate(activity), fps).toDouble()
            if (abs(wanted - told) > 0.01) {
                runCatching { m.setPropertyString("override-display-fps", "%.3f".format(Locale.ROOT, wanted)) }
                told = runCatching { m.getPropertyDouble("override-display-fps") }.getOrNull() ?: wanted
                toldHz = told
            }
        }
    }

    /** How close the screen and the video must be to count as the same rate (0.5 %). */
    private const val SAME_RATE = 0.005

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
