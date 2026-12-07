package yomira

import org.junit.jupiter.api.Assertions.assertEquals
import org.junit.jupiter.api.Assertions.assertNull
import org.junit.jupiter.api.Test
import yomira.player.DisplayMode
import yomira.player.DisplayRate
import yomira.player.MpvConfText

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
    fun `mpv is told the screen rate only when it matches the video`() {
        assertEquals(60f, DisplayRate.mpvRate(60f, 59.94))
        assertEquals(60f, DisplayRate.mpvRate(60f, 60.0))
        assertEquals(0f, DisplayRate.mpvRate(90f, 47.952))
        assertEquals(0f, DisplayRate.mpvRate(60f, 47.952))
        assertEquals(0f, DisplayRate.mpvRate(60f, 23.976))
        assertEquals(0f, DisplayRate.mpvRate(0f, 59.94))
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
