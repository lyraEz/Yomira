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
 * - mpv is told the rate the screen really runs at, as mpv-android does: mpv cannot measure it on
 *   Android, and without it there is no display sync, so mpv shows frames by their timestamps and
 *   drops the ones that land on a refresh boundary ("output" drops).
 * - If the phone cannot keep up with display sync (playback stops moving, or frames keep coming
 *   late), mpv is left without the rate again for the rest of that video ([SyncWatch]).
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

    /** True when display sync was given up for the current video because the phone could not keep up. */
    @Volatile
    var backedOff: Boolean = false
        private set

    /** The rate mpv is told: the screen's real rate, or 0 when it is not known. */
    fun mpvRate(panelHz: Float): Float = if (panelHz > 1f) panelHz else 0f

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
        var video: String? = null
        var watch = SyncWatch()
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

            val path = runCatching { m.getPropertyString("path") }.getOrNull().orEmpty()
            if (path != video) {
                video = path
                backedOff = false
                watch = SyncWatch()
            }
            val current = runCatching { m.getPropertyDouble("override-display-fps") }.getOrNull() ?: 0.0
            if (abs(current - told) > 0.01) continue // the user's own rate stays
            if (told > 0.0 && !backedOff) {
                val playing = !m.flag("pause") && !m.flag("paused-for-cache") && !m.flag("seeking")
                val position = runCatching { m.getPropertyDouble("time-pos") }.getOrNull() ?: 0.0
                val late = runCatching { m.getPropertyInt("vo-delayed-frame-count") }.getOrNull() ?: 0
                if (watch.tooSlow(playing, position, late)) backedOff = true
            }
            val wanted = if (backedOff) 0.0 else mpvRate(PlaybackOptimizer.refreshRate(activity)).toDouble()
            if (abs(wanted - told) > 0.01) {
                runCatching { m.setPropertyString("override-display-fps", "%.3f".format(Locale.ROOT, wanted)) }
                told = runCatching { m.getPropertyDouble("override-display-fps") }.getOrNull() ?: wanted
                toldHz = told
                watch = SyncWatch()
            }
        }
    }

    private fun MPV.flag(name: String): Boolean = runCatching { getPropertyBoolean(name) }.getOrNull() ?: false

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

/**
 * Checked once a second while mpv has the screen rate. Display sync draws on every refresh; a phone
 * that cannot keep up shows it as playback that stops moving or frames that keep coming late.
 */
class SyncWatch {
    private val moved = ArrayDeque<Double>()
    private val lateCounts = ArrayDeque<Int>()
    private var lastPosition = Double.NaN

    /** True once the last [STALL_SECONDS] playing seconds barely moved or [LATE_LIMIT] frames came late in [LATE_SECONDS]. */
    fun tooSlow(playing: Boolean, position: Double, late: Int): Boolean {
        if (!playing) {
            // Pauses, seeks and buffering say nothing about drawing speed.
            moved.clear()
            lateCounts.clear()
            lastPosition = Double.NaN
            return false
        }
        if (!lastPosition.isNaN()) moved.addLast(position - lastPosition)
        lastPosition = position
        lateCounts.addLast(late)
        while (moved.size > STALL_SECONDS) moved.removeFirst()
        while (lateCounts.size > LATE_SECONDS + 1) lateCounts.removeFirst()
        val stalled = moved.size == STALL_SECONDS && moved.all { it < MIN_PROGRESS }
        val keepsLate = lateCounts.size == LATE_SECONDS + 1 && lateCounts.last() - lateCounts.first() >= LATE_LIMIT
        return stalled || keepsLate
    }

    private companion object {
        const val STALL_SECONDS = 3
        const val MIN_PROGRESS = 0.3
        const val LATE_SECONDS = 5
        const val LATE_LIMIT = 15
    }
}
