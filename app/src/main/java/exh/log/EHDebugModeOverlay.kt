package exh.log

import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Shadow
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import eu.kanade.tachiyomi.ui.player.PlayerActivity
import eu.kanade.tachiyomi.ui.player.PlayerStats
import `is`.xyz.mpv.MPV
import kotlinx.coroutines.delay
import java.text.DecimalFormat
import java.text.DecimalFormatSymbols
import java.util.Locale

@Composable
fun InterpolationStatsOverlay() {
    val activity = LocalContext.current as? PlayerActivity
    val mpv = activity?.viewModel?.mpv
    val optimizerPrefs = remember { yomira.player.OptimizerPreferences() }
    LaunchedEffect(Unit) {
        while (true) {
            PlayerStats.estimatedVfFps.value = mpv?.getPropertyDouble("estimated-vf-fps") ?: 0.0
            PlayerStats.videoParamsFps.value = mpv?.getPropertyDouble("video-params/fps") ?: 0.0
            PlayerStats.containerFps.value = mpv?.getPropertyDouble("container-fps") ?: 0.0
            // What mpv paces against: the override when set, otherwise what it detected.
            PlayerStats.displayFps.value = mpv?.getPropertyDouble("display-fps") ?: 0.0
            PlayerStats.panelHz.value = activity?.let { yomira.player.PlaybackOptimizer.refreshRate(it).toDouble() } ?: 0.0
            PlayerStats.estimatedDisplayFps.value = mpv?.getPropertyDouble("estimated-display-fps") ?: 0.0
            PlayerStats.askedHz.value = yomira.player.DisplayRate.requestedHz.toDouble()
            PlayerStats.screenModes.value = yomira.player.DisplayRate.availableHz.sorted()
                .joinToString("/") { "%.0f".format(Locale.ROOT, it) }
            val override = mpv?.getPropertyDouble("override-display-fps") ?: 0.0
            val byYomira = override > 0.0 && kotlin.math.abs(override - yomira.player.DisplayRate.toldHz) < 0.01
            PlayerStats.rateBy.value = when {
                byYomira -> "Yomira (screen rate)"
                override > 0.0 -> "you (FORCE FPS)"
                yomira.player.DisplayRate.backedOff -> "mpv measures (phone too slow for sync)"
                optimizerPrefs.enabled().get() -> "mpv measures (optimizer on)"
                else -> "mpv measures (optimizer off)"
            }

            PlayerStats.isInterpolating.value = mpv?.getPropertyBoolean("interpolation") ?: false
            PlayerStats.videoSync.value = mpv?.getPropertyString("video-sync") ?: ""
            PlayerStats.tscale.value = mpv?.getPropertyString("tscale") ?: ""
            PlayerStats.delayedFrames.value = mpv?.getPropertyInt("vo-delayed-frame-count")?.toLong() ?: 0L
            PlayerStats.outputDrops.value = mpv?.getPropertyInt("frame-drop-count")?.toLong() ?: 0L
            PlayerStats.decoderDrops.value = mpv?.getPropertyInt("decoder-frame-drop-count")?.toLong() ?: 0L
            PlayerStats.displaySyncActive.value = mpv?.getPropertyBoolean("display-sync-active") ?: false
            PlayerStats.currentVo.value = mpv?.getPropertyString("current-vo") ?: ""
            PlayerStats.mistime.value = mpv?.getPropertyDouble("mistime") ?: 0.0

            PlayerStats.hwdec.value = mpv?.getPropertyString("hwdec-current") ?: ""
            PlayerStats.videoW.value = mpv?.getPropertyInt("video-params/w")?.toLong() ?: 0L
            PlayerStats.videoH.value = mpv?.getPropertyInt("video-params/h")?.toLong() ?: 0L
            PlayerStats.videoOutW.value = mpv?.getPropertyInt("video-out-params/w")?.toLong() ?: 0L
            PlayerStats.videoOutH.value = mpv?.getPropertyInt("video-out-params/h")?.toLong() ?: 0L
            PlayerStats.dwidth.value = mpv?.getPropertyInt("dwidth")?.toLong() ?: 0L
            PlayerStats.dheight.value = mpv?.getPropertyInt("dheight")?.toLong() ?: 0L

            delay(1000)
        }
    }
    val vfFps by PlayerStats.estimatedVfFps.collectAsState(0.0)
    val sourceFps by PlayerStats.videoParamsFps.collectAsState(0.0)
    val containerFps by PlayerStats.containerFps.collectAsState(0.0)
    val displayFps by PlayerStats.displayFps.collectAsState(0.0)
    val actualFps by PlayerStats.estimatedDisplayFps.collectAsState(0.0)
    
    val isInterpolating by PlayerStats.isInterpolating.collectAsState(false)
    val videoSync by PlayerStats.videoSync.collectAsState("")
    val tscale by PlayerStats.tscale.collectAsState("")
    val delayedFrames by PlayerStats.delayedFrames.collectAsState(0L)
    val mistime by PlayerStats.mistime.collectAsState(0.0)
    val panelHz by PlayerStats.panelHz.collectAsState(0.0)
    val outputDrops by PlayerStats.outputDrops.collectAsState(0L)
    val decoderDrops by PlayerStats.decoderDrops.collectAsState(0L)
    val displaySyncActive by PlayerStats.displaySyncActive.collectAsState(false)
    val currentVo by PlayerStats.currentVo.collectAsState("")
    val askedHz by PlayerStats.askedHz.collectAsState(0.0)
    val screenModes by PlayerStats.screenModes.collectAsState("")
    val rateBy by PlayerStats.rateBy.collectAsState("")
    
    val hwdec by PlayerStats.hwdec.collectAsState("")
    val videoW by PlayerStats.videoW.collectAsState(0L)
    val videoH by PlayerStats.videoH.collectAsState(0L)
    val videoOutW by PlayerStats.videoOutW.collectAsState(0L)
    val videoOutH by PlayerStats.videoOutH.collectAsState(0L)
    val dwidth by PlayerStats.dwidth.collectAsState(0L)
    val dheight by PlayerStats.dheight.collectAsState(0L)

    val format = remember {
        DecimalFormat(
            "0.0",
            DecimalFormatSymbols.getInstance(Locale.ENGLISH),
        )
    }

    val shadow = Shadow(color = Color.Black, offset = androidx.compose.ui.geometry.Offset(2f, 2f), blurRadius = 2f)
    val baseStyle = TextStyle(
        fontFamily = FontFamily.Monospace,
        fontSize = 13.sp,
        color = Color.White,
        shadow = shadow,
        lineHeight = 18.sp,
    )

    Column(
        Modifier.padding(16.dp)
    ) {
        Text(text = "SMOOTH MOTION DEBUG (PAGE 6)", style = baseStyle.copy(color = Color(0xFF33BBFF)))
        Spacer(Modifier.height(8.dp))

        // Pipeline. Only vo=mediacodec_embed hands frames straight to the screen; with gpu or
        // gpu-next, hardware-decoded frames still go through mpv's renderer and can be interpolated.
        val isDirect = currentVo == "mediacodec_embed"
        val statusText = when {
            isDirect -> "BYPASSED (Direct HWDEC)"
            !isInterpolating -> "OFF"
            displaySyncActive -> "ACTIVE"
            else -> "NO DISPLAY SYNC"
        }
        val statusColor = when (statusText) {
            "ACTIVE" -> Color.Green
            "OFF" -> Color.Unspecified
            else -> Color.Red
        }
        StatLine("Status", statusText, baseStyle.copy(color = statusColor))
        StatLine("Sync Mode", videoSync, baseStyle)
        StatLine("Scaler", tscale.ifEmpty { "none" }, baseStyle)
        StatLine("Renderer", currentVo.ifEmpty { "-" }, baseStyle)

        Spacer(Modifier.height(12.dp))

        val finalSourceFps = listOf(sourceFps, containerFps, vfFps).firstOrNull { it > 0.0 } ?: 0.0
        val finalActualFps = if (actualFps > 0) actualFps else vfFps
        // In step when what mpv measures matches the rate the screen really runs at.
        val inStep = panelHz > 0 && finalActualFps > 0 && kotlin.math.abs(finalActualFps - panelHz) <= 1.0
        val mpvMatchesPanel = panelHz > 0 && displayFps > 0 && kotlin.math.abs(displayFps - panelHz) <= 0.5

        StatLine("Source Rate", "${format.format(finalSourceFps)} fps", baseStyle)
        StatLine("Actual Display", "${format.format(finalActualFps)} fps", baseStyle.copy(color = if (inStep) Color.Green else Color.Red))
        // Green when the screen runs at the rate Yomira asked for; red when Android kept another one.
        val screenAsAsked = askedHz > 0 && kotlin.math.abs(panelHz - askedHz) <= 0.5
        StatLine(
            "Screen",
            "${format.format(panelHz)} Hz (asked ${if (askedHz > 0) format.format(askedHz) else "-"})",
            baseStyle.copy(color = if (askedHz <= 0) Color.Unspecified else if (screenAsAsked) Color.Green else Color.Red),
        )
        StatLine("Modes", screenModes.ifEmpty { "-" }.let { "$it Hz" }, baseStyle)
        StatLine(
            "mpv Refresh",
            if (displayFps > 0) "${format.format(displayFps)} Hz" else "unknown",
            baseStyle.copy(color = if (mpvMatchesPanel) Color.Green else Color.Red),
        )
        StatLine("Rate by", rateBy.ifEmpty { "-" }, baseStyle)

        Spacer(Modifier.height(8.dp))

        StatLine("Mistime", "${(mistime * 1000).toInt()} ms", baseStyle)
        val drops = outputDrops + decoderDrops
        StatLine(
            "Dropped",
            "$outputDrops output | $decoderDrops decoder",
            baseStyle.copy(color = if (drops > 0) Color.Red else Color.Unspecified),
        )
        StatLine("Late", "$delayedFrames frames", baseStyle)

        Spacer(Modifier.height(12.dp))

        // Hardware details
        val finalW = listOf(dwidth, videoW, videoOutW).firstOrNull { it > 0L } ?: 0L
        val finalH = listOf(dheight, videoH, videoOutH).firstOrNull { it > 0L } ?: 0L
        Row {
            StatLine("Res", "${finalW}x${finalH}", baseStyle)
            Text(" | ", style = baseStyle)
            StatLine("HW", hwdec.ifEmpty { "no" }, baseStyle)
        }
    }
}

@Composable
private fun StatLine(label: String, value: String, style: TextStyle) {
    Text(
        text = String.format(Locale.ENGLISH, "%-15s: %s", label, value),
        style = style,
    )
}
