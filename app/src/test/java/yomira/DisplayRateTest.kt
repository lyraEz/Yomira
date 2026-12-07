package yomira

import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertFalse
import org.junit.jupiter.api.Assertions.assertNull
import org.junit.jupiter.api.Assertions.assertTrue
import org.junit.jupiter.api.Test
import yomira.player.DisplayMode
import yomira.player.DisplayRate
import yomira.player.MpvConfText
import yomira.player.SyncWatch

class DisplayRateTest {

    private fun modes(vararg hz: Float) = hz.mapIndexed { i, rate -> DisplayMode(i + 1, rate) }

    @Test
    fun `a 48 fps video on a 60 and 90 Hz panel runs at 60 Hz`() {
        assertEquals(60f, DisplayRate.choose(modes(60f, 90f), 47.952)?.hz)
    }

    @Test
    fun `an exact multiple of the video wins over a lower rate`() {
        assertEquals(96f, DisplayRate.choose(modes(60f, 90f, 96f, 120f), 47.952)?.hz)
        assertEquals(48f, DisplayRate.choose(modes(48f, 60f, 120f), 23.976)?.hz)
        assertEquals(60f, DisplayRate.choose(modes(60f, 90f, 120f), 30.0)?.hz)
    }

    @Test
    fun `without an exact multiple the lowest rate at or above the video is used`() {
        assertEquals(60f, DisplayRate.choose(modes(60f, 90f), 23.976)?.hz)
        assertEquals(90f, DisplayRate.choose(modes(60f, 90f), 75.0)?.hz)
    }

    @Test
    fun `a video faster than every mode gets the fastest one, and no data leaves the screen alone`() {
        assertEquals(90f, DisplayRate.choose(modes(60f, 90f), 144.0)?.hz)
        assertNull(DisplayRate.choose(emptyList(), 48.0))
        assertNull(DisplayRate.choose(modes(60f, 90f), 0.0))
    }

    @Test
    fun `mpv is told the screen's real rate`() {
        assertEquals(60f, DisplayRate.mpvRate(60f))
        assertEquals(90f, DisplayRate.mpvRate(90f))
        assertEquals(0f, DisplayRate.mpvRate(0f))
    }

    @Test
    fun `normal playback keeps display sync`() {
        val watch = SyncWatch()
        var late = 0
        for (second in 0..30) {
            if (second % 4 == 0) late++ // an occasional late frame
            assertFalse(watch.tooSlow(true, second.toDouble(), late))
        }
    }

    @Test
    fun `playback that stops moving gives up display sync`() {
        val watch = SyncWatch()
        assertFalse(watch.tooSlow(true, 10.0, 0))
        assertFalse(watch.tooSlow(true, 10.1, 0))
        assertFalse(watch.tooSlow(true, 10.2, 0))
        assertTrue(watch.tooSlow(true, 10.25, 0))
    }

    @Test
    fun `frames that keep coming late give up display sync`() {
        val watch = SyncWatch()
        val results = (0..5).map { watch.tooSlow(true, it.toDouble(), it * 4) }
        assertEquals(listOf(false, false, false, false, false, true), results)
    }

    @Test
    fun `pauses, seeks and buffering are not counted`() {
        val watch = SyncWatch()
        assertFalse(watch.tooSlow(true, 10.0, 0))
        repeat(10) { assertFalse(watch.tooSlow(false, 10.0, 0)) }
        assertFalse(watch.tooSlow(true, 10.0, 0))
        assertFalse(watch.tooSlow(true, 11.0, 0))
    }

    @Test
    fun `mpv conf top-level settings are read up to the first profile`() {
        val conf = """
            # AniZen / Samsung A15
            vo=gpu
            --hwdec=mediacodec-copy
            glsl-shaders="~~/shaders/Anime4K_Thin_Fast.glsl"  # comment
            scale=spline36
            sigmoid-upscaling
            no-correct-downscaling
            scale=spline36

            [ja-aprimorado]
            scale=bilinear
        """.trimIndent()
        val values = MpvConfText.topLevel(conf)
        assertEquals("gpu", values["vo"])
        assertEquals("mediacodec-copy", values["hwdec"])
        assertEquals("~~/shaders/Anime4K_Thin_Fast.glsl", values["glsl-shaders"])
        assertEquals("spline36", values["scale"])
        assertEquals("yes", values["sigmoid-upscaling"])
        assertEquals("no", values["correct-downscaling"])
        assertEquals(6, values.size)
    }
}
