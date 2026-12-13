package org.loco.admin

import android.app.Activity
import android.app.Dialog
import android.content.Context
import android.content.res.ColorStateList
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.ColorDrawable
import android.graphics.drawable.Drawable
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import android.graphics.drawable.StateListDrawable
import android.util.TypedValue
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.Window
import android.widget.EditText
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView

/** Les quelques écrans de l'application hors du portail (choix du serveur, erreur, bandeau), à l'image du portail et
 *  de l'agent : mêmes couleurs (claires, ou « sombre doux » de Brume en mode sombre), police Outfit, IBM Plex Mono
 *  pour les adresses et empreintes. */
class Ui(private val context: Context) {
    enum class Kind { DEFAULT, PRIMARY }

    val canvas = color(R.color.loco_canvas)
    val bg = color(R.color.loco_bg)
    val bg3 = color(R.color.loco_bg3)
    val field = color(R.color.loco_field)
    val line = color(R.color.loco_line)
    val line2 = color(R.color.loco_line2)
    val text = color(R.color.loco_text)
    val text2 = color(R.color.loco_text2)
    val text3 = color(R.color.loco_text3)
    val err = color(R.color.loco_err)

    private fun color(id: Int) = context.getColor(id)

    fun dp(v: Number) = TypedValue.applyDimension(TypedValue.COMPLEX_UNIT_DIP, v.toFloat(), context.resources.displayMetrics).toInt()

    fun text(s: CharSequence, size: Float = 14f, weight: Int = 400, color: Int = text, mono: Boolean = false): TextView =
        TextView(context).apply {
            this.text = s
            textSize = size
            setTextColor(color)
            typeface = if (mono) Fonts.mono(context) else Fonts.sans(context, weight)
            if (!mono && size >= 18f) letterSpacing = -0.02f
            setLineSpacing(0f, if (size >= 18f) 1.15f else 1.3f)
        }

    /** Panneau du portail (.panel) : fond, bordure fine, coins de 14. */
    fun panel(): LinearLayout = LinearLayout(context).apply {
        orientation = LinearLayout.VERTICAL
        background = rounded(bg, 14, line)
        setPadding(dp(20), dp(18), dp(20), dp(20))
    }

    fun button(label: String, kind: Kind = Kind.DEFAULT, onClick: () -> Unit): TextView = text(label, 14f, 500).apply {
        gravity = Gravity.CENTER
        minHeight = dp(44)
        setPadding(dp(16), 0, dp(16), 0)
        isClickable = true
        isFocusable = true
        val ink = this@Ui.text                              // dans apply, « text » serait celui du bouton
        val (fill, stroke, fg) = if (kind == Kind.PRIMARY) Triple(ink, ink, bg) else Triple(bg, line2, ink)
        setTextColor(fg)
        background = RippleDrawable(ColorStateList.valueOf(withAlpha(fg, 0.16f)), rounded(fill, 9, stroke), rounded(Color.WHITE, 9, null))
        setOnClickListener { if (isEnabled) onClick() }
    }

    fun label(s: String): TextView = text(s, 13f, 500).apply { setPadding(0, 0, 0, dp(6)) }

    fun field(hint: String): EditText = EditText(context).apply {
        this.hint = hint
        textSize = 15f
        setTextColor(this@Ui.text)
        setHintTextColor(text3)
        typeface = Fonts.sans(context, 400)
        setSingleLine()
        minHeight = dp(46)
        setPadding(dp(12), 0, dp(12), 0)
        background = StateListDrawable().apply {
            addState(intArrayOf(android.R.attr.state_focused), rounded(field, 9, text3))
            addState(intArrayOf(), rounded(field, 9, line2))
        }
    }

    /** Valeur technique encadrée (empreinte, adresse), comme le <code> du portail. */
    fun code(value: String): TextView = text(value, 13f, 400, text, mono = true).apply {
        background = rounded(bg3, 9, null)
        setPadding(dp(12), dp(10), dp(12), dp(10))
        setTextIsSelectable(true)
    }

    fun logo(heightDp: Int): ImageView = ImageView(context).apply {
        setImageResource(R.drawable.loco_logo)
        imageTintList = ColorStateList.valueOf(text)
        adjustViewBounds = true
        contentDescription = "loco"
        layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, dp(heightDp))
    }

    /** Fenêtre de confirmation du portail : titre, texte, contenu (empreinte), puis « Annuler » et l'action. */
    fun confirm(activity: Activity, title: String, message: String, extra: View?, cancel: String, action: String,
                onCancel: () -> Unit = {}, onAction: () -> Unit) {
        val dialog = Dialog(activity)
        dialog.requestWindowFeature(Window.FEATURE_NO_TITLE)
        var acted = false
        val box = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            background = rounded(bg, 16, line)
            setPadding(dp(22), dp(20), dp(22), dp(18))
            addView(this@Ui.text(title, 18f, 600))
            addView(this@Ui.text(message, 14f, 400, text2), spaced(8))
            if (extra != null) addView(extra, spaced(14))
            val actions = LinearLayout(context).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.END }
            actions.addView(button(cancel) { dialog.dismiss() })
            actions.addView(button(action, Kind.PRIMARY) { acted = true; dialog.dismiss(); onAction() },
                LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { marginStart = dp(8) })
            addView(actions, spaced(20))
        }
        dialog.setContentView(box)
        dialog.setOnDismissListener { if (!acted) onCancel() }
        dialog.window?.setBackgroundDrawable(ColorDrawable(Color.TRANSPARENT))
        dialog.window?.setLayout((context.resources.displayMetrics.widthPixels * 0.9).toInt().coerceAtMost(dp(440)),
            ViewGroup.LayoutParams.WRAP_CONTENT)
        dialog.show()
    }

    /** Fenêtre à choix : l'action principale, une action ordinaire (« Plus tard » ; aussi en touchant à côté) et, au
     *  besoin, un lien discret sous les deux. */
    fun choose(activity: Activity, title: String, message: String, primary: String, secondary: String, tertiary: String?,
               onPrimary: () -> Unit, onTertiary: () -> Unit = {}, onClosed: () -> Unit = {}) {
        val dialog = Dialog(activity)
        dialog.requestWindowFeature(Window.FEATURE_NO_TITLE)
        val box = LinearLayout(context).apply {
            orientation = LinearLayout.VERTICAL
            background = rounded(bg, 16, line)
            setPadding(dp(22), dp(20), dp(22), dp(14))
            addView(this@Ui.text(title, 18f, 600))
            addView(this@Ui.text(message, 14f, 400, text2), spaced(8))
            addView(button(primary, Kind.PRIMARY) { dialog.dismiss(); onPrimary() }, spaced(20))
            addView(button(secondary) { dialog.dismiss() }, spaced(8))
            if (tertiary != null) addView(link(tertiary) { dialog.dismiss(); onTertiary() }, spaced(4))
        }
        dialog.setContentView(box)
        dialog.setOnDismissListener { onClosed() }
        dialog.window?.setBackgroundDrawable(ColorDrawable(Color.TRANSPARENT))
        dialog.window?.setLayout((context.resources.displayMetrics.widthPixels * 0.9).toInt().coerceAtMost(dp(440)),
            ViewGroup.LayoutParams.WRAP_CONTENT)
        dialog.show()
    }

    /** Action discrète (texte seul, comme un lien du portail). */
    fun link(label: String, onClick: () -> Unit): TextView = text(label, 13.5f, 500, text2).apply {
        gravity = Gravity.CENTER
        minHeight = dp(40)
        isClickable = true
        isFocusable = true
        background = RippleDrawable(ColorStateList.valueOf(withAlpha(text2, 0.14f)), null, rounded(Color.WHITE, 9, null))
        setOnClickListener { onClick() }
    }

    fun spaced(top: Int, width: Int = ViewGroup.LayoutParams.MATCH_PARENT) =
        LinearLayout.LayoutParams(width, ViewGroup.LayoutParams.WRAP_CONTENT).apply { topMargin = dp(top) }

    fun rounded(fill: Int, radius: Int, stroke: Int?): Drawable = GradientDrawable().apply {
        setColor(fill)
        cornerRadius = dp(radius).toFloat()
        if (stroke != null) setStroke(dp(1), stroke)
    }

    fun withAlpha(c: Int, a: Float) = Color.argb((a * 255).toInt(), Color.red(c), Color.green(c), Color.blue(c))
}

/** Polices du portail, livrées dans l'APK (licence SIL OFL, voir shared/assets/fonts). */
object Fonts {
    private val cache = HashMap<String, Typeface>()

    @Synchronized
    fun sans(context: Context, weight: Int): Typeface = cache.getOrPut("sans/$weight") {
        try {
            Typeface.Builder(context.assets, "fonts/Outfit-loco.ttf").setFontVariationSettings("'wght' $weight").build()
        } catch (_: Exception) {
            Typeface.create(Typeface.SANS_SERIF, if (weight >= 600) Typeface.BOLD else Typeface.NORMAL)
        }
    }

    @Synchronized
    fun mono(context: Context): Typeface = cache.getOrPut("mono") {
        try {
            Typeface.createFromAsset(context.assets, "fonts/IBMPlexMono-Regular.ttf")
        } catch (_: Exception) {
            Typeface.MONOSPACE
        }
    }
}
