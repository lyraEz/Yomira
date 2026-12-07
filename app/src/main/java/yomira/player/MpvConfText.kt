package yomira.player

/** Reads settings out of the user's mpv.conf text. */
object MpvConfText {

    /** What the "fast" profile changes (mpv's etc/builtin.conf). */
    val FAST_PROFILE_OPTIONS = listOf(
        "scale",
        "dscale",
        "dither",
        "correct-downscaling",
        "linear-downscaling",
        "sigmoid-upscaling",
        "hdr-compute-peak",
        "allow-delayed-peak-detect",
    )

    /**
     * The top-level settings (before the first `[profile]` section) as name to value; a later line
     * wins. A bare flag reads as "yes" and a `no-` flag as "no".
     */
    fun topLevel(text: String): Map<String, String> {
        val result = LinkedHashMap<String, String>()
        for (raw in text.lineSequence()) {
            val line = stripComment(raw).trim()
            if (line.startsWith("[")) break
            if (line.isEmpty()) continue
            val body = line.removePrefix("--")
            val eq = body.indexOf('=')
            val (name, value) = when {
                eq >= 0 -> body.substring(0, eq).trim() to unquote(body.substring(eq + 1).trim())
                body.startsWith("no-") -> body.removePrefix("no-") to "no"
                else -> body to "yes"
            }
            if (name.isNotEmpty()) result[name] = value
        }
        return result
    }

    private fun stripComment(line: String): String {
        var quote: Char? = null
        line.forEachIndexed { i, c ->
            when {
                quote != null -> if (c == quote) quote = null
                c == '"' || c == '\'' -> quote = c
                c == '#' -> return line.substring(0, i)
            }
        }
        return line
    }

    private fun unquote(value: String): String =
        if (value.length >= 2 && (value[0] == '"' || value[0] == '\'') && value.last() == value[0]) {
            value.substring(1, value.length - 1)
        } else {
            value
        }
}
